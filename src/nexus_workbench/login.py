"""Sign-in flows: browser approval (contract section 5) and a pasted token."""

from __future__ import annotations

import contextlib
import getpass
import math
import queue
import socket
import sys
import threading
import time
import unicodedata
import webbrowser
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TextIO
from urllib.parse import urlsplit

from . import auth, loopback
from . import scopes as sc
from .client import (
    CONNECT_PAGE_HINT,
    CodeWrong,
    Forbidden,
    InvalidArgument,
    LoginExpired,
    LoginNotAvailable,
    NetworkError,
    RateLimited,
    TokenExpired,
    Unauthenticated,
    UnexpectedResponse,
    WorkbenchClient,
    WorkbenchError,
    WriteAccessRequired,
    display_name,
    safe_text,
)
from .install import UPGRADE

CODE_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
CODE_LENGTH = 8
MAX_LOCAL_RETRIES = 10
MAX_PENDING_REPLIES = 10
DEVICE_NAME_LIMIT = 64
#: Seconds between ``status`` calls while the person approves in the browser.
POLL_INTERVAL = 2.0
#: Polls before giving up: a sign-in lives 10 minutes (contract 5.1).
MAX_POLLS = 300
#: ``status`` calls in a row that may fail to reach Workbench before the code is asked for.
MAX_STATUS_NETWORK_FAILURES = 3
#: The longest pause between ``status`` calls after a network failure.
MAX_NETWORK_BACKOFF = 16.0
FALLBACK_DEVICE_NAME = "computer"
#: A sign-in lives 10 minutes (contract 5.1); the listener closes then at the latest.
SESSION_SECONDS = 600.0
#: How often the code wait checks the clock while no code has come.
EVENT_POLL_SECONDS = 0.25
#: Printed when a sign-in asks for a write scope (contract 7.9).
WRITE_SCOPES_NOTE = (
    "In a workspace without agent writes, the approve page leaves the write scopes off and "
    "the sign-in goes ahead with reading only."
)


class LoginFailed(Exception):
    """Sign-in did not complete. The message says what to do next."""


class LoginCancelled(LoginFailed):
    """No token was given: the person cancelled (Ctrl-C, Ctrl-D, an empty answer) or there
    was no input. ``setup`` treats this as a skipped step, not a failure."""


#: The command a bare ``login`` asks the person to run again.
LOGIN_AGAIN = "nexus-workbench login"


def cancelled_message(again: str = LOGIN_AGAIN) -> str:
    return f"Sign-in was cancelled. Run `{again}` to start again."


def approve_prompt(again: str = LOGIN_AGAIN) -> str:
    """Printed under the approval link. ``again`` is the command that asks for the same scopes."""
    return (
        "After you approve, the terminal signs in by itself. If the page shows a code "
        "instead, type it here. If the page says none of your workspaces has agent access "
        f"yet, request it there and run `{again}` once it's on."
    )


WAITING_MESSAGE = "Waiting for you to approve in the browser…"
STILL_WAITING_NOTE = "Still waiting. Switch account and reload the page, or press Ctrl-C to stop."
STATUS_UNREACHABLE_NOTE = (
    "Could not check the sign-in with Workbench. Approve in the browser. If the terminal "
    "does not sign in by itself, type the code the page shows."
)


def workbench_home(approval_url: str) -> str | None:
    """The Workbench app the approval page belongs to: a page that does not expire.

    The approval URL is ``<workbench>/cli/login/<session>`` and lives only as long as the
    sign-in, so it is never the place to send someone later.
    """
    try:
        parts = urlsplit(approval_url)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.netloc:
        return None
    base = parts.path.split("/cli/login/", 1)[0].rstrip("/")
    return f"https://{parts.netloc}{base}/"


def no_agent_access_message(approval_url: str, again: str = LOGIN_AGAIN) -> str:
    home = workbench_home(approval_url)
    where = f"Workbench ({home})" if home else "Workbench"
    return (
        f"None of your workspaces has agent access yet. Request it in {where}: account menu, "
        f"Connect an agent, Request agent access. Run `{again}` again once it's on."
    )


def no_workspace_message(again: str = LOGIN_AGAIN) -> str:
    return (
        "You are not in a Workbench workspace yet. Workbench is invite-only: ask your "
        f"workspace admin for an invite, then run `{again}` again."
    )


def denied_message(again: str = LOGIN_AGAIN) -> str:
    return f"This sign-in was denied in the browser. Run `{again}` to start again."


def expired_message(again: str = LOGIN_AGAIN) -> str:
    return f"This sign-in ran out of time or was cancelled. Run `{again}` to start again."


def expired_while_blocked_message(reason: str, approval_url: str, again: str = LOGIN_AGAIN) -> str:
    """The expiry sentence when the page was showing a "cannot approve" reason at the end."""
    if reason == "no_agent_access":
        home = workbench_home(approval_url)
        where = f"Workbench ({home})" if home else "Workbench"
        return (
            "This sign-in ran out of time while the page said none of your workspaces has "
            f"agent access yet. Request it in {where}: account menu, Connect an agent, "
            f"Request agent access. Run `{again}` again once it's on."
        )
    return (
        "This sign-in ran out of time while the page said you are not in a Workbench "
        "workspace yet. Ask your workspace admin for an invite, then run "
        f"`{again}` again."
    )


def normalize_code(raw: str) -> str:
    """Uppercase and drop spaces and hyphens (contract 5.3)."""
    return "".join(ch for ch in raw.upper() if ch not in " -\t")


def code_problem(code: str) -> str | None:
    """A sentence describing what is wrong with a normalised code, or None if it looks right."""
    if len(code) != CODE_LENGTH:
        return f"A sign-in code has {CODE_LENGTH} characters, like ABCD-EFGH. Type it again."
    bad = sorted({ch for ch in code if ch not in CODE_ALPHABET})
    if bad:
        return (
            "A sign-in code never contains "
            + ", ".join(bad)
            + ". Check the code on the Workbench page and type it again."
        )
    return None


def device_name() -> str:
    """This computer's name, cleaned the way the server cleans it (contract 5.1).

    Control and invisible characters are dropped, other spaces become plain spaces, and the
    name is trimmed and cut to 64 characters. A name with no letter or digit left, or a
    host name that cannot be read, becomes ``computer``.
    """
    try:
        raw = socket.gethostname()
    except (OSError, UnicodeError):
        return FALLBACK_DEVICE_NAME
    if not isinstance(raw, str):
        return FALLBACK_DEVICE_NAME
    kept = []
    for ch in raw:
        if ch.isprintable():
            kept.append(ch)
        elif unicodedata.category(ch) == "Zs":
            kept.append(" ")
    name = "".join(kept).strip()[:DEVICE_NAME_LIMIT].strip()
    if not any(ch.isalnum() for ch in name):
        return FALLBACK_DEVICE_NAME
    return name


def sign_in_failure(exc: WorkbenchError, again: str = LOGIN_AGAIN) -> LoginFailed:
    """The sentence a person sees when the server refuses a sign-in step.

    ``again`` is the command that asks for the same scopes.
    """
    if isinstance(exc, LoginExpired):
        return LoginFailed(expired_message(again))
    if isinstance(exc, Forbidden):
        return LoginFailed(
            "Workbench refused this sign-in: you may no longer be a member of that workspace, "
            f"or it is closed. Ask the workspace owner, then run `{again}` again."
        )
    if isinstance(exc, RateLimited):
        if exc.retry_after is not None:
            seconds = max(1, math.ceil(exc.retry_after))
            noun = "second" if seconds == 1 else "seconds"
            wait = f"{seconds} {noun}"
        else:
            wait = "a minute"
        return LoginFailed(
            f"Too many sign-in requests to Workbench. Try again in {wait} with `{again}`."
        )
    if isinstance(exc, WriteAccessRequired):
        return LoginFailed(
            "Workbench refused to approve write scopes: this workspace does not take agent "
            "writes yet. Ask Insai to switch them on, or sign in without write scopes, for "
            "example `nexus-workbench login --scope detail`."
        )
    # Token limit, early access, network and the rest already read as one clear sentence.
    # A hint that names a bare login (the token limit's) names the scoped one instead.
    return LoginFailed(str(exc).replace(f"`{LOGIN_AGAIN}`", f"`{again}`"))


@dataclass
class LoginIO:
    """Everything the flows touch outside the process, so tests can replace it."""

    out: TextIO = field(default_factory=lambda: sys.stdout)
    err: TextIO = field(default_factory=lambda: sys.stderr)
    stdin: TextIO = field(default_factory=lambda: sys.stdin)
    # Looked up at call time, so the standard functions can be patched in tests.
    prompt: Callable[[str], str] = lambda text: input(text)  # noqa: E731
    hidden_prompt: Callable[[str], str] = lambda text: getpass.getpass(text)  # noqa: E731
    open_browser: Callable[[str], Any] = lambda url: webbrowser.open(url)  # noqa: E731
    sleep: Callable[[float], Any] = lambda seconds: time.sleep(seconds)  # noqa: E731

    def say(self, text: str = "") -> None:
        print(text, file=self.out)


@dataclass
class LoginResult:
    where: str  # "file" or "keyring"
    whoami: dict[str, Any] | None
    whoami_error: WorkbenchError | None
    #: The token's scopes as the server reported them, or None when it did not say.
    scopes: tuple[str, ...] | None = None
    #: The scopes this sign-in asked for (browser flow only).
    requested: tuple[str, ...] | None = None


def read_token(io: LoginIO) -> str:
    """Read a token from a hidden prompt, or from stdin when stdin is not a terminal."""
    try:
        interactive = io.stdin.isatty()
    except (AttributeError, ValueError):
        interactive = False
    try:
        if interactive:
            raw = io.hidden_prompt("Paste your Workbench token (it will not be shown): ")
        else:
            raw = io.stdin.read()
    except (EOFError, KeyboardInterrupt):
        io.say()
        raise LoginCancelled(cancelled_message()) from None
    token = (raw or "").strip()
    if not token:
        raise LoginCancelled(
            "No token was given. "
            + CONNECT_PAGE_HINT
            + " Then run `nexus-workbench login --token`."
        )
    return token


def _finish(
    client: WorkbenchClient,
    token: str,
    *,
    use_keyring: bool,
    token_id_value: str | None = None,
    workspace_id: str | None = None,
    scopes: Any = None,
    requested: tuple[str, ...] | None = None,
) -> LoginResult:
    """Check the token with whoami, then save it. A token the server refuses is not saved.

    ``scopes`` are the ones ``exchange`` returned; otherwise ``whoami``'s are saved.
    """
    auth.validate_token(token)
    probe = client.with_token(token)
    whoami: dict[str, Any] | None = None
    whoami_error: WorkbenchError | None = None
    try:
        whoami = probe.call("whoami")
    except (Unauthenticated, TokenExpired) as exc:
        raise LoginFailed(f"{exc.message} {CONNECT_PAGE_HINT}") from None
    except WorkbenchError as exc:
        whoami_error = exc
    finally:
        probe.close()
    if whoami and isinstance(whoami.get("workspace"), dict):
        workspace_id = workspace_id or whoami["workspace"].get("id")
    if whoami and isinstance(whoami.get("token"), dict):
        token_id_value = token_id_value or whoami["token"].get("id")
    granted = _scope_list(scopes)
    if granted is None and whoami:
        granted = _scope_list(whoami.get("scopes"))
    where = auth.save_token(
        client.api_base,
        token,
        workspace_id=workspace_id,
        token_id_value=token_id_value,
        scopes=granted,
        use_keyring=use_keyring,
    )
    return LoginResult(
        where=where,
        whoami=whoami,
        whoami_error=whoami_error,
        scopes=granted,
        requested=requested,
    )


def _scope_list(value: Any) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(s, str) for s in value):
        return None
    return sc.normalise(value)


def login_with_token(client: WorkbenchClient, io: LoginIO, *, use_keyring: bool) -> LoginResult:
    token = read_token(io)
    try:
        auth.validate_token(token)
    except auth.InvalidTokenError as exc:
        raise LoginFailed(str(exc)) from None
    return _finish(client, token, use_keyring=use_keyring)


def login_with_browser(
    client: WorkbenchClient,
    io: LoginIO,
    *,
    use_keyring: bool,
    scopes: tuple[str, ...] = (sc.READ,),
) -> LoginResult:
    """Browser approval flow. Raises LoginNotAvailable when the server does not offer it.

    Before ``start`` a listener is bound on 127.0.0.1 (:mod:`.loopback`), so the approval
    page can hand the code over and nothing has to be typed. The ``Code:`` prompt stays as
    the fallback: whichever brings a code first is exchanged. Without a listener (the port
    could not be bound, or the server refused the field) the flow is the typed one alone.
    """
    requested = sc.normalise(scopes)
    again = sc.login_command(requested)
    listener = _bind_listener()
    race: _Race | None = None
    try:
        session, listener = _start(client, requested, listener, again)
        if listener is not None:
            race = _Race(io, again)
            listener.serve(session["sessionId"], race.browser_code)
        url = session["approvalUrl"]
        io.say(f"Asking for scopes: {sc.describe(requested)}")
        if sc.WRITE & set(requested):
            io.say(WRITE_SCOPES_NOTE)
        io.say("To sign in, approve this computer in Workbench:")
        io.say(f"  {url}")
        # The URL is printed above, so a browser that does not open is not an error.
        with contextlib.suppress(Exception):
            io.open_browser(url)
        io.say(approve_prompt(again))
        _wait_for_approval(
            client,
            io,
            session,
            url,
            delivered=race.has_browser_code if race else None,
            again=again,
        )
        data, from_browser = _read_and_exchange(client, io, session, race, again)
    finally:
        if race is not None:
            race.end()
        if listener is not None:
            listener.close()
    if from_browser:
        io.say("Signed in from the browser.")

    token = data["token"]
    try:
        auth.validate_token(token)
    except auth.InvalidTokenError:
        raise LoginFailed(
            "Workbench sent a token this version cannot read. "
            f"Update with `{UPGRADE}` and try again."
        ) from None
    return _finish(
        client,
        token,
        use_keyring=use_keyring,
        token_id_value=data.get("tokenId"),
        workspace_id=data.get("workspaceId"),
        scopes=data.get("scopes"),
        requested=requested,
    )


def _bind_listener() -> loopback.Listener | None:
    """The loopback listener, or None when 127.0.0.1 cannot be bound (the typed flow)."""
    try:
        return loopback.Listener.bind()
    except OSError:
        return None


def _start(
    client: WorkbenchClient,
    requested: tuple[str, ...],
    listener: loopback.Listener | None,
    again: str = LOGIN_AGAIN,
) -> tuple[dict[str, Any], loopback.Listener | None]:
    """``start``, with ``loopback`` when there is a listener.

    A server from before the loopback field ignored it. Should one refuse it with
    ``invalid_argument``, ``start`` is tried once more without it, and the listener closes.
    """
    try:
        try:
            session = client.cli_login_start(
                device_name=device_name(),
                scopes=requested,
                loopback=listener.loopback if listener is not None else None,
            )
        except InvalidArgument:
            if listener is None:
                raise
            listener.close()
            listener = None
            session = client.cli_login_start(device_name=device_name(), scopes=requested)
    except LoginNotAvailable:
        raise
    except WorkbenchError as exc:
        raise sign_in_failure(exc, again) from None
    return session, listener


@dataclass
class _BrowserCode:
    """A code the page sent to the listener, and the answer the listener waits for."""

    code: str
    done: threading.Event = field(default_factory=threading.Event)
    ok: bool = False

    def answer(self, ok: bool) -> None:
        self.ok = ok
        self.done.set()


class _Race:
    """The typed code and the browser's, whichever comes first.

    Every Workbench call stays on the calling thread. The ``Code:`` prompt runs on a
    daemon thread so that a code from the browser can end the wait; that thread is then
    left blocked on its read and ends with the process. The listener's request thread
    waits here until the code it brought has been exchanged, so the page learns whether
    it worked.
    """

    def __init__(self, io: LoginIO, again: str = LOGIN_AGAIN) -> None:
        self._io = io
        self._again = again
        self._events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._ended = threading.Event()
        self._prompting = False
        self.deadline = time.monotonic() + SESSION_SECONDS

    # -- the listener's thread ------------------------------------------------------------

    def browser_code(self, code: str) -> bool:
        if self._ended.is_set():
            return False
        item = _BrowserCode(code)
        self._events.put(("browser", item))
        if not item.done.wait(loopback.REPLY_TIMEOUT):
            return False
        return item.ok

    def has_browser_code(self) -> bool:
        return not self._events.empty()

    # -- the calling thread ---------------------------------------------------------------

    def next_event(self) -> tuple[str, Any]:
        """The next code: ``("typed", text)``, ``("browser", _BrowserCode)``, or the prompt's
        ``("cancel", None)`` or ``("error", exc)``. Starts the prompt when none is open."""
        if not self._prompting and self._events.empty():
            self._prompting = True
            threading.Thread(target=self._ask, name="nexus-login-prompt", daemon=True).start()
        while True:
            if time.monotonic() > self.deadline:
                raise LoginFailed(expired_message(self._again))
            try:
                kind, value = self._events.get(timeout=EVENT_POLL_SECONDS)
            except queue.Empty:
                continue
            if kind != "browser":
                self._prompting = False
            return kind, value

    @property
    def prompting(self) -> bool:
        return self._prompting

    def _ask(self) -> None:
        try:
            raw = self._io.prompt("Code: ")
        except (EOFError, KeyboardInterrupt):
            self._events.put(("cancel", None))
        except Exception as exc:  # noqa: BLE001 - handed to the calling thread
            self._events.put(("error", exc))
        else:
            self._events.put(("typed", raw))

    def end(self) -> None:
        """No more codes: answer any browser request still waiting with a refusal."""
        self._ended.set()
        while True:
            try:
                kind, value = self._events.get_nowait()
            except queue.Empty:
                return
            if kind == "browser":
                value.answer(False)


def _read_and_exchange(
    client: WorkbenchClient,
    io: LoginIO,
    session: dict[str, Any],
    race: _Race | None,
    again: str = LOGIN_AGAIN,
) -> tuple[dict[str, Any], bool]:
    """Read codes (typed, or from the browser through ``race``) until one is exchanged.

    Returns ``exchange``'s data and whether the code came from the browser. A code from
    the browser is exchanged exactly as a typed one; when it does not work, the prompt
    stays for the code the page then shows.
    """
    local_retries = 0
    pending_replies = 0
    while True:
        browser: _BrowserCode | None = None
        if race is None:
            try:
                raw = io.prompt("Code: ")
            except (EOFError, KeyboardInterrupt):
                io.say()
                raise LoginCancelled(cancelled_message(again)) from None
        else:
            try:
                kind, value = race.next_event()
            except KeyboardInterrupt:
                io.say()
                raise LoginCancelled(cancelled_message(again)) from None
            if kind == "cancel":
                io.say()
                raise LoginCancelled(cancelled_message(again))
            if kind == "error":
                raise value
            if kind == "browser":
                browser = value
                raw = value.code
            else:
                raw = value
        code = normalize_code(raw)
        if browser is not None:
            if code_problem(code):
                browser.answer(False)  # never sent: no attempt used
                continue
            try:
                data = client.cli_login_exchange(
                    session_id=session["sessionId"], poll_secret=session["pollSecret"], code=code
                )
            except (CodeWrong, InvalidArgument, NetworkError):
                # The page then shows the code; the prompt stays open for it.
                browser.answer(False)
                continue
            except LoginNotAvailable:
                browser.answer(False)
                raise
            except WorkbenchError as exc:
                browser.answer(False)
                if race is not None and race.prompting:
                    io.say()
                raise sign_in_failure(exc, again) from None
            browser.answer(True)
            if race is not None and race.prompting:
                io.say()  # end the "Code: " line the prompt left open
            return data, True
        if not code:
            raise LoginCancelled(cancelled_message(again))
        problem = code_problem(code)
        if problem:
            local_retries += 1
            if local_retries > MAX_LOCAL_RETRIES:
                raise LoginFailed(f"Too many unreadable codes. Run `{again}` to start again.")
            print(problem, file=io.err)
            continue
        try:
            data = client.cli_login_exchange(
                session_id=session["sessionId"], poll_secret=session["pollSecret"], code=code
            )
        except CodeWrong as exc:
            pending_replies = 0
            if exc.attempts_left is not None and exc.attempts_left <= 0:
                # The CLI's own sentence ends the sign-in; the server's would repeat it.
                raise LoginFailed(
                    f"That code is not right. No attempts are left. Run `{again}` to start again."
                ) from None
            print(str(exc), file=io.err)
            continue
        except InvalidArgument:
            # Contract 5.1: a code sent before the person approves is refused this way and
            # uses no attempt. Our codes are always 8 checked characters, so nothing else
            # we send to exchange can be refused like this.
            pending_replies += 1
            if pending_replies >= MAX_PENDING_REPLIES:
                raise LoginFailed(
                    f"This computer was not approved in the browser. Run `{again}` to start again."
                ) from None
            print(
                "Approve this computer in your browser first, then type the code shown there.",
                file=io.err,
            )
            continue
        except LoginNotAvailable:
            raise
        except WorkbenchError as exc:
            raise sign_in_failure(exc, again) from None
        return data, False


def _blocked_message(reason: str | None, url: str, again: str = LOGIN_AGAIN) -> str | None:
    """What a known "cannot approve" reason means, or None for no reason or an unknown one."""
    if reason == "no_agent_access":
        return no_agent_access_message(url, again)
    if reason == "no_workspace":
        return no_workspace_message(again)
    return None


def _wait_for_approval(
    client: WorkbenchClient,
    io: LoginIO,
    session: dict[str, Any],
    url: str,
    *,
    delivered: Callable[[], bool] | None = None,
    again: str = LOGIN_AGAIN,
) -> None:
    """Poll ``status`` until the person approves, then return so the code can be typed.

    A "cannot approve" reason (no workspace, none with agent access) is explained, again
    only when it changes, and the wait goes on. The reason is advisory: it belongs to
    whoever opened the page last, so it clears when the person switches accounts or someone
    who can approve opens the link, and someone else opening the page must not end this
    sign-in. Only approval, denial or the end of the session (10 minutes) stop the wait. A
    server without ``status`` returns at once (the code prompt follows, as before), and so
    do a few network failures in a row. So does ``delivered`` turning true: the page has
    already handed the code to the loopback listener.
    """
    said_waiting = False
    shown: str | None = None  # the last reason explained
    showing: str | None = None  # the known reason the page shows now
    network_failures = 0

    def expired() -> LoginFailed:
        if showing is not None:
            return LoginFailed(expired_while_blocked_message(showing, url, again))
        return LoginFailed(expired_message(again))

    try:
        for _ in range(MAX_POLLS):
            if delivered is not None and delivered():
                return
            try:
                state = client.cli_login_status(
                    session_id=session["sessionId"], poll_secret=session["pollSecret"]
                )
            except (InvalidArgument, LoginNotAvailable, UnexpectedResponse):
                return  # an older server: ask for the code straight away
            except NetworkError:
                network_failures += 1
                if network_failures >= MAX_STATUS_NETWORK_FAILURES:
                    print(STATUS_UNREACHABLE_NOTE, file=io.err)
                    return
                io.sleep(min(POLL_INTERVAL * 2**network_failures, MAX_NETWORK_BACKOFF))
                continue
            except LoginExpired:
                raise expired() from None
            except WorkbenchError as exc:
                raise sign_in_failure(exc, again) from None
            network_failures = 0
            status, reason = state["status"], state["reason"]
            if status == "approved":
                if said_waiting:
                    io.say("Approved.")
                return
            if status == "denied":
                raise LoginFailed(denied_message(again))
            if status in ("expired", "used"):
                raise expired()
            message = _blocked_message(reason, url, again) if status == "pending" else None
            showing = reason if message is not None else None
            if message is not None and reason != shown:
                shown = reason
                io.say(message)
                io.say(STILL_WAITING_NOTE)
                said_waiting = True
            if not said_waiting:
                io.say(WAITING_MESSAGE)
                said_waiting = True
            io.sleep(POLL_INTERVAL)
    except KeyboardInterrupt:
        io.say()
        raise LoginCancelled(cancelled_message(again)) from None
    raise expired()


def run_login(
    client: WorkbenchClient,
    io: LoginIO,
    *,
    token_prompt: bool = False,
    use_keyring: bool = False,
    scopes: tuple[str, ...] = (sc.READ,),
) -> LoginResult:
    """``login``: the browser flow first, else (or with --token) a pasted token.

    ``scopes`` are asked for in the browser flow. A pasted token has the scopes it was made
    with on the page.
    """
    if not token_prompt:
        try:
            return login_with_browser(client, io, use_keyring=use_keyring, scopes=scopes)
        except LoginNotAvailable:
            io.say("Signing in from the terminal is not available yet, so use a token instead.")
            io.say(CONNECT_PAGE_HINT)
    if sc.normalise(scopes) != (sc.READ,):
        io.say(
            "A pasted token keeps the scopes it was made with on the page; "
            "--scope does not change them."
        )
    return login_with_token(client, io, use_keyring=use_keyring)


def describe_result(result: LoginResult, io: LoginIO) -> None:
    where = "the system keyring" if result.where == "keyring" else "your credentials file"
    if result.whoami:
        workspace = result.whoami.get("workspace") or {}
        token = result.whoami.get("token") or {}
        io.say(f"Signed in to workspace: {display_name(workspace.get('name'))}")
        io.say(f"Token expires: {safe_text(token.get('expiresAt')) or 'unknown'}")
    else:
        io.say("Token saved.")
        if result.whoami_error is not None:
            print(f"Workbench could not confirm it yet: {result.whoami_error}", file=io.err)
    if result.scopes is not None:
        io.say(f"Scopes: {sc.describe(result.scopes)}")
        left_out = [s for s in result.requested or () if s not in result.scopes]
        if left_out:
            io.say(
                "Workbench approved fewer scopes than asked; left out: " + ", ".join(left_out) + "."
            )
    io.say(f"Saved in {where}.")
