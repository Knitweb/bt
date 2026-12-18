"""Local read-only status endpoint for a running node (#84).

``StatusServer`` answers ``GET /status`` with the last ``MeshStatus`` the node
published, as ``MeshStatus.to_dict()`` JSON. The trade page polls it and turns
the counts into plain lines with ``docs/mesh-status.js``.

- **Local**: it binds to 127.0.0.1 unless told otherwise, and on a loopback
  bind it answers only requests whose ``Host`` is a loopback name, so a web
  page on another domain cannot reach it through DNS rebinding.
- **Same origin**: it sends no CORS headers, so only a page from the same
  origin can read the JSON. Give ``docs`` to serve the trade page from that
  origin too; the page then polls the relative URL ``status``.
- **Read-only**: GET and HEAD only, everything else is 405. The node computes
  status on its own thread and calls ``publish``; a request only serializes the
  last snapshot, so it never touches the store, gossip or mailbox, which are
  not thread-safe, and never marks a message as sent.

Until the first ``publish`` the endpoint reports ``MeshStatus()``: offline,
nothing waiting.
"""

from __future__ import annotations

import ipaddress
import json
import threading
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from os import PathLike
from pathlib import Path
from urllib.parse import urlsplit

from .status import MeshStatus

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8790
STATUS_PATH = "/status"
LOOPBACK_NAMES = frozenset({"127.0.0.1", "localhost"})
ALLOWED_METHODS = "GET, HEAD"


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class StatusHandler(SimpleHTTPRequestHandler):
    server: "StatusServer"

    def __init__(self, request, client_address, server: "StatusServer") -> None:  # type: ignore[no-untyped-def]
        super().__init__(request, client_address, server, directory=str(server.docs or Path.cwd()))

    def do_GET(self) -> None:
        self._answer(head=False)

    def do_HEAD(self) -> None:
        self._answer(head=True)

    def _refuse(self) -> None:
        self.send_response(HTTPStatus.METHOD_NOT_ALLOWED)
        self.send_header("Allow", ALLOWED_METHODS)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _refuse

    def _answer(self, *, head: bool) -> None:
        if not self._host_allowed():
            self.send_error(HTTPStatus.FORBIDDEN, "status is served to local pages only")
        elif urlsplit(self.path).path == STATUS_PATH:
            self._send_status(head=head)
        elif self.server.docs is None:
            self.send_error(HTTPStatus.NOT_FOUND)
        elif head:
            super().do_HEAD()
        else:
            super().do_GET()

    def _host_allowed(self) -> bool:
        if not self.server.loopback:
            return True
        try:
            name = urlsplit("//" + self.headers.get("Host", "")).hostname
        except ValueError:
            return False
        return name in LOOPBACK_NAMES

    def _send_status(self, *, head: bool) -> None:
        body = json.dumps(self.server.status.to_dict(), sort_keys=True).encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def list_directory(self, path):  # type: ignore[no-untyped-def]
        self.send_error(HTTPStatus.NOT_FOUND)
        return None

    def log_message(self, format: str, *args: object) -> None:
        pass


class StatusServer(ThreadingHTTPServer):
    """Serve a node's published ``MeshStatus`` at ``/status`` (IPv4)."""

    daemon_threads = True

    def __init__(
        self, *, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT, docs: str | PathLike[str] | None = None,
    ) -> None:
        self.docs = None if docs is None else Path(docs).resolve()
        if self.docs is not None and not self.docs.is_dir():
            raise ValueError("docs must be a directory")
        self.loopback = _loopback(host)
        self.status = MeshStatus()
        super().__init__((host, port), StatusHandler)

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}/"

    def publish(self, status: MeshStatus) -> None:
        """Make ``status`` the answer to the next request. Call from the node's own thread."""
        if not isinstance(status, MeshStatus):
            raise TypeError("publish takes a MeshStatus")
        self.status = status

    def start(self) -> threading.Thread:
        """Serve on a daemon thread; stop with ``shutdown()`` and ``server_close()``."""
        thread = threading.Thread(target=self.serve_forever, name="bt-status", daemon=True)
        thread.start()
        return thread
