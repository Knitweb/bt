"""BT's short-range, record-neutral Bluetooth protocol.

This module deliberately carries *signed records*, never private keys, money or
matching logic.  A concrete radio bridge can use BLE/BlueZ while tests and
desktop nodes use the exact same framed message contract.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from typing import Any, Protocol

from .canonical import canonical_bytes, record_id
from .keys import Keypair, verify

PROTOCOL = "bt.bluetooth.v1"
MAX_CHUNK_BYTES = 48_000
MESSAGE_TYPES = frozenset({
    "capability", "inventory", "want", "record", "chunk",
    "presence", "offer", "dm-invite", "dm-accept", "dm-ciphertext",
})


def bluetooth_peer_id(public_key: str) -> str:
    if not public_key:
        raise ValueError("public key is required")
    return "bt:" + hashlib.sha256(bytes.fromhex(public_key)).hexdigest()[:32]


@dataclass(frozen=True)
class Capability:
    peer: str
    public_key: str
    created_at: int
    features: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.peer != bluetooth_peer_id(self.public_key):
            raise ValueError("peer does not match public key")
        if not isinstance(self.created_at, int) or self.created_at < 0:
            raise ValueError("created_at must be a non-negative integer")
        if tuple(sorted(set(self.features))) != self.features:
            raise ValueError("features must be unique and sorted")

    def to_dict(self) -> dict[str, Any]:
        return {"created_at": self.created_at, "features": list(self.features), "peer": self.peer, "public_key": self.public_key}


@dataclass(frozen=True)
class SignedMessage:
    message_type: str
    sender: str
    public_key: str
    created_at: int
    nonce: str
    payload: dict[str, Any]
    signature: str

    @classmethod
    def sign(cls, message_type: str, payload: dict[str, Any], keypair: Keypair, *, created_at: int, nonce: str) -> "SignedMessage":
        if message_type not in MESSAGE_TYPES:
            raise ValueError("unknown BT message type")
        if not nonce:
            raise ValueError("nonce is required")
        sender = bluetooth_peer_id(keypair.public_hex)
        unsigned = {"created_at": created_at, "message_type": message_type, "nonce": nonce, "payload": payload, "protocol": PROTOCOL, "sender": sender}
        return cls(message_type, sender, keypair.public_hex, created_at, nonce, payload, keypair.sign(canonical_bytes(unsigned)))

    def unsigned_dict(self) -> dict[str, Any]:
        return {"created_at": self.created_at, "message_type": self.message_type, "nonce": self.nonce, "payload": self.payload, "protocol": PROTOCOL, "sender": self.sender}

    @property
    def message_id(self) -> str:
        return record_id("btmsg", self.unsigned_dict())

    def verify(self) -> bool:
        return self.message_type in MESSAGE_TYPES and self.sender == bluetooth_peer_id(self.public_key) and verify(self.public_key, canonical_bytes(self.unsigned_dict()), self.signature)

    def to_dict(self) -> dict[str, Any]:
        return {**self.unsigned_dict(), "message_id": self.message_id, "public_key": self.public_key, "signature": self.signature}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "SignedMessage":
        """Parse a received canonical record and reject a mismatched derived ID."""
        required = {"message_type", "sender", "public_key", "created_at", "nonce", "payload", "signature"}
        if not required.issubset(value) or not isinstance(value["payload"], dict):
            raise ValueError("incomplete BT message")
        message = cls(
            str(value["message_type"]), str(value["sender"]), str(value["public_key"]),
            int(value["created_at"]), str(value["nonce"]), value["payload"], str(value["signature"]),
        )
        if value.get("protocol", PROTOCOL) != PROTOCOL:
            raise ValueError("unsupported BT protocol")
        if "message_id" in value and value["message_id"] != message.message_id:
            raise ValueError("BT message ID does not match its content")
        return message


class RadioBridge(Protocol):
    """Minimal BLE backend contract; bytes are opaque BT protocol frames."""

    async def advertise(self, payload: bytes) -> None: ...
    async def nearby(self) -> list[tuple[str, bytes]]: ...
    async def send(self, peer: str, payload: bytes) -> None: ...


class MessageStore:
    """Replay-safe local inbox shared by a BLE adapter or a Pulse relay."""

    def __init__(self) -> None:
        self._messages: dict[str, SignedMessage] = {}

    def ingest(self, message: SignedMessage, *, now: int | None = None, max_age: int = 300) -> bool:
        if not message.verify():
            raise ValueError("invalid BT message signature")
        if now is not None and (message.created_at > now or now - message.created_at > max_age):
            raise ValueError("stale or future BT message")
        if message.message_id in self._messages:
            return False
        self._messages[message.message_id] = message
        return True

    def inventory(self) -> tuple[str, ...]:
        return tuple(sorted(self._messages))


def frame(message: SignedMessage) -> bytes:
    """Canonical payload for BLE characteristics or Pulse transport adapters."""
    return canonical_bytes(message.to_dict())


class BleakLinuxBridge:
    """Optional Linux BLE dependency boundary.

    Bleak supplies central scanning but not a portable GATT peripheral across all
    Linux distributions.  Node operators provide the BlueZ GATT server backend;
    this class detects the optional dependency honestly instead of faking radio I/O.
    """

    def __init__(self) -> None:
        try:
            import bleak  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("BT BLE support requires: pip install 'bt[ble]'") from exc
        self.bleak = bleak

    async def scan(self, timeout: float = 5.0) -> list[str]:
        devices = await self.bleak.BleakScanner.discover(timeout=timeout)
        return sorted(device.address for device in devices if device.address)
