"""Forwarding priority for a short Bluetooth contact window (#81)."""

from __future__ import annotations

import json
import random
from typing import Any, Callable

import pytest

from bt.bluetooth import (
    FORWARD_QUOTA, PRIORITY_CRITICAL, PRIORITY_NORMAL, MessageStore, SignedMessage, bluetooth_peer_id,
    priority_class,
)
from bt.canonical import canonical_bytes, record_id
from bt.keys import Keypair

AUTHOR = Keypair.from_private_hex("00" * 31 + "01")
OTHER = Keypair.from_private_hex("00" * 31 + "03")
RELAY = Keypair.from_private_hex("00" * 31 + "02")
RELAY_ID = bluetooth_peer_id(RELAY.public_hex)
T0 = 1_750_000_000
NOW = T0 + 10_000
CRITICAL_TAG = {"priority": "critical"}
SIGNED_KEYS = ("created_at", "message_type", "nonce", "payload", "protocol", "sender")


def _message(
    index: int, *, critical: bool = False, created_at: int | None = None, key: Keypair = AUTHOR,
    version: int = 1, payload: dict | None = None, message_type: str = "record",
) -> SignedMessage:
    """A genuine message signed by ``key``; ``index`` sets its nonce and, by default, its age."""
    if payload is None:
        payload = {"cid": f"sha256:{index}", **(CRITICAL_TAG if critical else {})}
    unsigned = {
        "created_at": T0 + index if created_at is None else created_at, "message_type": message_type,
        "nonce": f"n{index}", "payload": payload, "protocol": f"bt.bluetooth.v{version}",
        "sender": bluetooth_peer_id(key.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": key.public_hex, "signature": key.sign(canonical_bytes(unsigned))})


def _store(messages: list[SignedMessage], **options: Any) -> MessageStore:
    store = MessageStore(clock=lambda: NOW, rate_limit=10_000, **options)
    for message in messages:
        store.ingest(message)
    return store


def _ids(messages: list[SignedMessage]) -> list[str]:
    return [message.message_id for message in messages]


def _relay_edit(message: SignedMessage, *, sign_with: Keypair | None = None, **changes: Any) -> bytes:
    """A relay's edit of a genuine frame, with ``message_id`` recomputed to match."""
    wire = {**message.to_dict(), **changes}
    unsigned = {key: wire[key] for key in SIGNED_KEYS}
    if sign_with is not None:
        wire["signature"] = sign_with.sign(canonical_bytes(unsigned))
    wire["message_id"] = record_id("btmsg", unsigned)
    return canonical_bytes(wire)


@pytest.mark.parametrize(("payload", "version", "expected"), [
    pytest.param(CRITICAL_TAG, 1, PRIORITY_CRITICAL, id="tagged"),
    pytest.param({**CRITICAL_TAG, "cid": "sha256:x"}, 1, PRIORITY_CRITICAL, id="tagged with other fields"),
    pytest.param({}, 1, PRIORITY_NORMAL, id="untagged"),
    pytest.param({"priority": "normal"}, 1, PRIORITY_NORMAL, id="normal tag"),
    pytest.param({"priority": "CRITICAL"}, 1, PRIORITY_NORMAL, id="wrong case"),
    pytest.param({"priority": "critical "}, 1, PRIORITY_NORMAL, id="trailing space"),
    pytest.param({"priority": ["critical"]}, 1, PRIORITY_NORMAL, id="list"),
    pytest.param({"priority": PRIORITY_CRITICAL}, 1, PRIORITY_NORMAL, id="class number"),
    pytest.param({"meta": CRITICAL_TAG}, 1, PRIORITY_NORMAL, id="nested"),
    pytest.param(CRITICAL_TAG, 2, PRIORITY_NORMAL, id="relay-only version"),
])
def test_priority_class_comes_only_from_the_signed_payload_tag(payload, version, expected):
    message = _message(1, payload=payload, version=version)
    assert message.verify_signature()
    assert priority_class(message) == expected


def test_critical_messages_go_first_in_a_short_contact_window():
    normal = [_message(index) for index in range(10)]
    critical = [_message(100 + index, critical=True) for index in range(2)]
    store = _store(normal + critical)
    assert store.forward_order(2) == tuple(_ids(critical))
    assert store.forward_order(3) == (*_ids(critical), normal[0].message_id)
    assert store.forward_order() == (*_ids(critical), *_ids(normal))


@pytest.mark.parametrize("critical", [False, True], ids=["normal", "critical"])
def test_inside_a_class_older_goes_first_then_the_lower_id(critical):
    same_age = [_message(index, created_at=T0, critical=critical) for index in range(5)]
    older = _message(10, created_at=T0 - 5, critical=critical)
    newer = _message(11, created_at=T0 + 5, critical=critical)
    store = _store([newer, *same_age, older])
    assert store.forward_order() == (older.message_id, *sorted(_ids(same_age)), newer.message_id)


def test_a_flood_of_critical_messages_cannot_starve_normal_ones():
    normal = [_message(1_000 + index) for index in range(5)]
    store = _store([*normal, *(_message(index, critical=True) for index in range(100))])
    order = store.forward_order()
    assert [order.index(key) + 1 for key in _ids(normal)] == [4, 8, 12, 16, 20]
    assert normal[0].message_id in store.forward_order(4)


def test_repeated_one_message_contacts_with_one_peer_still_reach_normal_messages():
    normal = [_message(1_000 + index) for index in range(5)]
    store = _store([*normal, *(_message(index, critical=True) for index in range(100))])
    sent: list[str] = []
    for _ in range(20):
        sent.extend(store.forward_order(1, exclude=sent))
    assert tuple(sent) == store.forward_order(20)
    assert [sent.index(key) + 1 for key in _ids(normal)] == [4, 8, 12, 16, 20]


def test_exclude_skips_what_the_peer_has_and_keeps_the_rest_in_place():
    store = _store([*(_message(index, critical=index % 2 == 0) for index in range(12))])
    full = store.forward_order()
    peer_has = set(full[1::3]) | {"btmsg_" + "f" * 32}
    assert store.forward_order(exclude=peer_has) == tuple(key for key in full if key not in peer_has)
    assert store.forward_order(2, exclude=peer_has) == tuple(key for key in full if key not in peer_has)[:2]
    assert store.forward_order(exclude=full) == ()


@pytest.mark.parametrize(("critical_count", "normal_count"), [(100, 5), (5, 100), (12, 12), (2, 9), (0, 7), (7, 0)])
def test_quota_bounds_starvation_and_wastes_no_slot(critical_count, normal_count):
    critical = [_message(index, critical=True) for index in range(critical_count)]
    normal = [_message(1_000 + index) for index in range(normal_count)]
    critical_ids = set(_ids(critical))
    store = _store([*normal, *critical])
    order = store.forward_order()
    assert sorted(order) == sorted([*critical_ids, *_ids(normal)])
    classes = [PRIORITY_CRITICAL if key in critical_ids else PRIORITY_NORMAL for key in order]
    critical_share, normal_share = FORWARD_QUOTA
    round_size = sum(FORWARD_QUOTA)
    for length in range(len(order) + 1):
        rounds = length // round_size
        assert classes[:length].count(PRIORITY_NORMAL) >= min(normal_count, rounds * normal_share)
        assert classes[:length].count(PRIORITY_CRITICAL) >= min(critical_count, rounds * critical_share)
    normal_slots = [slot for slot, kind in enumerate(classes, 1) if kind == PRIORITY_NORMAL]
    assert all(slot <= round_size * rank for rank, slot in enumerate(normal_slots, 1))
    last_normal = normal_slots[-1] if normal_slots else 0
    run = 0
    for kind in classes[:last_normal]:
        run = run + 1 if kind == PRIORITY_CRITICAL else 0
        assert run <= critical_share
    if critical_count:
        assert classes[0] == PRIORITY_CRITICAL
    for budget in (0, 1, round_size, len(order), len(order) + 5):
        assert store.forward_order(budget) == order[:budget]


def test_budget_edges_and_bad_values():
    store = _store([_message(1), _message(2, critical=True)])
    assert store.forward_order(0) == ()
    assert store.forward_order(1) == (_message(2, critical=True).message_id,)
    assert MessageStore().forward_order() == () == MessageStore().forward_order(1)
    for bad in (-1, 1.0, True, "1"):
        with pytest.raises(ValueError, match="budget"):
            store.forward_order(bad)


@pytest.mark.parametrize("seed", range(5))
def test_nodes_holding_the_same_messages_pick_the_same_order(seed, tmp_path):
    messages = [
        *(_message(index, critical=index % 3 == 0, created_at=T0 + index // 4) for index in range(16)),
        *(_message(100 + index, key=OTHER, critical=index % 2 == 0, created_at=T0 + index) for index in range(6)),
        _message(200, version=2, payload=CRITICAL_TAG, created_at=T0),
    ]
    reference = _store(messages)
    shuffled = list(messages)
    random.Random(seed).shuffle(shuffled)
    log = tmp_path / "bt.jsonl"
    node = _store(shuffled, log_path=log)
    assert node.forward_order() == reference.forward_order()
    assert MessageStore(clock=lambda: NOW, log_path=log).forward_order() == reference.forward_order()


RELAY_EDITS: dict[str, Callable[[SignedMessage], bytes]] = {
    "tag added to the signed payload": lambda m: _relay_edit(m, payload={**m.payload, **CRITICAL_TAG}),
    "tag added as an unsigned wire key": lambda m: canonical_bytes({**m.to_dict(), **CRITICAL_TAG}),
    "backdated to jump the age queue": lambda m: _relay_edit(m, created_at=m.created_at - 1_000),
    "a lower message ID claimed": lambda m: canonical_bytes({**m.to_dict(), "message_id": "btmsg_" + "0" * 32}),
    "re-tagged and re-signed in the author's name": lambda m: _relay_edit(
        m, payload={**m.payload, **CRITICAL_TAG}, public_key=RELAY.public_hex, sign_with=RELAY),
    "wrapped as a newer version": lambda m: _relay_edit(m, protocol="bt.bluetooth.v2"),
}


@pytest.mark.parametrize("case", RELAY_EDITS)
def test_a_relay_cannot_raise_priority(case):
    target = _message(5)
    others = [*(_message(index) for index in range(5)), *(_message(10 + index, critical=True) for index in range(4))]
    honest = _store([*others, target])
    node = _store(others)
    with pytest.raises(ValueError):
        node.ingest(SignedMessage.from_dict(json.loads(RELAY_EDITS[case](target))))
    node.ingest(target)
    assert node.forward_order() == honest.forward_order()
    assert priority_class(node.get(target.message_id)) == PRIORITY_NORMAL


def test_a_relay_that_re_signs_as_itself_sends_its_own_message_and_the_original_stays_normal():
    target = _message(5)
    own = SignedMessage.from_dict(json.loads(_relay_edit(
        target, payload={**target.payload, **CRITICAL_TAG}, sender=RELAY_ID, public_key=RELAY.public_hex, sign_with=RELAY)))
    node = _store([target, own])
    assert own.sender == RELAY_ID and priority_class(own) == PRIORITY_CRITICAL
    assert priority_class(node.get(target.message_id)) == PRIORITY_NORMAL
    assert node.forward_order() == (own.message_id, target.message_id)


def _state(store: MessageStore, log) -> tuple:
    peers = [(sender, list(peer.nonces), peer.window, peer.count) for sender, peer in store._peers.items()]
    return store.inventory(), store.relay_inventory(), peers, log.read_bytes()


def test_priority_changes_only_order_never_verification_dedup_or_replay_state(tmp_path):
    critical, normal = _message(1, critical=True), _message(2)
    relay_only = _message(3, version=2, payload=CRITICAL_TAG)
    log = tmp_path / "bt.jsonl"
    store = _store([critical, normal, relay_only], log_path=log)
    before = _state(store, log)
    assert store.forward_order() == (critical.message_id, normal.message_id, relay_only.message_id)
    store.forward_order(1)
    assert _state(store, log) == before
    assert critical.verify() and normal.verify() and relay_only.verify_signature() and not relay_only.verify()
    assert store.ingest(critical) is False and store.ingest(normal) is False and store.ingest(relay_only) is False
    for reused in (_message(1, payload={"cid": "other"}), _message(2, critical=True, payload={"cid": "other", **CRITICAL_TAG})):
        with pytest.raises(ValueError, match="nonce"):
            store.ingest(reused)
    assert _state(store, log) == before


def test_expired_relays_are_not_forwarded():
    tick = [NOW]
    relay_only = _message(1, version=2, created_at=NOW - 10)
    current = _message(2, created_at=NOW - 10)
    store = MessageStore(clock=lambda: tick[0], relay_ttl=60)
    store.ingest(relay_only)
    store.ingest(current)
    assert set(store.forward_order()) == {relay_only.message_id, current.message_id}
    tick[0] = NOW + 100
    assert store.forward_order() == (current.message_id,)
