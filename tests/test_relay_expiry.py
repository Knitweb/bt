"""Bounded expiry for relayed messages: one absolute rule, read from signed content (#87).

A relay stops holding and forwarding a message ``relay_ttl`` seconds after its
signed ``created_at`` (``relay_ttl`` is at most ``MAX_RELAY_TTL``), or when the
signed ``expires_at`` of an offer has passed, whichever comes first. The frame
holds no TTL or hop counter to rewrite, and hops travel beside it (``max_hops``).
Interpretable messages stay in the store and its log; only relaying stops.
"""

from __future__ import annotations

import random
from typing import Any

import pytest

from bt.bluetooth import (
    MAX_RELAY_TTL, MessageStore, SignedMessage, bluetooth_peer_id, frame, relay_expired, signed_expiry,
)
from bt.canonical import canonical_bytes
from bt.gossip import Gossip
from bt.keys import Keypair
from bt.mailbox import Mailbox
from bt.status import mesh_status

SELLER = Keypair.from_private_hex("00" * 31 + "41")
BUYER = Keypair.from_private_hex("00" * 31 + "42")
BUYER_ID = bluetooth_peer_id(BUYER.public_hex)
SELLER_ID = bluetooth_peer_id(SELLER.public_hex)
T0 = 1_750_000_000
TTL = 1_000


def _message(index: int, *, kind: str = "offer", created_at: int = T0, expires_at: Any = None, version: int = 1,
             recipient: str | None = None) -> SignedMessage:
    payload: dict[str, Any] = {"summary": f"item {index}"}
    if expires_at is not None:
        payload["expires_at"] = expires_at
    if recipient is not None:
        payload["recipient"] = recipient
    unsigned = {
        "created_at": created_at, "message_type": kind, "nonce": f"x{index}", "payload": payload,
        "protocol": f"bt.bluetooth.v{version}", "sender": SELLER_ID,
    }
    return SignedMessage.from_dict({**unsigned, "public_key": SELLER.public_hex, "signature": SELLER.sign(canonical_bytes(unsigned))})


def _node(clock: list[int], **options: Any) -> Gossip:
    return Gossip(MessageStore(clock=lambda: clock[0], relay_ttl=TTL, rate_limit=10_000, **options))


# --- the rule -----------------------------------------------------------------------------------


def test_only_an_interpreted_offer_has_a_signed_expiry():
    assert signed_expiry(_message(1, expires_at=T0 + 50)) == T0 + 50
    assert signed_expiry(_message(2)) is None
    for kind in ("record", "chunk", "inventory", "dm-ciphertext"):  # captures and receipts ride in these: no expiry
        assert signed_expiry(_message(3, kind=kind, expires_at=T0 + 50)) is None
    assert signed_expiry(_message(4, expires_at=T0 + 50, version=2)) is None  # relay-only: never interpreted
    for bad in ("soon", 1.5, True, None, [T0]):
        assert signed_expiry(_message(5, expires_at=bad)) is None


def test_expiry_is_the_earlier_of_the_ttl_and_the_signed_expiry_on_both_edges():
    offer = _message(1, expires_at=T0 + 400)
    assert not relay_expired(offer, T0 + 400, TTL) and relay_expired(offer, T0 + 401, TTL)
    plain = _message(2)
    assert not relay_expired(plain, T0 + TTL, TTL) and relay_expired(plain, T0 + TTL + 1, TTL)
    forever = _message(3, expires_at=T0 + 10 * MAX_RELAY_TTL)  # a signed date cannot stretch the TTL
    assert not relay_expired(forever, T0 + TTL, TTL) and relay_expired(forever, T0 + TTL + 1, TTL)
    assert relay_expired(_message(4, expires_at=T0 - 1), T0, TTL)  # already past when it was signed


def test_the_same_clock_gives_the_same_answer_on_every_node():
    messages = [_message(index, created_at=T0 + index * 50, expires_at=T0 + index * 70) for index in range(12)]
    answers = []
    for seed in range(3):
        node = _node([T0 + 600])
        for message in random.Random(seed).sample(messages, len(messages)):
            node.receive(message)
        answers.append([frame(message) for message, _ in node.outbox("peer")])
    assert answers[0] == answers[1] == answers[2]
    assert answers[0] == [frame(m) for m in messages if not relay_expired(m, T0 + 600, TTL)] != []


# --- gossip: an expired offer stops being re-gossiped ---------------------------------------------


def test_an_offer_past_its_signed_expiry_stops_being_regossiped_but_a_capture_is_not_dropped_by_it():
    clock = [T0 + 10]
    node = _node(clock)
    offer = _message(1, expires_at=T0 + 100, created_at=T0)
    capture = _message(2, kind="record", expires_at=T0 + 100, created_at=T0)  # ``expires_at`` means nothing in a record
    for message in (offer, capture):
        assert node.receive(message) is True
    assert {m.message_id for m, _ in node.outbox("a")} == {offer.message_id, capture.message_id}

    clock[0] = T0 + 101
    assert [m for m, _ in node.outbox("b")] == [capture]
    clock[0] = T0 + TTL + 1  # the shared TTL bound: nothing is relayed for ever
    assert node.outbox("c") == ()
    assert set(node.store.inventory()) == {offer.message_id, capture.message_id}  # the store keeps what it can interpret


def test_a_relay_only_message_ignores_a_payload_expiry_it_cannot_interpret():
    clock = [T0 + 10]
    node = _node(clock)
    relay_only = _message(1, expires_at=T0 + 20, version=2)
    node.receive(relay_only)
    clock[0] = T0 + 500
    assert [m for m, _ in node.outbox("a")] == [relay_only]
    clock[0] = T0 + TTL + 1
    assert node.store.relay_inventory() == () and node.outbox("b") == ()


def test_a_relay_cannot_move_the_signed_expiry_of_an_offer():
    offer = _message(1, expires_at=T0 + 100)
    moved = {**offer.to_dict(), "payload": {**offer.payload, "expires_at": T0 + 10 * TTL}}
    moved.pop("message_id")
    with pytest.raises(ValueError):
        _node([T0]).receive(SignedMessage.from_dict(moved))


# --- mailbox: expired mail is garbage-collected ---------------------------------------------------


def test_expired_offer_mail_is_collected_and_never_replayed_while_live_mail_is_unaffected():
    clock = [T0 + 10]
    mailbox = Mailbox(_node(clock))
    short = _message(1, expires_at=T0 + 100, recipient=BUYER_ID)
    long = _message(2, expires_at=T0 + 900, recipient=BUYER_ID)
    plain = _message(3, kind="dm-ciphertext", recipient=BUYER_ID)
    for message in (short, long, plain):
        assert mailbox.deposit(message) is True

    clock[0] = T0 + 101
    assert mailbox.expire() == (short.message_id,)
    assert mailbox.get(short.message_id) is None and mailbox.deposit(short) is False
    assert {m.message_id for m in mailbox.replay(BUYER_ID)} == {long.message_id, plain.message_id}

    clock[0] = T0 + 901
    assert mailbox.expire() == (long.message_id,) and mailbox.inventory() == (plain.message_id,)


def test_a_live_forward_and_replay_is_unchanged_by_the_expiry_rule():
    clock = [T0 + 10]
    mailbox = Mailbox(_node(clock))
    mail = [_message(index, kind="dm-ciphertext", created_at=T0 + index, recipient=BUYER_ID) for index in range(8)]
    reference = MessageStore(clock=lambda: clock[0], rate_limit=10_000)
    for message in mail:
        assert mailbox.deposit(message) and reference.ingest(message)
    assert [m.message_id for m in mailbox.replay(BUYER_ID)] == list(reference.forward_order()) == [m.message_id for m in mail]


# --- status counts what gossip would still send ------------------------------------------------------


def test_status_does_not_count_an_expired_offer_as_waiting():
    clock = [T0 + 10]
    node = _node(clock)
    offer, capture = _message(1, expires_at=T0 + 100), _message(2, kind="record")
    for message in (offer, capture):
        node.receive(message)
    assert mesh_status(node, own_sender=SELLER_ID, now=T0 + 50).pending == 2
    assert mesh_status(node, own_sender=SELLER_ID, now=T0 + 101).pending == 1
    assert mesh_status(node, own_sender=SELLER_ID, now=T0 + TTL + 1).pending == 0
