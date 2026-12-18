"""Multi-hop gossip fan-out with per-peer seen-sets (#72)."""

from __future__ import annotations

import dataclasses
import json
from collections import Counter
from typing import Any

import pytest

from bt.bluetooth import FORWARD_QUOTA, MessageStore, SignedMessage, bluetooth_peer_id, frame, priority_class
from bt.canonical import canonical_bytes
from bt.gossip import MAX_HOPS, Gossip
from bt.keys import Keypair

from .test_transport_conformance import (
    GENUINE, HEADER_EDITS, INJECTIONS, NOW as CONFORMANCE_NOW, RE_SIGNINGS, SENDER_SWAPS, _relay_edit,
)

AUTHOR = Keypair.from_private_hex("00" * 31 + "01")
T0 = 1_750_000_000
NOW = T0 + 100


def _message(index: int, *, critical: bool = False, version: int = 1, created_at: int | None = None) -> SignedMessage:
    unsigned = {
        "created_at": T0 + index if created_at is None else created_at, "message_type": "record", "nonce": f"n{index}",
        "payload": {"cid": f"sha256:{index}", **({"priority": "critical"} if critical else {})},
        "protocol": f"bt.bluetooth.v{version}", "sender": bluetooth_peer_id(AUTHOR.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": AUTHOR.public_hex, "signature": AUTHOR.sign(canonical_bytes(unsigned))})


def _node(clock: list[int] | None = None, **options: Any) -> Gossip:
    clock = clock or [NOW]
    return Gossip(MessageStore(clock=lambda: clock[0], rate_limit=10_000), **options)


def _on_the_wire(message: SignedMessage) -> SignedMessage:
    """Only the frame bytes cross a link; the hop count goes beside them."""
    return SignedMessage.from_dict(json.loads(frame(message)))


def _run(nodes: dict[str, Gossip], edges: list[tuple[str, str]], budget: int | None = None) -> Counter:
    """Let every neighbour pair exchange until nothing moves; count (sender, receiver, message ID)."""
    sends: Counter = Counter()
    links = [*edges, *((b, a) for a, b in edges)]
    moved = True
    while moved:
        moved = False
        for a, b in links:
            for message, hops in nodes[a].outbox(b, budget):
                nodes[b].receive(_on_the_wire(message), peer=a, hops=hops)
                sends[(a, b, message.message_id)] += 1
                moved = True
    return sends


def _held(node: Gossip) -> set[str]:
    return set(node.store.inventory() + node.store.relay_inventory())


def test_line_of_five_reaches_the_end_with_one_forward_per_edge():
    nodes = {name: _node() for name in "12345"}
    edges = [("1", "2"), ("2", "3"), ("3", "4"), ("4", "5")]
    message = _message(1)
    assert nodes["1"].receive(message)

    sends = _run(nodes, edges)
    assert all(message.message_id in _held(node) for node in nodes.values())
    assert sum(sends.values()) == len(edges) and max(sends.values()) == 1
    assert {(a, b) for a, b, _ in sends} == set(edges)

    assert nodes["1"].receive(message) is False and nodes["3"].receive(message) is False
    assert _run(nodes, edges) == Counter()


def test_mesh_never_forwards_a_message_twice_over_one_link():
    names = "abcde"
    edges = [(a, b) for index, a in enumerate(names) for b in names[index + 1:]]
    nodes = {name: _node() for name in names}
    messages = [_message(1), _message(2, critical=True), _message(3, version=2)]
    for message, origin in zip(messages, "ace"):
        nodes[origin].receive(message)

    sends = _run(nodes, edges, budget=1)
    assert all(_held(node) == {m.message_id for m in messages} for node in nodes.values())
    assert max(sends.values()) == 1
    for message in messages:
        assert sum(count for (_, _, key), count in sends.items() if key == message.message_id) <= 2 * len(edges)
    assert _run(nodes, edges) == Counter()


def test_hop_limit_stops_honest_propagation():
    names = [str(index) for index in range(8)]
    nodes = {name: _node(max_hops=3) for name in names}
    message = _message(1)
    nodes["0"].receive(message)
    _run(nodes, list(zip(names, names[1:])))
    assert [message.message_id in _held(nodes[name]) for name in names] == [True] * 4 + [False] * 4

    edge = _node(max_hops=3)
    edge.receive(message, peer="far", hops=3)
    assert edge.outbox("next") == ()
    edge.receive(message, peer="near", hops=1)  # a shorter path lets it travel further
    assert [hops for _, hops in edge.outbox("next")] == [2]

    late = _node(max_hops=3)
    assert late.receive(_message(2), peer="far", hops=99) and late.outbox("next") == ()
    with pytest.raises(ValueError, match="hops"):
        late.receive(_message(3), hops=-1)
    assert Gossip(MessageStore()).max_hops == MAX_HOPS


def test_suppression_is_per_peer():
    node, message = _node(), _message(1)
    node.receive(message, peer="a", hops=2)
    assert node.outbox("a") == ()
    assert node.outbox("b") == ((message, 3),)
    assert node.outbox("b") == ()
    node.receive(message, peer="c", hops=4)  # c already has it, from elsewhere
    assert node.outbox("c") == ()
    assert node.outbox("d") == ((message, 3),)



def test_an_old_duplicate_still_marks_its_sender():
    node, message = _node(), _message(1)
    fresh, later = message.created_at + 1, message.created_at + 400  # a held copy is never refused for its age
    node.receive(message, peer="q", now=fresh)
    assert node.receive(message, peer="p", now=later) is False
    assert node.outbox("p", now=later) == ()
    with pytest.raises(ValueError):
        node.receive(dataclasses.replace(message, signature="00" * 64), peer="z", now=later)
    assert node.outbox("z", now=later) == ((message, 1),)

def test_fan_out_follows_forward_order_and_quota():
    node = _node()
    messages = [_message(index, critical=index % 3 == 0) for index in range(1, 13)]
    for message in messages:
        node.receive(message)
    full = node.store.forward_order()
    assert priority_class(node.store.get(full[0])) == 0 and FORWARD_QUOTA == (3, 1)

    contacts = [node.outbox("p", 2) for _ in range(len(messages))]
    assert [message.message_id for contact in contacts for message, _ in contact] == list(full)

    known = [full[1], full[5]]
    for message_id in known:
        node.receive(node.store.get(message_id), peer="q")
    assert [message.message_id for message, _ in node.outbox("q")] == list(node.store.forward_order(exclude=known))


def test_seen_sets_are_bounded_and_respect_relay_ttl():
    clock = [NOW]
    node = Gossip(MessageStore(clock=lambda: clock[0], relay_ttl=200, rate_limit=10_000), seen_capacity=2, max_peers=2)
    old, new = _message(1, created_at=NOW - 50), _message(2, created_at=NOW)
    node.receive(old, peer="a")
    node.receive(new)
    assert node.outbox("b") == ((old, 1), (new, 1))

    clock[0] = NOW + 151  # old is past relay_ttl: not forwarded, and its seen entries go
    assert node.outbox("c") == ((new, 1),)
    assert node.outbox("a") == ((new, 1),) and set(node._seen["a"]) == {new.message_id}
    assert list(node._seen) == ["c", "a"]  # max_peers=2: "b" was least recently used

    for index in range(3, 6):
        node.receive(_message(index, created_at=clock[0]), peer="a")
    assert len(node._seen["a"]) == 2


SEEN_BY_THE_RELAY = "hostile-relay"
FORGERIES = {
    **{f"sender swap: {case}": (lambda m, case=case: _relay_edit(m, **SENDER_SWAPS[case])) for case in SENDER_SWAPS},
    **{f"re-signing: {case}": (lambda m, case=case: _relay_edit(m, **RE_SIGNINGS[case](m))) for case in RE_SIGNINGS},
    **{f"header edit: {case}": (lambda m, case=case: _relay_edit(m, **HEADER_EDITS[case](m))) for case in HEADER_EDITS},
    "flipped payload byte": lambda m: frame(m).replace(b"sha256:abc", b"sha256:abd"),
}
CASES = [
    *(pytest.param(case, version, id=f"{case}-v{version}") for case in FORGERIES for version in sorted(GENUINE)),
    *(pytest.param(f"injection: {case}", 1, id=f"injection: {case}-v1") for case in INJECTIONS),
]


@pytest.mark.parametrize(("case", "version"), CASES)
def test_gossip_forwards_nothing_a_hostile_relay_forged(case, version):
    """The #127 conformance attacks, through gossip: a forgery is never forwarded or remembered."""
    genuine = GENUINE[version]
    edit = INJECTIONS[case.removeprefix("injection: ")] if case.startswith("injection: ") else FORGERIES[case]
    raw = edit(genuine)
    node = Gossip(MessageStore(clock=lambda: CONFORMANCE_NOW, rate_limit=1))
    with pytest.raises(ValueError):
        node.receive(SignedMessage.from_dict(json.loads(raw)), peer=SEEN_BY_THE_RELAY, hops=0)
    assert node.outbox("other") == () and node._seen == {} and node._hops == {}

    node.receive(genuine, peer=SEEN_BY_THE_RELAY, hops=0)
    assert node.outbox(SEEN_BY_THE_RELAY) == ()
    assert [(frame(message), hops) for message, hops in node.outbox("next")] == [(frame(genuine), 1)]


def test_forget_offers_a_message_to_that_peer_again():
    node, message = _node(), _message(1)
    node.receive(message)
    assert node.outbox("p") == ((message, 1),) and node.outbox("p") == ()
    node.forget("p", message.message_id)
    node.forget("never-seen", message.message_id)
    assert node.outbox("p") == ((message, 1),) and node.outbox("q") == ((message, 1),)
