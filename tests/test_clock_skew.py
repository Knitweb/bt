"""Bounded envelope timestamps: a future-dated message is refused, an old one is the TTL's business (#79).

The future bound is one integer number of seconds, ``MAX_CLOCK_SKEW`` (300 s by
default; the owner may adjust it). It can be set per store or per run, or with
``BT_MAX_CLOCK_SKEW``. It bounds only the future side. How old a message may be
is governed by ``relay_ttl`` (#87, #132), never by the skew.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from bt.actors import PERSON, Actor
from bt.bluetooth import (
    CLOCK_SKEW_ENV, MAX_CLOCK_SKEW, MAX_RELAY_TTL, MessageStore, SignedMessage, bluetooth_peer_id, clock_skew,
    frame, read_log,
)
from bt.canonical import canonical_bytes
from bt.cli import main
from bt.gossip import Gossip
from bt.keys import Keypair
from bt.market import BtMarket
from bt.models import SignedOrder
from bt.p2p import Envelope

from .conftest import make_order
from .test_merge import KEYS, T0, _message

AUTHOR = Keypair.from_private_hex("00" * 31 + "31")
NOW = T0 + 10_000
DAY = 86_400


def _signed(created_at: int, *, version: int = 1, nonce: str | None = None) -> SignedMessage:
    unsigned = {
        "created_at": created_at, "message_type": "inventory", "nonce": nonce or f"skew-{created_at}",
        "payload": {"ids": ["sha256:abc"]}, "protocol": f"bt.bluetooth.v{version}",
        "sender": bluetooth_peer_id(AUTHOR.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": AUTHOR.public_hex, "signature": AUTHOR.sign(canonical_bytes(unsigned))})


def _store(clock: list[int] | None = None, **options) -> MessageStore:
    clock = clock or [NOW]
    return MessageStore(clock=lambda: clock[0], rate_limit=10_000, **options)


@pytest.fixture(autouse=True)
def _no_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(CLOCK_SKEW_ENV, raising=False)


# --- the bound: one integer constant, both edges -----------------------------------------------


def test_the_default_bound_is_300_seconds():
    assert MAX_CLOCK_SKEW == 300 and type(MAX_CLOCK_SKEW) is int
    assert MessageStore().max_clock_skew == MAX_CLOCK_SKEW == clock_skew()


@pytest.mark.parametrize("explicit_now", [False, True], ids=["clock", "now="])
def test_ingest_refuses_a_future_date_beyond_the_skew_on_both_edges(explicit_now):
    """The live path (``BleTransport``, ``Gossip.receive``) passes no ``now``: the bound holds there too."""
    store = _store()
    options = {"now": NOW} if explicit_now else {}
    edge, ahead = _signed(NOW + MAX_CLOCK_SKEW), _signed(NOW + MAX_CLOCK_SKEW + 1)
    with pytest.raises(ValueError, match="future"):
        store.ingest(ahead, **options)
    assert store.inventory() == ()
    assert store.ingest(edge, **options) is True and store.inventory() == (edge.message_id,)


def test_a_refused_future_date_leaves_no_trace(tmp_path: Path):
    log = tmp_path / "bt.jsonl"
    store = MessageStore(clock=lambda: NOW, rate_limit=1, log_path=log)
    ahead = _signed(NOW + MAX_CLOCK_SKEW + 1, nonce="same")
    with pytest.raises(ValueError, match="future"):
        store.ingest(ahead)
    assert log.read_bytes() == b""
    now_dated = _signed(NOW, nonce="same")  # same sender and nonce: neither the nonce nor the quota was spent
    assert store.ingest(now_dated) is True
    assert log.read_bytes() == frame(now_dated) + b"\n"


@pytest.mark.parametrize("age", [1, DAY, 3 * MAX_RELAY_TTL, 20 * 365 * DAY], ids=["1 s", "1 day", "3x MAX_RELAY_TTL", "20 years"])
def test_an_arbitrarily_old_message_is_accepted_and_stored(age):
    """Old timestamps are the TTL's business: an interpretable message of any age is stored, as ``ingest`` ever did."""
    store = _store()
    old = _signed(NOW - age)
    assert store.ingest(old) is True and store.ingest(old, now=NOW) is False
    assert store.get(old.message_id) == old


def test_an_old_relay_only_message_is_refused_by_the_ttl_not_by_the_skew():
    store = _store(relay_ttl=1_000)
    edge, expired = _signed(NOW - 1_000, version=2), _signed(NOW - 1_001, version=2)
    assert store.ingest(expired) is False and store.relay_inventory() == ()
    assert store.ingest(edge) is False and store.relay_inventory() == (edge.message_id,)


def test_the_stale_window_is_opt_in():
    old = _signed(NOW - DAY)
    assert _store().ingest(old, now=NOW) is True
    with pytest.raises(ValueError, match="stale"):
        _store().ingest(old, now=NOW, max_age=DAY - 1)
    assert _store().ingest(old, now=NOW, max_age=DAY) is True


def test_a_zero_skew_accepts_exactly_the_clock():
    store = _store(max_clock_skew=0)
    assert store.ingest(_signed(NOW)) is True
    with pytest.raises(ValueError, match="future"):
        store.ingest(_signed(NOW + 1))


def test_gossip_receive_leaves_no_trace_of_a_future_dated_message():
    node = Gossip(_store(max_clock_skew=60))
    with pytest.raises(ValueError, match="future"):
        node.receive(_signed(NOW + 61), peer="relay")
    assert node.peers() == () and node.outbox("next") == ()
    assert node.receive(_signed(NOW + 60), peer="relay") is True


# --- the bound is configurable ---------------------------------------------------------------


def test_config_beats_env_beats_default(monkeypatch: pytest.MonkeyPatch):
    assert _store().max_clock_skew == 300
    monkeypatch.setenv(CLOCK_SKEW_ENV, "45")
    assert _store().max_clock_skew == 45 == clock_skew()
    assert _store(max_clock_skew=900).max_clock_skew == 900 == clock_skew(900)
    monkeypatch.setenv(CLOCK_SKEW_ENV, "0")
    assert _store().max_clock_skew == 0


def test_the_environment_is_read_when_a_store_is_built_not_while_it_runs(monkeypatch: pytest.MonkeyPatch):
    store = _store()
    monkeypatch.setenv(CLOCK_SKEW_ENV, "1")
    assert store.max_clock_skew == 300
    assert store.ingest(_signed(NOW + 300)) is True


@pytest.mark.parametrize("text", ["", " 5", "5 ", "-1", "1.5", "5s", "abc", "\u0663", "1e3", str(MAX_RELAY_TTL + 1)])
def test_an_invalid_env_value_is_refused_never_replaced_by_the_default(text, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv(CLOCK_SKEW_ENV, text)
    with pytest.raises(ValueError):
        MessageStore()


@pytest.mark.parametrize("value", [-1, 1.5, "300", True, MAX_RELAY_TTL + 1])
def test_an_invalid_argument_is_refused(value):
    with pytest.raises(ValueError, match="max_clock_skew"):
        MessageStore(max_clock_skew=value)
    with pytest.raises(ValueError, match="max_clock_skew"):
        clock_skew(value)


def test_the_largest_skew_is_max_relay_ttl():
    assert MessageStore(max_clock_skew=MAX_RELAY_TTL).max_clock_skew == MAX_RELAY_TTL


# --- #87: a far-future date cannot stretch the TTL ----------------------------------------------


@pytest.mark.parametrize("skew", [0, 300, MAX_RELAY_TTL])
def test_a_relay_only_message_is_held_at_most_ttl_plus_skew_from_arrival(skew):
    """Without the bound, ``created_at`` far ahead kept a relay-only message, and forwarded it, for years."""
    clock = [NOW]
    ttl = MAX_RELAY_TTL
    node = Gossip(_store(clock, relay_ttl=ttl, max_clock_skew=skew))
    store = node.store
    too_far = _signed(NOW + skew + 1, version=2)
    with pytest.raises(ValueError, match="future"):
        node.receive(too_far, peer="relay")
    assert store.relay_inventory() == ()

    last = _signed(NOW + skew, version=2)
    assert node.receive(last, peer="relay") is False and store.relay_inventory() == (last.message_id,)
    clock[0] = NOW + skew + ttl  # the last second it is live
    assert store.relay_inventory() == (last.message_id,) and [m for m, _ in node.outbox("a")] == [last]
    clock[0] += 1
    assert store.relay_inventory() == () and node.outbox("b") == ()
    assert clock[0] - NOW == ttl + skew + 1 <= 2 * MAX_RELAY_TTL + 1


def test_a_message_dated_years_ahead_is_refused_on_the_ble_path():
    """The same bound through the adapter: ``BleTransport.step`` passes no ``now``."""
    import asyncio

    from bt.ble import BleTransport, SimulatedAir, fragment

    async def run() -> tuple[int, tuple[str, ...]]:
        air = SimulatedAir()
        relay, node = air.radio("relay"), air.radio("node")
        air.link("relay", "node")
        transport = BleTransport(Gossip(_store()), node, mtu=64)
        for write in fragment(frame(_signed(NOW + 5 * 365 * DAY, version=2)), mtu=64):
            await relay.send("node", write)
        exchange = await transport.step()
        return exchange.rejected, transport.gossip.store.relay_inventory()

    assert asyncio.run(run()) == (1, ())


# --- the market's envelope ----------------------------------------------------------------------


def test_the_market_refuses_an_envelope_dated_beyond_the_skew_and_records_nothing(pair, buyer):
    market = BtMarket(pair)
    market.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    now = 1_000
    order = SignedOrder.sign(make_order(buyer, pair, created_at=now, nonce="skew"), buyer)
    envelope = lambda created_at: Envelope.sign("order", order.to_dict(), buyer, created_at=created_at, nonce=f"e{created_at}")  # noqa: E731
    ahead = envelope(now + MAX_CLOCK_SKEW + 1)
    with pytest.raises(ValueError, match="future"):
        market.ingest_envelope(ahead, now=now)
    assert ahead.envelope_id not in market.peer_store and order.order_id not in market.orderbook
    assert market.ingest_envelope(envelope(now + MAX_CLOCK_SKEW), now=now) is True
    assert market.ingest_envelope(envelope(1), now=now) is True  # the past is the order's expiry, not the skew

    tight = BtMarket(pair, max_clock_skew=0)
    tight.register_actor(Actor("person:buyer", PERSON, buyer.peer_id, identified=True))
    with pytest.raises(ValueError, match="future"):
        tight.ingest_envelope(envelope(now + 1), now=now)
    assert tight.ingest_envelope(envelope(now), now=now) is True


# --- reconcile and `bt sync` --------------------------------------------------------------------


def _write(path: Path, messages: list[SignedMessage]) -> Path:
    path.write_bytes(b"".join(frame(message) + b"\n" for message in messages))
    return path


def _sync(capsys, local: Path, capture: Path, *extra: str) -> tuple[int, str, str]:
    code = main(["sync", str(local), str(capture), "--now", str(T0), *extra])
    out = capsys.readouterr()
    return code, out.out, out.err


def test_bt_sync_bounds_future_dated_captures_by_the_skew(tmp_path: Path, capsys):
    ok, ahead = _message(KEYS[0], 1, created_at=T0 + 300), _message(KEYS[0], 2, created_at=T0 + 301)
    local, capture = tmp_path / "node.jsonl", _write(tmp_path / "capture.jsonl", [ahead, ok])
    code, out, _ = _sync(capsys, local, capture)
    assert code == 0 and "max_clock_skew 300\n" in out and "add 1\n" in out and "reject 1\n" in out
    assert f"  - {ahead.created_at} {ahead.message_id} future capture\n" in out

    code, out, _ = _sync(capsys, local, capture, "--max-clock-skew", "301", "--apply")
    assert code == 0 and "max_clock_skew 301\n" in out and "add 2\n" in out and "reject 0\n" in out
    assert read_log(local) == (ok, ahead)


def test_bt_sync_reads_the_env_at_the_command_line_and_never_inside_reconcile(tmp_path: Path, capsys, monkeypatch):
    ahead = _message(KEYS[0], 1, created_at=T0 + 301)
    local, capture = tmp_path / "node.jsonl", _write(tmp_path / "capture.jsonl", [ahead])
    monkeypatch.setenv(CLOCK_SKEW_ENV, "1000")
    code, out, _ = _sync(capsys, local, capture)
    assert code == 0 and "max_clock_skew 1000\n" in out and "add 1\n" in out
    code, out, _ = _sync(capsys, local, capture, "--max-clock-skew", "300")  # the flag beats the env
    assert "max_clock_skew 300\n" in out and "future capture" in out


@pytest.mark.parametrize("bad", ["-1", str(MAX_RELAY_TTL + 1)])
def test_bt_sync_refuses_an_invalid_skew(bad, tmp_path: Path, capsys):
    local, capture = tmp_path / "node.jsonl", _write(tmp_path / "capture.jsonl", [_message(KEYS[0], 1)])
    code, out, err = _sync(capsys, local, capture, "--max-clock-skew", bad)
    assert code == 2 and out == "" and "max_clock_skew" in err and not local.exists()
