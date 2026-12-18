from __future__ import annotations

import dataclasses
import json
import os

import pytest

from bt.artifacts import ArtifactManifest, IEEE754_PAYLOAD, VFLOAT, payload_cid
from bt.beacon import MarketBeacon
from bt.bluetooth import Capability, MessageStore, SignedMessage, bluetooth_peer_id, frame
from bt.canonical import canonical_bytes, record_id
from bt.keys import Keypair

GOLDEN_KEY = "00" * 31 + "01"
GOLDEN_FRAME = (
    b'{"created_at":1750000000,"message_id":"btmsg_5aaacf9217db6a01c43886e2669cdb8d",'
    b'"message_type":"inventory","nonce":"golden-1","payload":{"ids":["sha256:abc"]},'
    b'"protocol":"bt.bluetooth.v1",'
    b'"public_key":"4cb5abf6ad79fbf5abbccafcc269d85cd2651ed4b885b5869f241aedf0a5ba29",'
    b'"sender":"bt:4a67330b803d5c88757afb9328615344",'
    b'"signature":"b51e5d25cb0d13a36b3103bc8ffd2c9317a5c21d8995494834225df0375b942743cb774b'
    b'4078faba7dfa8b8e15187762d98c4e2987025279da9e7570646ef806"}'
)


def _golden() -> SignedMessage:
    return SignedMessage.sign("inventory", {"ids": ["sha256:abc"]}, Keypair.from_private_hex(GOLDEN_KEY), created_at=1_750_000_000, nonce="golden-1")


def _inventory(key: Keypair, index: int, *, nonce: str | None = None, created_at: int = 100) -> SignedMessage:
    return SignedMessage.sign("inventory", {"ids": [f"sha256:{index}"]}, key, created_at=created_at, nonce=nonce or f"n{index}")


def _future(
    key: Keypair, *, version: int = 2, message_type: str = "presence", payload: dict | None = None,
    nonce: str = "future", created_at: int = 100,
) -> SignedMessage:
    """A message as a newer node would sign it."""
    unsigned = {
        "created_at": created_at, "message_type": message_type, "nonce": nonce,
        "payload": payload if payload is not None else {"channel": "#market/PLS", "nickname": "Alice", "zone_cid": "zone:abc"},
        "protocol": f"bt.bluetooth.v{version}", "sender": bluetooth_peer_id(key.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": key.public_hex, "signature": key.sign(canonical_bytes(unsigned))})


def test_signed_bluetooth_message_is_replay_safe_and_framed():
    key = Keypair.generate()
    message = SignedMessage.sign("inventory", {"ids": ["sha256:abc"]}, key, created_at=100, nonce="one")
    inbox = MessageStore()
    assert message.verify()
    assert inbox.ingest(message, now=101)
    assert not inbox.ingest(message, now=101)
    assert inbox.inventory() == (message.message_id,)
    assert b'"protocol":"bt.bluetooth.v1"' in frame(message)
    assert SignedMessage.from_dict(message.to_dict()) == message

    malformed = message.to_dict()
    malformed["message_id"] = "btmsg_wrong"
    with pytest.raises(ValueError, match="ID"):
        SignedMessage.from_dict(malformed)


def test_message_rejects_stale_and_forged_sender():
    key = Keypair.generate()
    message = SignedMessage.sign("want", {"cid": "sha256:a"}, key, created_at=100, nonce="one")
    with pytest.raises(ValueError, match="stale"):
        MessageStore().ingest(message, now=500, max_age=30)
    forged = SignedMessage(message.message_type, "bt:wrong", message.public_key, message.created_at, message.nonce, message.payload, message.signature)
    assert not forged.verify()


def test_capability_and_numeric_manifest_are_deterministic():
    key = Keypair.generate()
    capability = Capability(bluetooth_peer_id(key.public_hex), key.public_hex, 1, ("artifact-v1", "vank-order-v1"))
    assert capability.to_dict()["peer"].startswith("bt:")
    payload = b"\x00\x00\x80?"
    manifest = ArtifactManifest(payload_cid(payload), "application/x-npy", "series.v1", IEEE754_PAYLOAD, "peer:test", 1, len(payload))
    assert manifest.manifest_id.startswith("artifact_")
    fixed = ArtifactManifest(payload_cid(b"1"), "application/cbor", "series.v1", VFLOAT, "peer:test", 1, 1, scale=10**18)
    assert fixed.scale == 10**18


def test_v1_wire_format_is_frozen_and_round_trips_between_nodes():
    message = _golden()
    assert frame(message) == GOLDEN_FRAME
    assert message.message_id == record_id("btmsg", message.unsigned_dict()) == "btmsg_5aaacf9217db6a01c43886e2669cdb8d"
    received = SignedMessage.from_dict(json.loads(GOLDEN_FRAME))
    assert received == message and received.verify() and received.schema_version == 1
    assert received.message_id == record_id("btmsg", received.unsigned_dict())


def test_mutating_any_signed_field_fails_verify():
    message, other = _golden(), Keypair.generate()

    def flip(text: str) -> str:
        return text[:-1] + ("0" if text[-1] != "0" else "1")

    mutations = {
        "message_type": ["want", "inventorz"],
        "sender": [flip(message.sender)],
        "public_key": [flip(message.public_key), message.public_key.upper(), other.public_hex],
        "created_at": [message.created_at + 1],
        "nonce": [flip(message.nonce)],
        "payload": [{"ids": ["sha256:abd"]}, {}],
        "signature": [flip(message.signature), message.signature.upper(), "zz" * 64],
        "protocol": ["bt.bluetooth.v2"],
    }
    assert set(mutations) == {item.name for item in dataclasses.fields(SignedMessage)}
    for name, values in mutations.items():
        for value in values:
            mutated = dataclasses.replace(message, **{name: value})
            assert not mutated.verify() and not mutated.verify_signature(), (name, value)
    rekeyed = dataclasses.replace(message, public_key=other.public_hex, sender=bluetooth_peer_id(other.public_hex))
    assert not rekeyed.verify()


def test_every_single_byte_flip_of_a_frame_is_rejected():
    for index in range(len(GOLDEN_FRAME)):
        for mask in (0x01, 0x20):
            mutated = bytearray(GOLDEN_FRAME)
            mutated[index] ^= mask
            try:
                parsed = SignedMessage.from_dict(json.loads(bytes(mutated)))
            except ValueError:
                continue
            assert not parsed.verify(), (index, mask)


def test_wire_parser_rejects_unknown_keys_and_loose_types():
    wire = _golden().to_dict()
    for broken in ({**wire, "extra": 1}, {**wire, "created_at": "1750000000"}, {**wire, "created_at": True}, {**wire, "nonce": 1}):
        with pytest.raises(ValueError):
            SignedMessage.from_dict(broken)


def test_replay_cache_rejects_nonce_reuse_and_replays_are_idempotent_across_nodes():
    alice, bob = Keypair.generate(), Keypair.generate()
    log = [_inventory(key, index) for index, key in enumerate([alice, bob, alice, bob])]
    node_a, node_b = MessageStore(), MessageStore()
    assert [node_a.ingest(message, now=110) for message in log] == [True] * 4
    for message in log + log[::-1] + log:
        node_b.ingest(message, now=110)
    assert node_b.inventory() == node_a.inventory()
    assert not any(node_a.ingest(message, now=110) for message in log)

    reused = _inventory(alice, 99, nonce="n0")
    with pytest.raises(ValueError, match="nonce"):
        node_a.ingest(reused, now=110)
    assert node_a.inventory() == node_b.inventory()
    assert node_a.ingest(_inventory(bob, 99, nonce="n0"), now=110)


def test_nonce_cache_is_bounded_per_sender():
    key = Keypair.generate()
    inbox = MessageStore(nonce_capacity=2)
    first = _inventory(key, 1)
    for index in (1, 2, 3):
        assert inbox.ingest(_inventory(key, index), now=110)
    assert not inbox.ingest(first, now=110)
    assert inbox.ingest(_inventory(key, 9, nonce="n1"), now=110)


def test_rate_limit_is_per_sender_and_replays_spend_no_quota():
    spammer, honest = Keypair.generate(), Keypair.generate()
    inbox = MessageStore(rate_limit=3, rate_window=60)
    first = _inventory(spammer, 0)
    assert inbox.ingest(first, now=120)
    assert not any(inbox.ingest(first, now=120) for _ in range(10))
    assert inbox.ingest(_inventory(spammer, 1), now=120) and inbox.ingest(_inventory(spammer, 2), now=121)
    late = _inventory(spammer, 3)
    for _ in range(5):
        with pytest.raises(ValueError, match="rate limit"):
            inbox.ingest(late, now=122)
    assert all(inbox.ingest(_inventory(honest, index), now=122) for index in range(3))
    assert late.message_id not in inbox.inventory()
    assert inbox.ingest(late, now=180)


def test_rate_limit_uses_injected_clock_and_bounds_tracked_peers():
    tick = [0]
    inbox = MessageStore(rate_limit=1, rate_window=10, max_peers=2, clock=lambda: tick[0])
    key = Keypair.generate()
    assert inbox.ingest(_inventory(key, 0))
    with pytest.raises(ValueError, match="rate limit"):
        inbox.ingest(_inventory(key, 1))
    tick[0] = 10
    assert inbox.ingest(_inventory(key, 1))
    for index in range(8):
        assert inbox.ingest(_inventory(Keypair.generate(), index))
    assert len(inbox._peers) == 2
    with pytest.raises(ValueError, match="positive"):
        MessageStore(rate_limit=0)


def test_unknown_future_version_is_relayed_unchanged_but_never_interpreted():
    key = Keypair.generate()
    v2 = _future(key)
    assert v2.schema_version == 2 and not v2.supported
    assert not v2.verify() and v2.verify_signature()

    node_a = MessageStore(clock=lambda: 101)
    assert node_a.ingest(v2, now=101) is False
    assert node_a.inventory() == () and node_a.relay_inventory() == (v2.message_id,)
    assert node_a.ingest(v2, now=101) is False

    hop = frame(node_a.get(v2.message_id))
    assert hop == frame(v2)
    received = SignedMessage.from_dict(json.loads(hop))
    assert received.verify_signature() and frame(received) == hop and received.message_id == v2.message_id
    node_b = MessageStore(clock=lambda: 101)
    assert node_b.ingest(received, now=101) is False and node_b.relay_inventory() == (v2.message_id,)
    with pytest.raises(ValueError):
        MarketBeacon().ingest(received, now=101)

    new_type = _future(key, version=7, message_type="v7-only", payload={}, nonce="other")
    assert node_b.ingest(new_type, now=101) is False and new_type.message_id in node_b.relay_inventory()

    forged = dataclasses.replace(v2, payload={"tampered": True})
    with pytest.raises(ValueError, match="signature"):
        MessageStore().ingest(forged, now=101)
    wire = {key_: value for key_, value in v2.to_dict().items() if key_ != "message_id"}
    for bad in ("bt.bluetooth.v0", "bt.market-beacon.v1", "bt.bluetooth.v1.1", 2):
        with pytest.raises(ValueError, match="protocol"):
            SignedMessage.from_dict({**wire, "protocol": bad})


def _state(store: MessageStore) -> tuple:
    """Inventories, exact frames and the replay cache (sender order and nonces)."""
    ids = store.inventory() + store.relay_inventory()
    peers = [(sender, list(peer.nonces)) for sender, peer in store._peers.items()]
    return store.inventory(), store.relay_inventory(), peers, {key: frame(store.get(key)) for key in ids}


def test_message_log_restart_reproduces_inventory_and_replay_cache(tmp_path):
    log, tick = tmp_path / "bt.jsonl", [100]
    alice, bob, carol = Keypair.generate(), Keypair.generate(), Keypair.generate()

    def open_store() -> MessageStore:
        return MessageStore(log_path=log, clock=lambda: tick[0], max_peers=2, nonce_capacity=2, rate_limit=3)

    node = open_store()
    accepted = [_inventory(alice, 0), _inventory(bob, 1), _future(alice, nonce="r0"), _inventory(alice, 2)]
    assert [node.ingest(message) for message in accepted] == [True, True, False, True]
    assert not node.ingest(accepted[0])
    with pytest.raises(ValueError, match="rate limit"):
        node.ingest(_inventory(alice, 3))
    with pytest.raises(ValueError, match="nonce"):
        node.ingest(_inventory(bob, 9, nonce="n1"))
    accepted.append(_inventory(carol, 4))
    assert node.ingest(accepted[-1])
    # Rejected messages are not logged and do not refresh a sender, so bob is evicted.
    assert log.read_bytes() == b"".join(frame(message) + b"\n" for message in accepted)
    assert list(node._peers) == [bluetooth_peer_id(alice.public_hex), bluetooth_peer_id(carol.public_hex)]

    restarted = open_store()
    assert _state(restarted) == _state(node)
    assert all(restarted.get(message.message_id).verify_signature() for message in accepted)
    assert not any(restarted.ingest(message) for message in accepted)
    with pytest.raises(ValueError, match="nonce"):
        restarted.ingest(_inventory(alice, 9, nonce="n2"))
    assert log.read_bytes() == b"".join(frame(message) + b"\n" for message in accepted)


def test_torn_last_log_line_is_skipped_and_next_append_starts_on_a_fresh_line(tmp_path, monkeypatch):
    log, key = tmp_path / "bt.jsonl", Keypair.generate()
    first, second, third = (_inventory(key, index) for index in range(3))
    synced: list[int] = []
    monkeypatch.setattr(os, "fsync", synced.append)
    node = MessageStore(log_path=log, clock=lambda: 100)
    assert node.ingest(first) and node.ingest(second) and synced
    whole = log.read_bytes()
    log.write_bytes(whole + frame(third)[:40])

    count = len(synced)
    restarted = MessageStore(log_path=log, clock=lambda: 100, fsync=False)
    assert restarted.inventory() == node.inventory() and log.read_bytes() == whole

    def failing_fsync(descriptor: int) -> None:
        raise OSError("disk gone")

    broken = MessageStore(log_path=log, clock=lambda: 100)
    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", failing_fsync)
        with pytest.raises(OSError, match="disk gone"):
            broken.ingest(third)
    assert log.read_bytes() == whole and broken.inventory() == node.inventory()
    with pytest.raises(OSError, match="reopen"):
        broken.ingest(third)

    assert restarted.ingest(third) and len(synced) == count
    assert log.read_bytes() == whole + frame(third) + b"\n"
    reloaded = MessageStore(log_path=log, clock=lambda: 100)
    assert reloaded.inventory() == tuple(sorted(message.message_id for message in (first, second, third)))

    lines = log.read_bytes().split(b"\n")
    lines[1] = lines[1].replace(b'"nonce":"n1"', b'"nonce":"n7"')
    log.write_bytes(b"\n".join(lines))
    with pytest.raises(ValueError, match="log line 2"):
        MessageStore(log_path=log)


def test_relays_expire_by_injected_clock_and_interpretable_messages_never_do(tmp_path):
    log, tick, key = tmp_path / "bt.jsonl", [100], Keypair.generate()
    node = MessageStore(log_path=log, relay_ttl=50, clock=lambda: tick[0])
    relay, record = _future(key, nonce="r"), _inventory(key, 0)
    assert node.ingest(relay) is False and node.ingest(record)

    tick[0] = 150
    assert node.relay_inventory() == (relay.message_id,) and node.get(relay.message_id) == relay
    assert node.get(relay.message_id, now=151) is None and node.relay_inventory(now=150) == (relay.message_id,)
    tick[0] = 151
    assert node.get(relay.message_id) is None
    assert node.relay_inventory() == () and node.expire() == ()
    assert MessageStore(log_path=log, relay_ttl=50, clock=lambda: tick[0]).relay_inventory() == ()

    tick[0] = 10**9
    assert node.inventory() == (record.message_id,) and node.get(record.message_id) == record
    size = log.stat().st_size
    assert node.ingest(relay) is False and node.relay_inventory() == ()
    assert log.stat().st_size == size
    fresh = _future(key, nonce="fresh", created_at=tick[0] - 10)
    assert node.ingest(fresh) is False and node.relay_inventory() == (fresh.message_id,)
    with pytest.raises(ValueError, match="relay_ttl"):
        MessageStore(relay_ttl=0)


def test_compaction_drops_expired_relays_and_bounds_the_log(tmp_path):
    log, tick, key = tmp_path / "bt.jsonl", [1_000], Keypair.generate()
    keep_key = Keypair.generate()
    keep = _inventory(keep_key, 0, created_at=1_000)
    node = MessageStore(log_path=log, relay_ttl=60, rate_limit=1_000, clock=lambda: tick[0], fsync=False)
    assert node.ingest(keep)
    sizes = []
    for round_ in range(5):
        for index in range(20):
            assert node.ingest(_future(key, nonce=f"{round_}-{index}", created_at=tick[0])) is False
        assert len(node.relay_inventory()) == 20
        tick[0] += 61
        assert node.compact() == 20
        sizes.append(log.stat().st_size)
    assert sizes == [len(frame(keep)) + 1] * 5

    live = _future(key, nonce="live", created_at=tick[0])
    assert node.ingest(live) is False and node.compact() == 0
    assert log.read_bytes() == frame(keep) + b"\n" + frame(live) + b"\n"
    restarted = MessageStore(log_path=log, relay_ttl=60, clock=lambda: tick[0])
    assert restarted.inventory() == (keep.message_id,) and restarted.relay_inventory() == (live.message_id,)
    assert [path.name for path in tmp_path.iterdir()] == ["bt.jsonl"]

    keep_id = keep.message_id
    keep.payload["ids"].append("sha256:mutated-after-accept")
    victim = tmp_path / "victim"
    victim.write_bytes(b"untouched")
    (tmp_path / "bt.jsonl.compact").symlink_to(victim)
    assert node.compact() == 0 and node.inventory() == (keep_id,)
    assert log.read_bytes().startswith(frame(_inventory(keep_key, 0, created_at=1_000)))
    assert victim.read_bytes() == b"untouched"
