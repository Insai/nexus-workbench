"""The browser hands the code to the terminal over loopback (INS-4700, contract 5.1)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import socket
import threading
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest

from nexus_workbench import auth, cli, loopback
from nexus_workbench import client as c
from tests.fake_api import API_BASE, FakeAPI, sample_data

PAGE_ORIGIN = "https://workbench.test.invalid"


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> FakeAPI:
    fake = FakeAPI()
    sample_data(fake)
    monkeypatch.setattr(
        cli,
        "_client",
        lambda: c.WorkbenchClient(
            api_base=API_BASE, transport=fake.transport, sleep=lambda s: None
        ),
    )
    monkeypatch.setattr(cli, "resolve_api_base", lambda: API_BASE)
    return fake


@pytest.fixture
def silent_person() -> Iterator[Callable[[str], str]]:
    """A ``Code:`` prompt nobody types into: it blocks until the test ends."""
    released = threading.Event()
    asked: list[str] = []

    def prompt(text: str) -> str:
        asked.append(text)
        released.wait(30)
        raise EOFError

    prompt.asked = asked  # type: ignore[attr-defined]
    yield prompt
    released.set()


def start_body(api: FakeAPI) -> dict[str, Any]:
    for request in api.requests:
        body = json.loads(request.content)
        if body.get("action") == "start":
            return body
    raise AssertionError("no start request")


def exchanges(api: FakeAPI) -> list[dict[str, Any]]:
    bodies = [json.loads(r.content) for r in api.requests]
    return [b for b in bodies if b.get("action") == "exchange"]


def callback(port: int, **form: str) -> httpx.Response:
    return httpx.post(
        f"http://127.0.0.1:{port}/nexus-callback",
        data=form,
        headers={"Origin": PAGE_ORIGIN},
        timeout=10.0,
        trust_env=False,
    )


def expected_proof(state: str, session_id: str) -> str:
    mac = hmac.new(state.encode(), session_id.encode(), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


#: Seconds a test waits for the simulated page to finish before it fails.
PAGE_JOIN_TIMEOUT = 15.0


class PageRun:
    """The simulated approval page: its thread and whatever it raised."""

    def __init__(self) -> None:
        self.errors: list[BaseException] = []
        self.threads: list[threading.Thread] = []

    def join(self) -> None:
        """Wait for the page to finish, so its reply and errors are complete; fail the test
        if it does not finish in time."""
        assert self.threads, "the approval page was never opened"
        for thread in self.threads:
            thread.join(PAGE_JOIN_TIMEOUT)
            assert not thread.is_alive(), "the approval page did not finish in time"


def page_on_open(
    monkeypatch: pytest.MonkeyPatch, api: FakeAPI, page: Callable[[str, int, str, str], None]
) -> PageRun:
    """When the CLI opens the approval URL, run ``page(url, port, state, code)`` on a thread
    as the approval page would: the person approves, then the page posts to the listener.
    Call ``join()`` on the result before reading anything the page recorded."""
    run_info = PageRun()

    def open_url(url: str) -> bool:
        loop = start_body(api)["loopback"]

        def run() -> None:
            try:
                code = api.approve(url)
                page(url, loop["port"], loop["state"], code)
            except BaseException as exc:  # noqa: BLE001 - reported by the test
                run_info.errors.append(exc)

        thread = threading.Thread(target=run, daemon=True)
        run_info.threads.append(thread)
        thread.start()
        return True

    monkeypatch.setattr("webbrowser.open", open_url)
    return run_info


def session_id_of(url: str) -> str:
    return url.rstrip("/").rsplit("/", 1)[-1]


def port_is_closed(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1.0)
        return s.connect_ex(("127.0.0.1", port)) != 0


# -- the listener on its own --------------------------------------------------------------


def test_listener_binds_loopback_only() -> None:
    listener = loopback.Listener.bind()
    try:
        host, port = listener._server.server_address[:2]
        assert host == "127.0.0.1"
        assert 1024 <= port <= 65535
        assert len(listener.state) == 43
        assert listener.loopback == {"port": port, "state": listener.state}
    finally:
        listener.close()


def test_preflight_gets_cors_and_private_network_headers() -> None:
    listener = loopback.Listener.bind()
    listener.serve("s" * 32, lambda code: True)
    try:
        reply = httpx.request(
            "OPTIONS",
            f"http://127.0.0.1:{listener.port}/nexus-callback",
            headers={
                "Origin": PAGE_ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
                "Access-Control-Request-Private-Network": "true",
            },
            timeout=10.0,
            trust_env=False,
        )
    finally:
        listener.close()
    assert 200 <= reply.status_code < 300
    assert reply.headers["Access-Control-Allow-Origin"] == PAGE_ORIGIN
    assert reply.headers["Access-Control-Allow-Methods"] == "POST"
    assert reply.headers["Access-Control-Allow-Headers"].lower() == "content-type"
    assert reply.headers["Access-Control-Allow-Private-Network"] == "true"


def test_proof_is_hmac_of_session_id_keyed_by_state() -> None:
    listener = loopback.Listener.bind()
    session_id = "0123456789abcdef0123456789abcdef"
    got: list[str] = []
    listener.serve(session_id, lambda code: got.append(code) or True)
    try:
        reply = callback(listener.port, sessionId=session_id, state=listener.state, code="X")
    finally:
        listener.close()
    assert reply.status_code == 200
    assert reply.headers["Access-Control-Allow-Origin"] == PAGE_ORIGIN
    assert reply.json() == {"ok": True, "proof": expected_proof(listener.state, session_id)}
    assert got == ["X"]


def test_listener_takes_one_valid_request() -> None:
    listener = loopback.Listener.bind()
    session_id = "0123456789abcdef0123456789abcdef"
    got: list[str] = []
    listener.serve(session_id, lambda code: got.append(code) or True)
    try:
        first = callback(listener.port, sessionId=session_id, state=listener.state, code="A")
        second = callback(listener.port, sessionId=session_id, state=listener.state, code="B")
        other_path = httpx.post(
            f"http://127.0.0.1:{listener.port}/", data={}, timeout=10.0, trust_env=False
        )
    finally:
        listener.close()
    assert first.status_code == 200
    assert second.status_code == 409
    assert other_path.status_code == 404
    assert got == ["A"]


# -- login ---------------------------------------------------------------------------------


def test_login_sends_loopback_and_signs_in_from_the_browser(
    api: FakeAPI, monkeypatch: pytest.MonkeyPatch, capsys, silent_person
) -> None:
    replies: list[httpx.Response] = []

    def page(url: str, port: int, state: str, code: str) -> None:
        replies.append(callback(port, sessionId=session_id_of(url), state=state, code=code))

    page_run = page_on_open(monkeypatch, api, page)
    monkeypatch.setattr("builtins.input", silent_person)
    assert cli.main(["login"]) == 0
    page_run.join()
    assert page_run.errors == []
    loop = start_body(api)["loopback"]
    assert set(loop) == {"port", "state"} and len(loop["state"]) == 43
    out = capsys.readouterr().out
    assert "Signed in from the browser." in out
    assert "Sleep lab" in out
    assert auth.load_token(API_BASE).token in api.tokens
    session = next(iter(api.sessions.values()))
    assert [e["code"] for e in exchanges(api)] == [session.code]
    assert replies[0].status_code == 200
    assert replies[0].json()["proof"] == expected_proof(loop["state"], session.session_id)
    assert port_is_closed(loop["port"])


def test_wrong_state_or_session_is_refused_without_an_exchange(
    api: FakeAPI, monkeypatch: pytest.MonkeyPatch, capsys, silent_person
) -> None:
    replies: list[tuple[str, int, int]] = []

    def page(url: str, port: int, state: str, code: str) -> None:
        sid = session_id_of(url)
        other_state = loopback.new_state()
        for label, form in (
            ("state", {"sessionId": sid, "state": other_state, "code": code}),
            ("session", {"sessionId": "f" * 32, "state": state, "code": code}),
            ("no state", {"sessionId": sid, "code": code}),
        ):
            reply = callback(port, **form)
            replies.append((label, reply.status_code, len(exchanges(api))))
        # Still listening: the real page's request then signs in.
        reply = callback(port, sessionId=sid, state=state, code=code)
        replies.append(("right", reply.status_code, len(exchanges(api))))

    page_run = page_on_open(monkeypatch, api, page)
    monkeypatch.setattr("builtins.input", silent_person)
    assert cli.main(["login"]) == 0
    page_run.join()
    assert page_run.errors == []
    assert replies == [
        ("state", 400, 0),
        ("session", 400, 0),
        ("no state", 400, 0),
        ("right", 200, 1),
    ]
    session = next(iter(api.sessions.values()))
    assert session.attempts_left == 5  # no attempt was spent by the refused requests
    assert "Signed in from the browser." in capsys.readouterr().out


def test_typed_code_still_works_while_listening(
    api: FakeAPI, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)

    def prompt(text: str) -> str:
        loop = start_body(api)["loopback"]
        assert not port_is_closed(loop["port"])  # the listener is up while we type
        return api.approve(opened[-1])

    monkeypatch.setattr("builtins.input", prompt)
    assert cli.main(["login"]) == 0
    out = capsys.readouterr().out
    assert "Signed in from the browser." not in out
    assert auth.load_token(API_BASE).token in api.tokens
    assert port_is_closed(start_body(api)["loopback"]["port"])


def test_bind_failure_falls_back_to_the_typed_code(
    api: FakeAPI, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    def cannot_bind() -> loopback.Listener:
        raise OSError("address not available")

    monkeypatch.setattr(loopback.Listener, "bind", staticmethod(cannot_bind))
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    monkeypatch.setattr("builtins.input", lambda text: api.approve(opened[-1]))
    assert cli.main(["login"]) == 0
    assert "loopback" not in start_body(api)
    assert auth.load_token(API_BASE).token in api.tokens


def test_server_that_refuses_loopback_is_asked_again_without_it(
    api: FakeAPI, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    api.loopback_refused = True
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", lambda url: opened.append(url) or True)
    monkeypatch.setattr("builtins.input", lambda text: api.approve(opened[-1]))
    assert cli.main(["login"]) == 0
    starts = [json.loads(r.content) for r in api.requests]
    starts = [b for b in starts if b.get("action") == "start"]
    assert len(starts) == 2
    assert "loopback" in starts[0] and "loopback" not in starts[1]
    assert port_is_closed(starts[0]["loopback"]["port"])
    assert auth.load_token(API_BASE).token in api.tokens


def test_listener_closes_when_sign_in_is_cancelled(
    api: FakeAPI, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    monkeypatch.setattr("webbrowser.open", lambda url: True)

    def ctrl_d(text: str) -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", ctrl_d)
    assert cli.main(["login"]) == 1
    assert "cancelled" in capsys.readouterr().err
    assert port_is_closed(start_body(api)["loopback"]["port"])


def test_listener_closes_when_the_session_runs_out(
    api: FakeAPI, monkeypatch: pytest.MonkeyPatch, capsys, silent_person
) -> None:
    from nexus_workbench import login

    monkeypatch.setattr(login, "SESSION_SECONDS", 0.5)
    monkeypatch.setattr("webbrowser.open", lambda url: True)
    monkeypatch.setattr("builtins.input", silent_person)
    assert cli.main(["login"]) == 1
    assert "ran out of time" in capsys.readouterr().err
    assert port_is_closed(start_body(api)["loopback"]["port"])
