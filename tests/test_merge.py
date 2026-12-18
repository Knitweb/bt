"""Conflict-free log merge by message ID (#17) and its deterministic replay order (#18).

``hypothesis`` is not a dependency, so the property tests draw from
``random.Random`` with fixed seeds. Timestamps come from a narrow range, so
many messages share a ``created_at`` and the message-ID tie-break is exercised.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import random
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from bt.bluetooth import MAX_CLOCK_SKEW, MessageStore, SignedMessage, bluetooth_peer_id, frame, read_log
from bt.canonical import canonical_bytes
from bt.keys import Keypair
from bt.merge import CAPTURE_MAX_AGE, EXPIRED_CAPTURE, FUTURE_CAPTURE, merge, merged_log, reconcile

KEYS = tuple(Keypair.from_private_hex("00" * 31 + f"{index:02x}") for index in (0x21, 0x22, 0x23))
T0 = 1_750_000_000


def _message(key: Keypair, index: int, *, created_at: int | None = None, version: int = 1,
             nonce: str | None = None, kind: str = "record") -> SignedMessage:
    unsigned = {
        "created_at": T0 + index if created_at is None else created_at, "message_type": kind,
        "nonce": f"n{index}" if nonce is None else nonce, "payload": {"cid": f"sha256:{index}"},
        "protocol": f"bt.bluetooth.v{version}", "sender": bluetooth_peer_id(key.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": key.public_hex, "signature": key.sign(canonical_bytes(unsigned))})


def _pool(rng: random.Random, size: int) -> list[SignedMessage]:
    """Messages from three authors, timestamps within 6 seconds, about one in ten a relay-only v2."""
    return [
        _message(rng.choice(KEYS), index, created_at=T0 + rng.randrange(6), version=2 if rng.random() < 0.1 else 1)
        for index in range(size)
    ]


def _replicas(rng: random.Random, pool: list[SignedMessage], count: int) -> list[list[SignedMessage]]:
    """Overlapping logs, each in its own arrival order and with some messages twice."""
    replicas = []
    for _ in range(count):
        log = rng.sample(pool, rng.randrange(len(pool) // 3, len(pool)))
        log += rng.sample(log, len(log) // 5)
        rng.shuffle(log)
        replicas.append(log)
    return replicas


def _expected(*logs: list[SignedMessage]) -> list[bytes]:
    """The union deduplicated by message ID, sorted by signed created_at and then message ID."""
    union = {message.message_id: message for log in logs for message in log}
    return [frame(union[key]) for key in sorted(union, key=lambda key: (union[key].created_at, key))]


@pytest.mark.parametrize("seed", range(4))
def test_every_merge_order_and_grouping_of_four_replicas_gives_one_log(seed):
    rng = random.Random(0x0017_0000 + seed)
    replicas = _replicas(rng, _pool(rng, 80), 4)
    expected = _expected(*replicas)
    logs = {merged_log(*order) for order in itertools.permutations(replicas)}
    a, b, c, d = replicas
    logs |= {
        merged_log(merge(merge(a, b), c), d), merged_log(a, merge(b, merge(c, d))),
        merged_log(merge(a, c), merge(d, b)), merged_log(merge(merge(merge(d, c), b), a)),
    }
    assert logs == {b"".join(raw + b"\n" for raw in expected)}
    assert [frame(message) for message in merge(*replicas)] == expected


@pytest.mark.parametrize("seed", range(4))
def test_merge_is_idempotent_and_ignores_duplicates(seed):
    rng = random.Random(0x0017_0100 + seed)
    (log,) = _replicas(rng, _pool(rng, 60), 1)
    once = merge(log)
    assert len(once) == len({message.message_id for message in log}) < len(log)
    assert merge(log, log) == merge(once) == merge(once, log, once) == once
    assert merge() == () and merge([], once, []) == once


def test_two_logs_of_1000_events_merge_without_conflict_in_either_order():
    """#17 acceptance: overlapping and disjoint signed events, merge(A, B) == merge(B, A) == the deduplicated union."""
    rng = random.Random(0x0017_1000)
    events = _pool(rng, 1000)
    first, second = events[:650], events[350:]
    rng.shuffle(first)
    rng.shuffle(second)
    merged = merge(first, second)
    assert merged == merge(second, first)
    assert len(merged) == len({message.message_id for message in merged}) == 1000
    assert [frame(message) for message in merged] == _expected(events)
    assert merged_log(first, second) == merged_log(second, first)


def test_equal_timestamps_order_by_ascending_message_id_on_every_run():
    """#18 acceptance: ties on signed created_at break by the canonical hash, whatever the input order."""
    tied = [_message(KEYS[index % 3], index, created_at=T0) for index in range(40)]
    ids = sorted(message.message_id for message in tied)
    for seed in range(10):
        shuffled = random.Random(seed).sample(tied, len(tied))
        assert [message.message_id for message in merge(shuffled)] == ids
    late, early = _message(KEYS[0], 100, created_at=T0 + 1), _message(KEYS[0], 101, created_at=T0 - 1)
    assert [message.message_id for message in merge([late, *tied, early])] == [early.message_id, *ids, late.message_id]


def test_replay_order_matches_forward_order_within_one_priority_class():
    """Replay and transmit order share one key, so they cannot drift apart."""
    rng = random.Random(0x0018_0001)
    pool = [message for message in _pool(rng, 60) if message.supported]
    store = MessageStore(rate_limit=1_000, clock=lambda: T0)
    for message in rng.sample(pool, len(pool)):
        store.ingest(message)
    assert store.forward_order() == tuple(message.message_id for message in merge(pool))


def test_offline_logs_from_two_devices_merge_into_a_loadable_log(tmp_path):
    """Two devices capture offline into MessageStore logs; the merged log opens as one store."""
    rng = random.Random(0x0017_0002)
    pool = _pool(rng, 50)
    clock = lambda: T0 + 10  # noqa: E731 - relays stay unexpired
    paths = [tmp_path / "phone.jsonl", tmp_path / "laptop.jsonl"]
    for path, captured in zip(paths, (pool[:30], pool[20:])):
        device = MessageStore(rate_limit=1_000, clock=clock, log_path=path)
        for message in rng.sample(captured, len(captured)):
            device.ingest(message)
    logs = [read_log(path) for path in paths]
    data = merged_log(*logs)
    assert data == merged_log(*logs[::-1])
    merged_path = tmp_path / "merged.jsonl"
    merged_path.write_bytes(data)
    assert read_log(merged_path) == merge(*logs)
    store = MessageStore(clock=clock, log_path=merged_path)
    assert store.inventory() == tuple(sorted(message.message_id for message in pool if message.supported))
    assert store.relay_inventory() == tuple(sorted(message.message_id for message in pool if not message.supported))
    assert merged_path.read_bytes() == data


def test_merge_reads_no_clock_and_applies_no_ingest_limits():
    """Old captures, a burst from one sender and one nonce reused on two devices all merge."""
    years_old = [_message(KEYS[0], index, created_at=T0 - 3 * 365 * 86_400 + index) for index in range(3)]
    burst = [_message(KEYS[1], index, created_at=T0) for index in range(200)]
    phone = _message(KEYS[2], 1, nonce="shared")
    laptop = _message(KEYS[2], 2, nonce="shared")
    store = MessageStore(clock=lambda: T0)
    store.ingest(phone)
    with pytest.raises(ValueError, match="nonce"):
        store.ingest(laptop)
    merged = merge(years_old, burst, [phone], [laptop])
    assert len(merged) == 3 + 200 + 2 and merged[:3] == tuple(years_old)


def _second_signature(key: Keypair, signed: bytes, salt: bytes) -> str:
    """Another valid Ed25519 signature by ``key`` over ``signed``, with a nonce other than the RFC 8032 one.

    Only the holder of the private key can do this. R = r·B comes from X25519 on
    the birationally equivalent curve: y = (u - 1) / (u + 1), and the sign of x
    is whichever verifies.
    """
    p, order = 2**255 - 19, 2**252 + 27742317777372353535851937790883648493
    digest = hashlib.sha512(bytes.fromhex(key.private_hex)).digest()
    secret = int.from_bytes(digest[:32], "little") & ((1 << 254) - 8) | (1 << 254)
    nonce = bytearray(hashlib.sha256(salt).digest())
    nonce[0] &= 248
    nonce[31] = nonce[31] & 127 | 64
    u = int.from_bytes(X25519PrivateKey.from_private_bytes(bytes(nonce)).public_key().public_bytes_raw(), "little")
    y = (u - 1) * pow(u + 1, p - 2, p) % p
    public = bytes.fromhex(key.public_hex)
    for sign in (0, 1):
        r_point = (y | sign << 255).to_bytes(32, "little")
        challenge = int.from_bytes(hashlib.sha512(r_point + public + signed).digest(), "little") % order
        s = (int.from_bytes(nonce, "little") + challenge * secret) % order
        signature = (r_point + s.to_bytes(32, "little")).hex()
        if SignedMessage.from_dict({**json.loads(signed), "public_key": key.public_hex, "signature": signature}).verify_signature():
            return signature
    raise AssertionError("no second signature verified")


@pytest.mark.parametrize("version", (1, 2))
def test_one_message_id_with_two_valid_signatures_keeps_the_smaller_frame(version):
    """Only the author can sign the same content twice; the merge still picks one frame on every node."""
    genuine = _message(KEYS[0], 7, version=version)
    signed = canonical_bytes(genuine.unsigned_dict())
    copies = [genuine] + [
        SignedMessage.from_dict({**genuine.to_dict(), "signature": _second_signature(KEYS[0], signed, salt)})
        for salt in (b"phone", b"laptop")
    ]
    assert len({frame(copy) for copy in copies}) == 3 and len({copy.message_id for copy in copies}) == 1
    for copy in copies:  # a store keeps whichever copy arrives first
        store = MessageStore(clock=lambda: T0)
        store.ingest(copy)
        assert frame(store.get(copy.message_id)) == frame(copy)
    smallest = min(frame(copy) for copy in copies)
    other = _message(KEYS[1], 8, version=version)
    for first, second, third in itertools.permutations(copies):
        merged = merge([first, other], [second], [third, other])
        assert [frame(message) for message in merged] == [smallest, frame(other)]


FORGERIES: dict[str, Any] = {
    "payload changed": lambda m: {**m.to_dict(), "payload": {"cid": "sha256:evil"}, "message_id": None},
    "created_at moved earlier": lambda m: {**m.to_dict(), "created_at": m.created_at - 1, "message_id": None},
    "signed by another key": lambda m: {**m.to_dict(), "public_key": KEYS[1].public_hex},
}


@pytest.mark.parametrize("case", FORGERIES)
def test_a_forged_message_never_reaches_the_merged_log(case, tmp_path):
    genuine = _message(KEYS[0], 1)
    fields = {key: value for key, value in FORGERIES[case](genuine).items() if value is not None}
    forged = SignedMessage.from_dict(fields)
    with pytest.raises(ValueError, match="invalid"):
        merge([genuine], [forged])
    log = tmp_path / "bt.jsonl"
    log.write_bytes(frame(genuine) + b"\n" + canonical_bytes(forged.to_dict()) + b"\n")
    with pytest.raises(ValueError, match="line 2"):
        read_log(log)


def test_read_log_skips_a_torn_last_line_without_changing_the_file(tmp_path):
    messages = [_message(KEYS[0], index) for index in range(3)]
    log = tmp_path / "bt.jsonl"
    data = b"".join(frame(message) + b"\n" for message in messages) + frame(messages[0])[:40]
    log.write_bytes(data)
    assert read_log(log) == tuple(messages)
    assert log.read_bytes() == data


# --- #32: offline captures expire by their signed capture time ------------------------------

DAY = 86_400


def test_reconcile_expires_a_capture_older_than_max_age_on_both_edges():
    """#32 acceptance: a capture older than its window is rejected on sync, with the expired-capture reason."""
    now = T0 + 30 * DAY
    assert CAPTURE_MAX_AGE == 7 * DAY
    held = [_message(KEYS[0], 1)]
    edge = _message(KEYS[1], 2, created_at=now - CAPTURE_MAX_AGE)
    stale = _message(KEYS[1], 3, created_at=now - CAPTURE_MAX_AGE - 1)
    fresh = _message(KEYS[2], 4, created_at=now - 60)
    result = reconcile(held, [stale, edge], [fresh], now=now)
    assert result.messages == merge(held, [edge, fresh])
    assert result.rejected == {stale.message_id: EXPIRED_CAPTURE}
    narrow = reconcile(held, [edge, fresh], now=now, max_age=60)
    assert narrow.messages == merge(held, [fresh]) and narrow.rejected == {edge.message_id: EXPIRED_CAPTURE}


def test_reconcile_never_drops_what_the_node_already_holds():
    """Re-injecting a merged envelope, or syncing the same capture again later, changes nothing."""
    rng = random.Random(0x0032_0001)
    now = T0 + 10 * DAY
    (held,) = _replicas(rng, _pool(rng, 40), 1)  # all of it captured long before now
    capture = [_message(KEYS[0], 100 + index, created_at=now - index * DAY) for index in range(10)]
    first = reconcile(held, capture, now=now)
    assert set(first.rejected) == {message.message_id for message in capture[8:]}
    assert first.messages == merge(held, capture[:8])

    later = now + 365 * DAY
    again = reconcile(first.messages, capture, held, now=later)
    assert again.messages == first.messages
    assert again.rejected == first.rejected
    assert reconcile(first.messages, first.messages, now=later) == (first.messages, {})
    assert reconcile(first.messages, now=later) == (first.messages, {})


def test_reconcile_gives_one_log_whatever_the_capture_order():
    rng = random.Random(0x0032_0002)
    now = T0 + 8 * DAY
    pool = [_message(rng.choice(KEYS), index, created_at=T0 + rng.randrange(2 * DAY)) for index in range(60)]
    captures = _replicas(rng, pool, 3)
    result = reconcile([], *captures, now=now)
    assert all(reconcile([], *order, now=now) == result for order in itertools.permutations(captures))
    assert result.rejected
    assert all(now - message.created_at <= CAPTURE_MAX_AGE for message in result.messages)
    assert all(now - message.created_at > CAPTURE_MAX_AGE for message in merge(*captures) if message.message_id in result.rejected)
    assert len(result.messages) + len(result.rejected) == len(merge(*captures))


def test_an_expired_capture_cannot_be_made_to_look_fresh_by_a_relay():
    """Moving the signed capture time breaks the signature; reconcile refuses the whole sync."""
    now = T0 + 30 * DAY
    stale = _message(KEYS[0], 1, created_at=now - 8 * DAY)
    moved = SignedMessage.from_dict({key: value for key, value in {**stale.to_dict(), "created_at": now}.items() if key != "message_id"})
    with pytest.raises(ValueError, match="invalid"):
        reconcile([], [moved], now=now)
    assert reconcile([], [stale], now=now).rejected == {stale.message_id: EXPIRED_CAPTURE}


def test_reconcile_bounds_a_future_dated_capture_by_the_default_skew_on_both_edges():
    """#79: the default bound is MAX_CLOCK_SKEW (300 s); the argument overrides it, and merge itself stays clockless."""
    now = T0
    assert MAX_CLOCK_SKEW == 300
    edge = _message(KEYS[0], 1, created_at=now + MAX_CLOCK_SKEW)
    ahead = _message(KEYS[0], 2, created_at=now + MAX_CLOCK_SKEW + 1)
    assert reconcile([], [edge, ahead], now=now) == ((edge,), {ahead.message_id: FUTURE_CAPTURE})
    assert reconcile([], [ahead], now=now, max_future_skew=MAX_CLOCK_SKEW + 1) == ((ahead,), {})
    assert reconcile([], [edge], now=now, max_future_skew=MAX_CLOCK_SKEW - 1) == ((), {edge.message_id: FUTURE_CAPTURE})
    assert merge([edge, ahead]) == (edge, ahead)  # no clock is read: the same inputs always give the same log


def test_reconcile_never_removes_a_future_dated_message_it_already_holds():
    ahead = _message(KEYS[0], 1, created_at=T0 + 3600)
    assert reconcile([ahead], [ahead], now=T0) == ((ahead,), {})


@pytest.mark.parametrize(
    "arguments",
    [{"now": 1.0}, {"now": True}, {"now": T0, "max_age": 0}, {"now": T0, "max_age": "7"}, {"now": T0, "max_future_skew": -1}, {"now": T0, "max_future_skew": None}],
)
def test_reconcile_rejects_bad_parameters(arguments):
    with pytest.raises(ValueError):
        reconcile([], [_message(KEYS[0], 1)], **arguments)


def test_reconciled_log_opens_as_a_store(tmp_path):
    now = T0 + 9 * DAY
    capture = [_message(KEYS[0], index, created_at=T0 + index * DAY) for index in range(5)]
    result = reconcile([], capture, now=now)
    path = tmp_path / "synced.jsonl"
    path.write_bytes(merged_log(result.messages))
    store = MessageStore(clock=lambda: now, log_path=path)
    assert store.inventory() == tuple(sorted(message.message_id for message in capture[2:]))
