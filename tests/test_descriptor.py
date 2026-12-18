"""Signed peer descriptors and bootstrap discovery (#75)."""

from __future__ import annotations

import dataclasses
import json
from typing import Any

import pytest

from bt.bluetooth import DEFAULT_RATE_LIMIT, DEFAULT_RATE_WINDOW, MessageStore, SignedMessage, bluetooth_peer_id, frame
from bt.descriptor import BASE_TRUST, DESCRIPTOR_TTL, PeerBook, PeerDescriptor, Standing, did_key
from bt.keys import Keypair

T0 = 1_797_552_000
NOW = T0 + 10
BOOT, B, C, D, MALLORY, RELAY = (Keypair.from_private_hex("00" * 31 + f"{index:02x}") for index in range(1, 7))

# The Ed25519 node-profile vector from Knitweb/pulse tests/fixtures/lightnode_vectors.json
# (node_records[0], pulse PR #382), as web/lightnode.js profileBody() builds it.
PULSE_PROFILE: dict[str, Any] = {
    "type": "node-profile", "ns": "knitweb-lightnode:v1", "version": 1, "kind": "browser-light", "channel": "web",
    "jobs": ["verify", "heartbeat"], "budget": {"duty_pct": 5, "max_threads": 1},
    "schedule": {"idle_only": True, "charging_only": True}, "platform": {"brand": "unknown", "platform": "macOS"},
    "software": "knitweb-lightnode/0.1.0", "status": "active", "delegation": None, "prev": None,
    "created_at": 1797552000000, "node_id": "did:key:z6MkvDqGT54cXesYGvABpF1UapVNwjCqRcafi4Px6Thv5T3Z",
    "pubkey": {"alg": "ed25519", "key": "ea4a6c63e29c520abef5507b132ec5f9954776aebebe7b92421eea691446d22c"},
    "sig": "c36a9b81def3fcfa511328ab50ea17b614a810b049263f254479a5a5cd437fbc"
           "60c84780ac61f901ba7c37042df76692929a03d4360e8611a813dc9fc016df07",
}
PULSE_P256_PUBKEY = {
    "alg": "ecdsa-p256",
    "key": "04088bb9ff22ab291a74c86fc677ba897baadee370cc6129b82d170ba3fc26415c"
           "442da9a716067956d91eaa02b93ad409490e87cd5e758ea6a331a1deb75ba846",
}
SHARED = ("budget", "created_at", "delegation", "jobs", "kind", "node_id", "platform", "prev", "pubkey", "software", "status")


def from_pulse(profile: dict[str, Any], **bt_only: Any) -> PeerDescriptor:
    """The field mapping in docs/ARCHITECTURE.md, pulse profile -> BT descriptor."""
    return PeerDescriptor(
        **{name: profile[name] for name in SHARED if name not in ("created_at", "jobs")},
        jobs=tuple(sorted(profile["jobs"])), created_at=profile["created_at"] // 1000, **bt_only,
    )


def to_pulse(descriptor: PeerDescriptor) -> dict[str, Any]:
    """The shared fields back in pulse units (ms)."""
    shared = {name: getattr(descriptor, name) for name in SHARED}
    return {**shared, "jobs": list(descriptor.jobs), "created_at": descriptor.created_at * 1000}


def _descriptor(key: Keypair, *, created_at: int = T0, **fields: Any) -> PeerDescriptor:
    defaults = {
        "kind": "bt-node", "platform": {"platform": "Linux"}, "jobs": ("relay", "verify"),
        "budget": {"duty_pct": 5, "max_threads": 1}, "software": "bt/0.1.0",
        "transports": (f"ble:{bluetooth_peer_id(key.public_hex)}",),
    }
    return PeerDescriptor.for_key(key, created_at=created_at, **{**defaults, **fields})


def _wire(message: SignedMessage) -> SignedMessage:
    """What a peer receives: the frame bytes, parsed strictly."""
    return SignedMessage.from_dict(json.loads(frame(message)))


def _node() -> tuple[MessageStore, PeerBook]:
    return MessageStore(clock=lambda: NOW), PeerBook(clock=lambda: NOW)


def _sync(source: MessageStore, store: MessageStore, book: PeerBook) -> None:
    """One contact: receive everything ``source`` forwards, learn the descriptors."""
    for message_id in source.forward_order():
        message = _wire(source.get(message_id))
        store.ingest(message)
        book.learn(message)


def test_did_key_matches_the_pulse_light_node_vector():
    assert did_key(PULSE_PROFILE["pubkey"]["key"]) == PULSE_PROFILE["node_id"]


def test_pulse_light_node_profile_round_trips():
    descriptor = from_pulse(PULSE_PROFILE)
    assert to_pulse(descriptor) == {**{name: PULSE_PROFILE[name] for name in SHARED}, "jobs": ["heartbeat", "verify"]}

    # The same field set under a BT key, through sign -> frame -> parse -> verify -> learn.
    profile = {**PULSE_PROFILE, "node_id": did_key(B.public_hex), "pubkey": {"alg": "ed25519", "key": B.public_hex}}
    sent = from_pulse(profile, transports=("relay:https://5mart.ml/api/relay/",)).sign(B)
    store, book = _node()
    received = _wire(sent)
    assert received.message_type == "capability" and frame(received) == frame(sent)
    assert store.ingest(received)
    learned = book.learn(received)
    assert learned is not None and learned.transports == ("relay:https://5mart.ml/api/relay/",)
    assert to_pulse(learned) == {**{name: profile[name] for name in SHARED}, "jobs": ["heartbeat", "verify"]}


def test_p256_light_node_cannot_publish_a_bt_descriptor():
    with pytest.raises(ValueError, match="Ed25519"):
        from_pulse({**PULSE_PROFILE, "pubkey": PULSE_P256_PUBKEY, "node_id": "did:key:zDnaeR1Kt9Rt1soBX5Nva4XBY2WWiLxwQpdbceYnSKnRnJvKV"})


def test_new_node_learns_the_bootstraps_verified_peers_and_never_dials_a_forgery():
    boot_store, boot_book = _node()
    genuine = {key.public_hex: _descriptor(key).sign(key) for key in (BOOT, B, C, D)}
    # Mallory's own valid signature over a descriptor naming B, pointing at Mallory's radio.
    claims_b = SignedMessage.sign("capability", {**_descriptor(B).payload(), "transports": ["ble:mallory"]}, MALLORY,
                                  created_at=T0 + 1, nonce="claims-b")
    # Mallory's key, but C's node_id.
    claims_c = SignedMessage.sign("capability", {**_descriptor(MALLORY).payload(), "node_id": did_key(C.public_hex)},
                                  MALLORY, created_at=T0 + 1, nonce="claims-c")
    plain = SignedMessage.sign("capability", {"features": ["artifact-v1"]}, RELAY, created_at=T0, nonce="plain")
    for message in (*genuine.values(), claims_b, claims_c, plain):
        assert boot_store.ingest(_wire(message))
        boot_book.learn(message)
    # B's genuine descriptor with its transport swapped after signing.
    tampered = dataclasses.replace(genuine[B.public_hex], payload={**genuine[B.public_hex].payload, "transports": ["ble:mallory"]})

    store, book = _node()
    _sync(boot_store, store, book)
    with pytest.raises(ValueError, match="signature"):
        store.ingest(tampered)
    assert book.learn(tampered) is None and book.learn(claims_b) is None and book.learn(claims_c) is None

    dialable = {item.node_id: item.transports for item in book.dial_candidates()}
    assert dialable == {did_key(key.public_hex): (f"ble:{bluetooth_peer_id(key.public_hex)}",) for key in (BOOT, B, C, D)}
    assert book.get(did_key(MALLORY.public_hex)) is None
    assert {claims_b.message_id, claims_c.message_id} <= set(store.inventory())  # relayed, never dialed
    assert book.get(bluetooth_peer_id(B.public_hex)) == book.get(did_key(B.public_hex))


def test_newest_version_wins_in_any_order_and_withdrawn_is_not_dialed():
    first = _descriptor(B).sign(B)
    withdrawn = _descriptor(B, created_at=T0 + 5, prev=first.message_id, status="withdrawn").sign(B)
    for order in ((first, withdrawn), (withdrawn, first)):
        book = PeerBook(clock=lambda: NOW)
        for message in order:
            book.learn(message)
        assert book.get(did_key(B.public_hex)).status == "withdrawn"
        assert book.dial_candidates() == () and not book.standing(did_key(B.public_hex)).profiled

    back = _descriptor(B, created_at=T0 + 6, prev=withdrawn.message_id).sign(B)
    assert book.learn(back) is not None and book.learn(back) is None
    assert [item.prev for item in book.dial_candidates()] == [withdrawn.message_id]
    assert book.dial_candidates(now=T0 + 6 + DESCRIPTOR_TTL) and not book.dial_candidates(now=T0 + 7 + DESCRIPTOR_TTL)

    no_radio = _descriptor(C, transports=()).sign(C)
    assert book.learn(no_radio) is not None and book.standing(did_key(C.public_hex)).profiled
    assert did_key(C.public_hex) not in {item.node_id for item in book.dial_candidates()}


def test_profileless_peer_relays_with_base_trust_and_default_limits():
    relayed = SignedMessage.sign("inventory", {"ids": ["sha256:abc"]}, B, created_at=T0, nonce="from-b")
    own = SignedMessage.sign("inventory", {"ids": ["sha256:def"]}, RELAY, created_at=T0, nonce="from-relay")
    store, book = _node()
    for message in (relayed, own):
        assert store.ingest(_wire(message)) and book.learn(message) is None
    assert set(store.forward_order()) == {relayed.message_id, own.message_id}

    anonymous = book.standing(bluetooth_peer_id(RELAY.public_hex))
    assert anonymous == Standing(False, BASE_TRUST, DEFAULT_RATE_LIMIT, DEFAULT_RATE_WINDOW)
    assert (store.rate_limit, store.rate_window) == (DEFAULT_RATE_LIMIT, DEFAULT_RATE_WINDOW)
    book.learn(_descriptor(B).sign(B))
    assert book.standing(did_key(B.public_hex)) == anonymous._replace(profiled=True)


@pytest.mark.parametrize(("changes", "error"), [
    ({"jobs": ("verify", "relay")}, "sorted"),
    ({"jobs": ("relay", "relay")}, "sorted"),
    ({"transports": ("",)}, "non-empty"),
    ({"platform": {"platform": "macOS", "version": "15.4"}}, "coarse"),
    ({"budget": {"duty_pct": 2.5}}, "integers"),
    ({"budget": {"duty_pct": True}}, "integers"),
    ({"status": "paused"}, "status"),
    ({"kind": ""}, "kind"),
    ({"delegation": ""}, "delegation"),
    ({"created_at": -1}, "created_at"),
    ({"node_id": did_key(C.public_hex)}, "node_id"),
    ({"pubkey": {"alg": "ed25519", "key": B.public_hex.upper()}}, "lowercase"),
])
def test_descriptor_fields_are_validated(changes, error):
    fields = {**dataclasses.asdict(_descriptor(B)), **changes}
    with pytest.raises(ValueError, match=error):
        PeerDescriptor(**fields)


def test_a_descriptor_must_be_signed_by_its_own_key():
    with pytest.raises(ValueError, match="own key"):
        _descriptor(B).sign(C)
    payload = _descriptor(B).payload()
    for broken in ({**payload, "extra": 1}, {key: value for key, value in payload.items() if key != "prev"},
                   {**payload, "jobs": "verify"}):
        message = SignedMessage.sign("capability", broken, B, created_at=T0, nonce="broken")
        assert PeerBook().learn(message) is None
