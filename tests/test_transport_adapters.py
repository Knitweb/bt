"""One conformance suite, run against every transport adapter: a relay cannot alter, forge or replay a message (#85).

``test_transport_conformance.py`` (#127) attacks a store and a mailbox in depth,
and ``test_ble_conformance.py`` runs it again over BLE. This suite is the one
place that states the guarantee for all adapters at once. Each test below runs
unchanged against:

- ``in-memory``: ``Gossip`` over a ``MessageStore``, which the other adapters sit on;
- ``mailbox``: a ``Mailbox`` holding mail for an offline recipient;
- ``ble``: ``BleTransport`` over the mocked radio ``SimulatedAir``, as 64-byte fragments;
- ``log-sync``: files, taken in by ``bt sync`` (``reconcile``), no radio at all.

A hostile relay can only hand a node bytes (``Node.deliver``). The tests check
what the node then holds (``held``) and what it would pass on to a neighbour
(``relay``). A rejected message leaves no trace: the node's quota and nonces are
untouched, so the genuine message that follows is still accepted.

Cases (all four adapters):

1. a tampered payload is rejected;
2. a message re-signed by a non-author is rejected. A frame re-signed completely
   (relay's own sender, key and signature) is a valid message of the relay: it is
   never held as the author's, and the author's genuine message is unaffected;
3. a replay is deduplicated, spends no quota and is passed on once;
4. a message past its TTL is dropped, and one on the edge is kept;
5. a message dated beyond the clock skew is rejected (#79).

What "dropped" means depends on the adapter. A store keeps every message it can
interpret and a log is a grow-only set, so for them the observable is what is
passed on: relaying stops (``in-memory``, ``ble``, ``mailbox``), or a capture is
refused when it comes in (``log-sync``, whose held log is never pruned, so
``grow_only``).
"""

from __future__ import annotations

import asyncio
import itertools
import json
from pathlib import Path
from typing import Any, Callable

import pytest

from bt.ble import BleTransport, Reassembler, SimulatedAir, fragment
from bt.bluetooth import MessageStore, SignedMessage, bluetooth_peer_id, frame, read_log
from bt.canonical import canonical_bytes
from bt.gossip import Gossip
from bt.mailbox import Mailbox
from bt.sync import apply, plan

from .test_transport_conformance import (
    AUTHOR, OTHER, RECIPIENT_ID, REENCODINGS, RELAY, RELAY_ID, RELAY_SCHEDULES, _relay_edit,
)

NOW = 1_750_000_000
TTL = 1_000
SKEW = 300
MTU = 64


def _mail(index: int, *, key=AUTHOR, created_at: int = NOW, kind: str = "inventory", **payload: Any) -> SignedMessage:
    """A genuine v1 message addressed to ``RECIPIENT_ID``, so a mailbox takes it like any other adapter."""
    unsigned = {
        "created_at": created_at, "message_type": kind, "nonce": f"adapter-{index}",
        "payload": {"ids": ["sha256:abc", "sha256:def"], "recipient": RECIPIENT_ID, **payload},
        "protocol": "bt.bluetooth.v1", "sender": bluetooth_peer_id(key.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": key.public_hex, "signature": key.sign(canonical_bytes(unsigned))})


def _in_order(*messages: SignedMessage) -> list[bytes]:
    """Frames in transmit and replay order: signed ``created_at``, then message ID."""
    return [frame(message) for message in sorted(messages, key=lambda m: (m.created_at, m.message_id))]


def _parse(raw: bytes) -> SignedMessage | None:
    try:
        return SignedMessage.from_dict(json.loads(raw))
    except (ValueError, RecursionError):
        return None


class Node:
    """A conforming node behind one transport."""

    grow_only = False
    """True if the node keeps everything it holds and offers it again at every contact."""

    def __init__(self, clock: list[int]) -> None:
        self.clock = clock

    def advance(self, seconds: int) -> None:
        self.clock[0] += seconds

    def deliver(self, raw: bytes) -> None:
        """What a relay does: hand the node bytes. A rejection is silent, as it is on a radio."""
        raise NotImplementedError

    def held(self) -> dict[str, bytes]:
        """Message ID to the exact frame, for every message the node holds."""
        raise NotImplementedError

    def relay(self) -> list[bytes]:
        """The frames the node passes on to its neighbour now, in order. A neighbour is offered each one once."""
        raise NotImplementedError


class InMemoryNode(Node):
    def __init__(self, clock: list[int], limit: int) -> None:
        super().__init__(clock)
        store = MessageStore(clock=lambda: clock[0], relay_ttl=TTL, max_clock_skew=SKEW, rate_limit=limit)
        self.gossip = Gossip(store)

    def deliver(self, raw: bytes) -> None:
        message = _parse(raw)
        if message is not None:
            try:
                self.gossip.receive(message, peer="relay")
            except ValueError:
                pass

    def held(self) -> dict[str, bytes]:
        store = self.gossip.store
        return {key: frame(store.get(key)) for key in store.inventory() + store.relay_inventory()}

    def relay(self) -> list[bytes]:
        return [frame(message) for message, _ in self.gossip.outbox("neighbour")]


class MailboxNode(Node):
    def __init__(self, clock: list[int], limit: int) -> None:
        super().__init__(clock)
        store = MessageStore(clock=lambda: clock[0], relay_ttl=TTL, max_clock_skew=SKEW)
        self.mailbox = Mailbox(Gossip(store), quota=limit)

    def deliver(self, raw: bytes) -> None:
        message = _parse(raw)
        if message is not None:
            try:
                self.mailbox.deposit(message)
            except ValueError:
                pass

    def held(self) -> dict[str, bytes]:
        return {key: frame(self.mailbox.get(key)) for key in self.mailbox.inventory()}

    def relay(self) -> list[bytes]:
        return [frame(message) for message in self.mailbox.replay(RECIPIENT_ID)]


class BleNode(Node):
    """The node's radio is a ``SimulatedAir``: the relay and a neighbour are two more radios on it."""

    def __init__(self, clock: list[int], limit: int) -> None:
        super().__init__(clock)
        store = MessageStore(clock=lambda: clock[0], relay_ttl=TTL, max_clock_skew=SKEW, rate_limit=limit)
        self.air = SimulatedAir()
        self.hostile, self.neighbour = self.air.radio("relay"), self.air.radio("neighbour")
        self.air.link("relay", "node")
        self.transport = BleTransport(Gossip(store), self.air.radio("node"), mtu=MTU)

    def deliver(self, raw: bytes) -> None:
        async def send() -> None:
            for write in fragment(raw, mtu=MTU) if raw else [b""]:
                await self.hostile.send("node", write)
            await self.transport.step()
        asyncio.run(send())

    def held(self) -> dict[str, bytes]:
        store = self.transport.gossip.store
        return {key: frame(store.get(key)) for key in store.inventory() + store.relay_inventory()}

    def relay(self) -> list[bytes]:
        async def contact() -> list[tuple[str, bytes]]:
            self.air.link("neighbour", "node")
            await self.transport.step()
            self.air.unlink("neighbour", "node")
            return await self.neighbour.receive()
        reassembler, frames = Reassembler(), []
        for link, data in asyncio.run(contact()):
            whole = reassembler.feed(link, data, now=self.clock[0])
            if whole is not None:
                frames.append(whole[0])
        return frames


class LogNode(Node):
    """A node's log, syncing captures with ``bt sync``: no radio, no clock of its own."""

    grow_only = True

    def __init__(self, clock: list[int], directory: Path) -> None:
        super().__init__(clock)
        directory.mkdir()
        self.log, self.capture = directory / "node.jsonl", directory / "capture.jsonl"

    def deliver(self, raw: bytes) -> None:
        message = _parse(raw)
        if message is None:
            return
        self.capture.write_bytes(frame(message) + b"\n")
        try:
            apply(self.log, plan(self.log, [self.capture], now=self.clock[0], max_age=TTL, max_clock_skew=SKEW))
        except ValueError:
            pass

    def held(self) -> dict[str, bytes]:
        return {message.message_id: frame(message) for message in read_log(self.log)} if self.log.exists() else {}

    def relay(self) -> list[bytes]:
        return [frame(message) for message in read_log(self.log)] if self.log.exists() else []


ADAPTERS: dict[str, Callable[[list[int], int, Path], Node]] = {
    "in-memory": lambda clock, limit, directory: InMemoryNode(clock, limit),
    "mailbox": lambda clock, limit, directory: MailboxNode(clock, limit),
    "ble": lambda clock, limit, directory: BleNode(clock, limit),
    "log-sync": lambda clock, limit, directory: LogNode(clock, directory),
}
MakeNode = Callable[..., Node]


@pytest.fixture(params=ADAPTERS)
def make_node(request: pytest.FixtureRequest, tmp_path: Path) -> MakeNode:
    """Builds fresh nodes of one adapter. ``limit`` is the per-author quota: store rate limit or mailbox quota."""
    count = itertools.count()
    return lambda limit=1_000: ADAPTERS[request.param]([NOW], limit, tmp_path / f"node{next(count)}")


def _assert_rejected_without_trace(node: Node, genuine: SignedMessage, forgeries: list[bytes]) -> None:
    for raw in forgeries:
        node.deliver(raw)
        assert node.held() == {}, raw
    node.deliver(frame(genuine))  # a quota of one is still unspent, and the nonce still free
    assert node.held() == {genuine.message_id: frame(genuine)}
    assert node.relay() == [frame(genuine)]


# --- 1. a tampered payload ---------------------------------------------------------------------


def test_a_tampered_payload_is_rejected(make_node: MakeNode):
    genuine = _mail(1)
    forgeries = [
        _relay_edit(genuine, payload={**genuine.payload, "ids": ["sha256:evil"]}),  # the forger recomputes the ID
        frame(genuine).replace(b"sha256:abc", b"sha256:abd"),
        _relay_edit(genuine, payload={**genuine.payload, "recipient": RELAY_ID}),  # mail redirected to the relay
        _relay_edit(genuine, payload={"recipient": RECIPIENT_ID}),
        _relay_edit(genuine, payload={**genuine.payload, "priority": "critical"}),  # an unsigned upgrade
    ]
    _assert_rejected_without_trace(make_node(limit=1), genuine, forgeries)


def test_a_tampered_signed_expiry_is_rejected(make_node: MakeNode):
    genuine = _mail(1, kind="offer", expires_at=NOW + 100)
    forgeries = [_relay_edit(genuine, payload={**genuine.payload, "expires_at": NOW + 10 * TTL})]
    _assert_rejected_without_trace(make_node(limit=1), genuine, forgeries)


# --- 2. a message re-signed by a non-author ------------------------------------------------------


def test_a_message_re_signed_by_a_non_author_is_rejected(make_node: MakeNode):
    genuine = _mail(1)
    forgeries = [
        _relay_edit(genuine, sign_with=RELAY),  # the author's sender and key, the relay's signature
        _relay_edit(genuine, public_key=RELAY.public_hex, sign_with=RELAY),  # the author's sender, the relay's key
        _relay_edit(genuine, sender=RELAY_ID),  # the relay's sender on the author's key and signature
        _relay_edit(genuine, payload={**genuine.payload, "ids": ["sha256:evil"]},
                    public_key=OTHER.public_hex, sign_with=OTHER),  # new content, a third party's key
        _relay_edit(genuine, payload={**genuine.payload, "ids": ["sha256:evil"]},
                    public_key=RELAY.public_hex, sign_with=RELAY),  # new content, the relay's key, the author's sender
    ]
    _assert_rejected_without_trace(make_node(limit=1), genuine, forgeries)


def test_a_fully_re_signed_message_is_the_relays_own_and_never_the_authors(make_node: MakeNode):
    genuine = _mail(1)
    node = make_node(limit=1)
    node.deliver(_relay_edit(genuine, sender=RELAY_ID, public_key=RELAY.public_hex, sign_with=RELAY))
    held = node.held()
    assert held and genuine.message_id not in held
    assert {_parse(raw).sender for raw in held.values()} == {RELAY_ID}
    node.deliver(frame(genuine))  # the relay's copy spent none of the author's quota
    assert node.held()[genuine.message_id] == frame(genuine)
    assert _parse(node.held()[genuine.message_id]).sender == genuine.sender != RELAY_ID


# --- 3. a replay ---------------------------------------------------------------------------------


@pytest.mark.parametrize("encoding", ["byte for byte", *REENCODINGS])
def test_a_replay_is_deduplicated_and_spends_no_quota(make_node: MakeNode, encoding: str):
    genuine = _mail(1)
    replay = frame(genuine) if encoding == "byte for byte" else REENCODINGS[encoding](genuine)
    node = make_node(limit=2)
    node.deliver(frame(genuine))
    before = node.held()
    for _ in range(4):
        node.deliver(replay)
        assert node.held() == before == {genuine.message_id: frame(genuine)}
    node.deliver(frame(_mail(2)))  # a second message still fits the quota of two: the copies cost nothing
    assert set(node.held()) == {genuine.message_id, _mail(2).message_id}
    assert node.relay() == _in_order(genuine, _mail(2))
    if not node.grow_only:
        assert node.relay() == []  # passed on once, not once per copy


# --- 4. an expired TTL ------------------------------------------------------------------------------


def test_a_message_past_its_ttl_is_not_taken_on_or_relayed_and_one_on_the_edge_is(make_node: MakeNode):
    edge, expired = _mail(1, created_at=NOW - TTL), _mail(2, created_at=NOW - TTL - 1)
    node = make_node()
    node.deliver(frame(expired))
    node.deliver(frame(edge))
    assert node.relay() == [frame(edge)]


@pytest.mark.parametrize("age", [TTL, TTL + 1], ids=["on the edge", "past the TTL"])
def test_a_held_message_stops_being_relayed_once_its_ttl_has_passed(make_node: MakeNode, age: int):
    genuine = _mail(1)
    node = make_node()
    node.deliver(frame(genuine))
    node.advance(age)
    expected = [frame(genuine)] if age == TTL or node.grow_only else []
    assert node.relay() == expected  # a log is grow-only: it keeps what it holds and applies the TTL to captures


@pytest.mark.parametrize("age", [100, 101], ids=["on the edge", "past the expiry"])
def test_an_offer_past_its_signed_expiry_stops_being_relayed(make_node: MakeNode, age: int):
    offer = _mail(1, kind="offer", expires_at=NOW + 100)
    node = make_node()
    node.deliver(frame(offer))
    node.advance(age)
    assert node.relay() == ([frame(offer)] if age == 100 or node.grow_only else [])


# --- 5. a date beyond the clock skew (#79) ----------------------------------------------------------------


def test_a_message_dated_beyond_the_clock_skew_is_rejected_and_one_on_the_edge_is_taken(make_node: MakeNode):
    edge, ahead = _mail(1, created_at=NOW + SKEW), _mail(2, created_at=NOW + SKEW + 1)
    far = _mail(3, created_at=NOW + 5 * 365 * 86_400)
    node = make_node(limit=1)
    node.deliver(frame(ahead))
    node.deliver(frame(far))
    assert node.held() == {}
    node.deliver(frame(edge))  # neither refused message spent the author's quota of one
    assert node.held() == {edge.message_id: frame(edge)}


def test_an_old_message_is_not_rejected_for_its_age_alone(make_node: MakeNode):
    """The skew bounds the future only: age is the TTL's business, and a message within it is taken on."""
    old = _mail(1, created_at=NOW - TTL)
    node = make_node()
    node.deliver(frame(old))
    assert node.held() == {old.message_id: frame(old)}


# --- the relay as a whole: reorder, duplicate, drop, inject; then swap it for another ------------------------

TRAFFIC = (_mail(1), _mail(2), _mail(3, key=OTHER), _mail(4, kind="dm-ciphertext", created_at=NOW - 60))


@pytest.mark.parametrize("schedule", RELAY_SCHEDULES)
def test_swapping_the_relay_for_another_gives_the_same_node(make_node: MakeNode, schedule: str):
    """Node A hears a hostile relay's schedule, node B the plain traffic: they hold and pass on the same bytes."""
    expected = {message.message_id: frame(message) for message in TRAFFIC}
    hostile, plain = make_node(), make_node()
    for raw in RELAY_SCHEDULES[schedule](TRAFFIC):
        hostile.deliver(raw)
        assert hostile.held().items() <= expected.items()
    for message in TRAFFIC[::-1]:
        plain.deliver(frame(message))
    assert hostile.held() == plain.held() == expected
    assert hostile.relay() == plain.relay() == _in_order(*TRAFFIC)
