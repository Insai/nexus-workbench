"""The loopback listener that lets the approval page hand the code to the terminal.

``login`` binds this on ``127.0.0.1`` before ``start`` and sends ``loopback: {port,
state}`` with it (contract 5.1). After the person approves, the page POSTs the form fields
``sessionId``, ``state`` and ``code`` to ``http://127.0.0.1:<port>/nexus-callback``. A request
counts only when ``sessionId`` is this sign-in's and ``state`` matches (both compared in
constant time). Anything else gets a 400 and the listener keeps waiting; such a request is
never passed on, so it never spends one of the session's code attempts.

A valid request is handed to the login flow through ``on_code``, which exchanges the code
exactly as a typed one and returns whether that worked. The page then gets 200 and
``{"ok": true, "proof": base64url(HMAC-SHA256(key=state, msg=sessionId))}``.

Known gap: any program on this computer could answer on the port, and today the page
believes any 2xx and says "Signed in". The proof as built does not close this gap and does
not authenticate the listener: the page sends ``state`` (the HMAC key) and ``sessionId``
(the message) in the request body, so whatever program answers on the port can compute the
same proof. A page-side check of this proof would add nothing. Closing the gap needs a
change across the server, the page and this CLI: the page sends
``HMAC(state, "page" | sessionId)`` instead of the raw ``state``, and the listener answers
``HMAC(state, "cli" | sessionId)``, so ``state`` never travels to the port. That is a
follow-up (INS-4724); this module keeps today's wire format, which the page is built against.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

HOST = "127.0.0.1"
CALLBACK_PATH = "/nexus-callback"
#: A callback form is three short fields; anything bigger is not the page.
MAX_BODY_BYTES = 4096
#: Seconds a connection may sit idle before the listener drops it.
REQUEST_TIMEOUT = 10.0
#: Seconds the page's request waits for the login flow to finish the exchange.
REPLY_TIMEOUT = 60.0


def new_state() -> str:
    """32 random bytes, base64url without padding: 43 characters."""
    return b64url(secrets.token_bytes(32))


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def proof(state: str, session_id: str) -> str:
    """``base64url(HMAC-SHA256(key=state, msg=sessionId))``, both as UTF-8, no padding."""
    mac = hmac.new(state.encode("utf-8"), session_id.encode("utf-8"), hashlib.sha256)
    return b64url(mac.digest())


#: Called with the code from a valid request; returns True when the exchange worked.
OnCode = Callable[[str], bool]


class Listener:
    """One sign-in's listener. Bind with :meth:`bind`; call :meth:`close` when done."""

    def __init__(self, server: ThreadingHTTPServer, state: str) -> None:
        self._server = server
        self.state = state
        self.port: int = server.server_address[1]
        self._session_id: str | None = None
        self._on_code: OnCode | None = None
        self._lock = threading.Lock()
        self._accepted = False
        self._thread: threading.Thread | None = None
        server.listener = self  # type: ignore[attr-defined]

    @classmethod
    def bind(cls) -> Listener:
        """Bind 127.0.0.1 on a port the system picks. Raises OSError when it cannot."""
        server = ThreadingHTTPServer((HOST, 0), _Handler)
        server.daemon_threads = True
        return cls(server, new_state())

    @property
    def loopback(self) -> dict[str, Any]:
        """What ``start`` carries."""
        return {"port": self.port, "state": self.state}

    def serve(self, session_id: str, on_code: OnCode) -> None:
        """Start answering requests for ``session_id`` on a background thread."""
        self._session_id = session_id
        self._on_code = on_code
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="nexus-login-loopback",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=2.0)
            self._thread = None
        self._server.server_close()

    # -- used by the handler ------------------------------------------------------------

    def _valid(self, form: dict[str, list[str]]) -> str | None:
        """The code when the form is this sign-in's, else None."""
        session_id, state, code = (form.get(k, [""]) for k in ("sessionId", "state", "code"))
        if len(session_id) != 1 or len(state) != 1 or len(code) != 1 or not code[0]:
            return None
        expected = self._session_id or ""
        same_session = hmac.compare_digest(session_id[0].encode(), expected.encode())
        same_state = hmac.compare_digest(state[0].encode(), self.state.encode())
        if not (same_session and same_state and expected):
            return None
        return code[0]

    def _take(self) -> bool:
        """Claim the one valid request this listener accepts."""
        with self._lock:
            if self._accepted:
                return False
            self._accepted = True
            return True

    def _handle_code(self, code: str) -> bool:
        assert self._on_code is not None
        return self._on_code(code)


class _Handler(BaseHTTPRequestHandler):
    server_version = "nexus-workbench"
    sys_version = ""
    timeout = REQUEST_TIMEOUT

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass  # never print request lines (they would land in the person's terminal)

    @property
    def listener(self) -> Listener:
        return self.server.listener  # type: ignore[attr-defined]

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _reply(self, status: int, body: dict[str, Any] | None = None) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self._cors()
        self.send_header("Cache-Control", "no-store")
        if body is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def do_OPTIONS(self) -> None:  # noqa: N802
        if self.path != CALLBACK_PATH:
            self._reply(404)
            return
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "POST")
        self.send_header("Access-Control-Allow-Headers", "content-type")
        # Chrome asks before a public page may reach a local address.
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        if self.path != CALLBACK_PATH:
            self._reply(404, {"ok": False})
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self._reply(411, {"ok": False})
            return
        if length < 0 or length > MAX_BODY_BYTES:
            self._reply(413, {"ok": False})
            return
        raw = self.rfile.read(length)
        try:
            form = parse_qs(raw.decode("utf-8"), keep_blank_values=True, max_num_fields=10)
        except (UnicodeDecodeError, ValueError):
            form = {}
        code = self.listener._valid(form)
        if code is None:
            # Not this sign-in's page: refused, never exchanged, keep waiting.
            self._reply(400, {"ok": False})
            return
        if not self.listener._take():
            self._reply(409, {"ok": False})
            return
        if not self.listener._handle_code(code):
            # The terminal could not use it; the page shows the code to type instead.
            self._reply(502, {"ok": False})
            return
        session_id = self.listener._session_id or ""
        self._reply(200, {"ok": True, "proof": proof(self.listener.state, session_id)})

    def do_GET(self) -> None:  # noqa: N802
        self._reply(405, {"ok": False})
