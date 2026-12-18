"""Local read-only status endpoint for a running node (#84)."""

from __future__ import annotations

import http.client
import json
from collections.abc import Iterator
from pathlib import Path

import pytest

from bt.cli import build_status_demo
from bt.status import MeshStatus
from bt.status_server import DEFAULT_HOST, StatusServer

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_750_000_000


@pytest.fixture
def serve() -> Iterator:
    servers: list[StatusServer] = []

    def start(**kwargs: object) -> StatusServer:
        server = StatusServer(port=0, **kwargs)
        server.start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _get(server: StatusServer, path: str = "/status", method: str = "GET", headers: dict[str, str] | None = None):
    host, port = server.server_address[:2]
    connection = http.client.HTTPConnection(host, port, timeout=5)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, {key.lower(): value for key, value in response.getheaders()}, response.read()
    finally:
        connection.close()


def test_binds_to_loopback_by_default(serve):
    server = serve()
    assert DEFAULT_HOST == "127.0.0.1"
    assert server.server_address[0] == "127.0.0.1"
    assert server.loopback


def test_reports_offline_until_the_node_publishes_then_the_published_counts(serve):
    server = serve()
    status, _, body = _get(server)
    assert status == 200 and json.loads(body) == MeshStatus().to_dict()

    server.publish(MeshStatus(nearby=2, relays=1, mailbox=1, profile=True))
    status, _, body = _get(server, "/status?t=1")
    counts = json.loads(body)
    assert status == 200 and counts == MeshStatus(nearby=2, relays=1, mailbox=1, profile=True).to_dict()
    assert MeshStatus(**counts).describe("nl")[0]["text"] == "Verbonden met 2 peers via 1 relay"
    with pytest.raises(TypeError):
        server.publish({"nearby": 9})  # type: ignore[arg-type]


def test_is_same_origin_only_and_never_cached(serve):
    server = serve()
    status, headers, _ = _get(server, headers={"Origin": "https://evil.example"})
    assert status == 200
    assert headers["content-type"] == "application/json; charset=utf-8"
    assert headers["cache-control"] == "no-store"
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["cross-origin-resource-policy"] == "same-origin"
    assert not [key for key in headers if key.startswith("access-control-")]


def test_answers_only_loopback_host_names(serve):
    server = serve()
    port = server.server_address[1]
    assert _get(server, headers={"Host": f"localhost:{port}"})[0] == 200
    assert _get(server, headers={"Host": f"127.0.0.1:{port}"})[0] == 200
    for host in (f"evil.example:{port}", "attacker.test", "[bad"):
        assert _get(server, headers={"Host": host})[0] == 403


def test_is_read_only(serve):
    server = serve()
    server.publish(MeshStatus(pending=1))
    for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
        status, headers, _ = _get(server, method=method)
        assert (status, headers["allow"]) == (405, "GET, HEAD"), method
    status, _, body = _get(server, method="HEAD")
    assert (status, body) == (200, b"")
    assert json.loads(_get(server)[2]) == MeshStatus(pending=1).to_dict()


def test_serves_nothing_else_without_docs(serve):
    server = serve()
    for path in ("/", "/index.html", "/status/x"):
        assert _get(server, path)[0] == 404


def test_serves_the_trade_page_from_the_same_origin_without_listings_or_escapes(serve, tmp_path):
    docs = tmp_path / "docs"
    (docs / "notes").mkdir(parents=True)
    (docs / "index.html").write_text("<p>page</p>", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    server = serve(docs=docs)
    status, _, body = _get(server, "/")
    assert (status, body) == (200, b"<p>page</p>")
    assert _get(server, "/notes/")[0] == 404
    assert _get(server, "/../secret.txt")[0] == 404
    assert _get(server, "/status")[0] == 200

    page = serve(docs=ROOT / "docs")
    status, _, body = _get(page, "/")
    assert status == 200 and b'id="meshBadge"' in body
    with pytest.raises(ValueError):
        StatusServer(port=0, docs=docs / "index.html")


def test_test_node_counts_come_from_real_transport_state(serve):
    status = build_status_demo(now=T0)(T0)
    assert status.states() == ("connected", "sent", "mailbox", "profile", "passed_on", "trial")
    assert [line["text"] for line in status.describe("nl")][:2] == ["Verbonden met 2 peers via 1 relay", "Alles is verstuurd"]
    # Two days on, the relay's profile is stale: still nearby, no longer a relay.
    assert build_status_demo(now=T0)(T0 + 2 * 86_400).states()[0] == "nearby"

    server = serve()
    server.publish(status)
    assert json.loads(_get(server)[2]) == status.to_dict()
