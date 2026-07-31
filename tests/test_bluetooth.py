from __future__ import annotations

import pytest

from bt.artifacts import ArtifactManifest, IEEE754_PAYLOAD, VFLOAT, payload_cid
from bt.bluetooth import Capability, MessageStore, SignedMessage, bluetooth_peer_id, frame
from bt.keys import Keypair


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
