"""Mailbox relay for offline peers (#73) and its bounded expiry (#87)."""

from __future__ import annotations

import json
import random
from typing import Any

import pytest

from bt.bluetooth import MAX_CLOCK_SKEW, MAX_RELAY_TTL, MessageStore, SignedMessage, bluetooth_peer_id, frame
from bt.canonical import canonical_bytes
from bt.descriptor import PeerBook, PeerDescriptor
from bt.gossip import Gossip
from bt.keys import Keypair
from bt.mailbox import DEFAULT_QUOTA, Mailbox, recipient_of

VET = Keypair.from_private_hex("00" * 31 + "11")
NGO = Keypair.from_private_hex("00" * 31 + "12")
FORESTER = Keypair.from_private_hex("00" * 31 + "13")
NGO_ID = bluetooth_peer_id(NGO.public_hex)
FORESTER_ID = bluetooth_peer_id(FORESTER.public_hex)
T0 = 1_750_000_000
TTL = 1_000


def _mail(index: int, *, to: str = NGO_ID, key: Keypair = VET, critical: bool = False, version: int = 1,
          created_at: int | None = None, kind: str = "dm-ciphertext") -> SignedMessage:
    payload: dict[str, Any] = {"ciphertext_cid": f"cid:{index}", "recipient": to}
    if critical:
        payload["priority"] = "critical"
    unsigned = {
        "created_at": T0 + index if created_at is None else created_at, "message_type": kind, "nonce": f"m{index}",
        "payload": payload, "protocol": f"bt.bluetooth.v{version}", "sender": bluetooth_peer_id(key.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": key.public_hex, "signature": key.sign(canonical_bytes(unsigned))})


def _mailbox(clock: list[int] | None = None, *, ttl: int = TTL, max_hops: int = 7, **options: Any) -> Mailbox:
    clock = clock or [T0 + 100]
    store = MessageStore(clock=lambda: clock[0], relay_ttl=ttl, rate_limit=10_000)
    return Mailbox(Gossip(store, max_hops=max_hops), **options)


def _wire(message: SignedMessage) -> SignedMessage:
    return SignedMessage.from_dict(json.loads(frame(message)))


def test_mail_for_an_offline_peer_is_delivered_byte_for_byte_and_verifies_on_reconnect():
    mailbox = _mailbox()
    mail = _mail(1)
    assert recipient_of(mail) == NGO_ID
    assert mailbox.deposit(_wire(mail)) is True and mailbox.deposit(_wire(mail)) is False

    delivered = mailbox.replay(NGO_ID)
    assert [frame(message) for message in delivered] == [frame(mail)]
    received = _wire(delivered[0])
    assert received.verify()
    assert MessageStore(clock=lambda: T0 + 100).ingest(received) is True
    assert mailbox.replay(NGO_ID) == () and mailbox.replay(FORESTER_ID) == ()
    assert mailbox.inventory() == (mail.message_id,)


def test_only_verified_v1_mail_with_a_signed_recipient_is_held():
    mailbox = _mailbox()
    unaddressed = SignedMessage.sign("record", {"cid": "sha256:1"}, VET, created_at=T0, nonce="plain")
    blank = _mail(2, to="")
    relay_only = _mail(3, version=2)
    genuine = _mail(4)
    redirected = SignedMessage(genuine.message_type, genuine.sender, genuine.public_key, genuine.created_at,
                               genuine.nonce, {**genuine.payload, "recipient": FORESTER_ID}, genuine.signature)
    for message, reason in ((unaddressed, "recipient"), (blank, "recipient"), (relay_only, "verified"), (redirected, "verified")):
        with pytest.raises(ValueError, match=reason):
            mailbox.deposit(message)
    assert mailbox.inventory() == () and mailbox.gossip.store.inventory() == () and mailbox.gossip.seen(NGO_ID) == frozenset()


def test_replay_follows_forward_order_across_short_contacts():
    mailbox = _mailbox()
    mail = [_mail(index, critical=index % 3 != 0) for index in range(12)]
    other = [_mail(100 + index, to=FORESTER_ID) for index in range(3)]
    for message in random.Random(7).sample(mail + other, len(mail + other)):
        assert mailbox.deposit(_wire(message))

    reference = MessageStore(clock=lambda: T0 + 100, rate_limit=10_000)
    for message in mail:
        reference.ingest(message)
    expected = reference.forward_order()

    contacts = [mailbox.replay(NGO_ID, 1) for _ in range(3)] + [mailbox.replay(NGO_ID, 4), mailbox.replay(NGO_ID)]
    assert [message.message_id for contact in contacts for message in contact] == list(expected)
    assert mailbox.replay(NGO_ID, 0) == () and mailbox.replay(NGO_ID) == ()
    with pytest.raises(ValueError, match="budget"):
        mailbox.replay(NGO_ID, -1)


def test_seen_sets_deduplicate_replay_and_gossip_both_ways():
    mailbox = _mailbox()
    gossip = mailbox.gossip
    first, second, third = _mail(1), _mail(2), _mail(3)
    for message in (first, second):
        assert gossip.receive(message) and mailbox.deposit(message)

    assert [message for message, _ in gossip.outbox(NGO_ID, 1)] == [first]
    assert mailbox.replay(NGO_ID) == (second,)
    assert gossip.outbox(NGO_ID) == ()

    gossip.receive(third, peer=NGO_ID)
    assert mailbox.deposit(third) is False and mailbox.replay(NGO_ID) == ()


def test_max_hops_does_not_block_delivery_to_the_addressee():
    mailbox = _mailbox(max_hops=1)
    mail = _mail(1)
    mailbox.gossip.receive(mail, peer=FORESTER_ID, hops=1)
    assert mailbox.gossip.outbox(NGO_ID) == ()
    assert mailbox.deposit(mail) and mailbox.replay(NGO_ID) == (mail,)


def test_bounds_keep_the_oldest_mail_whatever_the_arrival_order():
    mail = [_mail(index) for index in range(10)]
    for seed in range(5):
        mailbox = _mailbox(per_recipient=4)
        for message in random.Random(seed).sample(mail, len(mail)):
            mailbox.deposit(message)
        assert mailbox.inventory() == tuple(sorted(message.message_id for message in mail[:4]))
    mailbox = _mailbox(per_recipient=4)
    for message in mail[:4]:
        assert mailbox.deposit(message)
    held = mailbox.inventory()
    assert mailbox.deposit(mail[9]) is False and mailbox.inventory() == held
    assert mailbox.deposit(_mail(-1)) is True and mail[3].message_id not in mailbox.inventory()

    mailbox = _mailbox(capacity=3)
    for message in (_mail(1), _mail(2, to=FORESTER_ID), _mail(3, key=FORESTER), _mail(4, key=NGO, to=FORESTER_ID)):
        mailbox.deposit(message)
    assert len(mailbox.inventory()) == 3 and _mail(4, key=NGO, to=FORESTER_ID).message_id not in mailbox.inventory()
    with pytest.raises(ValueError, match="capacity"):
        _mailbox(capacity=0)


def test_quota_is_per_signed_author_and_profileless_authors_get_the_default():
    assert _mailbox().quota == DEFAULT_QUOTA
    mailbox = _mailbox(quota=2)
    for index in range(4):
        mailbox.deposit(_mail(index))
    assert len(mailbox.inventory()) == 2
    assert mailbox.deposit(_mail(10, key=FORESTER)) is True

    peers = PeerBook(clock=lambda: T0 + 100)
    descriptor = PeerDescriptor.for_key(VET, kind="node", platform={}, jobs=[], budget={}, software="bt", created_at=T0)
    assert peers.learn(descriptor.sign(VET)) is not None and peers.standing(bluetooth_peer_id(VET.public_hex)).profiled
    assert peers.standing(FORESTER_ID).profiled is False
    for index in range(4, 8):
        mailbox.deposit(_mail(index))
    assert sum(mailbox.get(key).sender == bluetooth_peer_id(VET.public_hex) for key in mailbox.inventory()) == 2


def test_mail_expires_by_the_injected_clock_and_stays_in_the_store():
    clock = [T0 + 100]
    mailbox = _mailbox(clock)
    early, late = _mail(1), _mail(300)  # 200 s ahead of the clock: inside the skew bound (#79)
    for message in (early, late):
        assert mailbox.gossip.receive(message) and mailbox.deposit(message)

    clock[0] = early.created_at + TTL
    assert mailbox.inventory() == tuple(sorted((early.message_id, late.message_id)))
    clock[0] += 1
    assert mailbox.get(early.message_id) is None and mailbox.get(late.message_id) == late
    assert mailbox.inventory() == (late.message_id,)
    assert mailbox.replay(NGO_ID) == (late,)
    assert set(mailbox.gossip.store.inventory()) == {early.message_id, late.message_id}

    assert mailbox.deposit(early) is False and mailbox.inventory() == (late.message_id,)
    # A date ahead of the clock is bounded by the skew, not by the TTL: a future date cannot stretch the hold (#79).
    with pytest.raises(ValueError, match="future"):
        mailbox.deposit(_mail(2, created_at=clock[0] + MAX_CLOCK_SKEW + 1))
    assert mailbox.deposit(_mail(3, created_at=clock[0] + MAX_CLOCK_SKEW)) is True
    assert set(mailbox.inventory()) == {late.message_id, _mail(3, created_at=clock[0] + MAX_CLOCK_SKEW).message_id}


def test_expiry_is_deterministic_and_leaves_live_replay_unchanged():
    mail = [_mail(index * 100) for index in range(8)]
    now = T0 + 1_150
    results = []
    for seed in range(3):
        mailbox = _mailbox([now])
        for message in random.Random(seed).sample(mail, len(mail)):
            mailbox.deposit(message, now=T0 + 700)  # the newest mail is dated now
        results.append((mailbox.expire(now=now), [frame(message) for message in mailbox.replay(NGO_ID, now=now)]))
    assert results[0] == results[1] == results[2]
    live = [message for message in mail if now - message.created_at <= TTL]
    assert results[0][1] == [frame(message) for message in live]


def test_relay_ttl_has_a_hard_maximum():
    assert MessageStore(relay_ttl=MAX_RELAY_TTL).relay_ttl == MAX_RELAY_TTL
    with pytest.raises(ValueError, match="MAX_RELAY_TTL"):
        MessageStore(relay_ttl=MAX_RELAY_TTL + 1)
    assert _mailbox(ttl=MAX_RELAY_TTL).ttl == MAX_RELAY_TTL
