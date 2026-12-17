"""BT's short-range, record-neutral Bluetooth protocol.

This module deliberately carries *signed records*, never private keys, money or
matching logic.  A concrete radio bridge can use BLE/BlueZ while tests and
desktop nodes use the exact same framed message contract.
"""

from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Protocol

from .canonical import canonical_bytes, record_id
from .keys import Keypair, verify

PROTOCOL = "bt.bluetooth.v1"
SCHEMA_VERSION = 1
MAX_CHUNK_BYTES = 48_000
MESSAGE_TYPES = frozenset({
    "capability", "inventory", "want", "record", "chunk",
    "presence", "offer", "dm-invite", "dm-accept", "dm-ciphertext",
})


_PROTOCOL_VERSION = re.compile(r"bt\.bluetooth\.v([1-9][0-9]{0,8})")
_PUBLIC_KEY_HEX = re.compile(r"[0-9a-f]{64}")
_SIGNATURE_HEX = re.compile(r"[0-9a-f]{128}")
_REQUIRED_FIELDS = frozenset({"message_type", "sender", "public_key", "created_at", "nonce", "payload", "signature"})
_WIRE_FIELDS = _REQUIRED_FIELDS | {"protocol", "message_id"}


def protocol_version(protocol: object) -> int:
    """Return N for ``bt.bluetooth.v<N>``; any other value is not a BT message."""
    match = _PROTOCOL_VERSION.fullmatch(protocol) if isinstance(protocol, str) else None
    if match is None:
        raise ValueError("unsupported BT protocol")
    return int(match.group(1))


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
    protocol: str = PROTOCOL

    def __post_init__(self) -> None:
        protocol_version(self.protocol)

    @classmethod
    def sign(cls, message_type: str, payload: dict[str, Any], keypair: Keypair, *, created_at: int, nonce: str) -> "SignedMessage":
        if message_type not in MESSAGE_TYPES:
            raise ValueError("unknown BT message type")
        if not nonce:
            raise ValueError("nonce is required")
        sender = bluetooth_peer_id(keypair.public_hex)
        unsigned = {"created_at": created_at, "message_type": message_type, "nonce": nonce, "payload": payload, "protocol": PROTOCOL, "sender": sender}
        return cls(message_type, sender, keypair.public_hex, created_at, nonce, payload, keypair.sign(canonical_bytes(unsigned)))

    @property
    def schema_version(self) -> int:
        """The signed schema version, N in ``bt.bluetooth.v<N>``."""
        return protocol_version(self.protocol)

    @property
    def supported(self) -> bool:
        """True if this node can interpret the message, not only relay it."""
        return self.schema_version == SCHEMA_VERSION

    def unsigned_dict(self) -> dict[str, Any]:
        return {"created_at": self.created_at, "message_type": self.message_type, "nonce": self.nonce, "payload": self.payload, "protocol": self.protocol, "sender": self.sender}

    @property
    def message_id(self) -> str:
        return record_id("btmsg", self.unsigned_dict())

    def verify_signature(self) -> bool:
        """Check the frozen envelope only: sender binding and Ed25519 signature.

        This holds for every schema version, so a relay can check a newer
        message it cannot interpret. Malformed hex returns False.
        """
        if not isinstance(self.public_key, str) or not _PUBLIC_KEY_HEX.fullmatch(self.public_key):
            return False
        if not isinstance(self.signature, str) or not _SIGNATURE_HEX.fullmatch(self.signature):
            return False
        if self.sender != bluetooth_peer_id(self.public_key):
            return False
        try:
            return verify(self.public_key, canonical_bytes(self.unsigned_dict()), self.signature)
        except ValueError:
            return False

    def verify(self) -> bool:
        """True only for a supported version, a known type and a valid signature."""
        return self.supported and self.message_type in MESSAGE_TYPES and self.verify_signature()

    def to_dict(self) -> dict[str, Any]:
        return {**self.unsigned_dict(), "message_id": self.message_id, "public_key": self.public_key, "signature": self.signature}

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "SignedMessage":
        """Parse a received wire record strictly and reject a mismatched derived ID.

        A newer ``bt.bluetooth.v<N>`` parses so it can be relayed unchanged, but
        ``verify()`` stays False for it.
        """
        if not isinstance(value, dict) or not _REQUIRED_FIELDS.issubset(value):
            raise ValueError("incomplete BT message")
        if not _WIRE_FIELDS.issuperset(value):
            raise ValueError("unexpected BT message field")
        text = (value["message_type"], value["sender"], value["public_key"], value["nonce"], value["signature"])
        if not all(isinstance(item, str) for item in text) or type(value["created_at"]) is not int or not isinstance(value["payload"], dict):
            raise ValueError("malformed BT message field")
        message = cls(
            value["message_type"], value["sender"], value["public_key"], value["created_at"],
            value["nonce"], value["payload"], value["signature"], value.get("protocol", PROTOCOL),
        )
        if "message_id" in value and value["message_id"] != message.message_id:
            raise ValueError("BT message ID does not match its content")
        return message


class RadioBridge(Protocol):
    """Minimal BLE backend contract; bytes are opaque BT protocol frames."""

    async def advertise(self, payload: bytes) -> None: ...
    async def nearby(self) -> list[tuple[str, bytes]]: ...
    async def send(self, peer: str, payload: bytes) -> None: ...


@dataclass
class _PeerState:
    window: int | None = None
    count: int = 0
    nonces: dict[str, None] = field(default_factory=dict)


class MessageStore:
    """Replay-safe local inbox shared by a BLE adapter or a Pulse relay.

    Per-sender state is bounded: each sender has a fixed-window message counter
    (``rate_limit`` messages per ``rate_window`` seconds) and its last
    ``nonce_capacity`` nonces. At most ``max_peers`` senders are tracked, and the
    least recently seen sender is evicted first. Eviction forgets only nonces and
    counters; exact replays are still caught by message-ID deduplication.
    """

    def __init__(
        self, *, rate_limit: int = 60, rate_window: int = 60, nonce_capacity: int = 256,
        max_peers: int = 256, clock: Callable[[], int] | None = None,
    ) -> None:
        for name, value in (("rate_limit", rate_limit), ("rate_window", rate_window), ("nonce_capacity", nonce_capacity), ("max_peers", max_peers)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.rate_limit = rate_limit
        self.rate_window = rate_window
        self.nonce_capacity = nonce_capacity
        self.max_peers = max_peers
        self._clock = clock or (lambda: int(time.time()))
        self._messages: dict[str, SignedMessage] = {}
        self._relay: dict[str, SignedMessage] = {}
        self._peers: dict[str, _PeerState] = {}

    def ingest(self, message: SignedMessage, *, now: int | None = None, max_age: int = 300) -> bool:
        """Store a message; True only if it is new and this node can interpret it.

        A newer schema version is kept unchanged for relaying (``relay_inventory``)
        and returns False. Duplicates return False and use no quota. A bad
        signature, a stale message, a reused nonce or a sender over its rate
        limit raises ValueError. A rate-limited message is not remembered, so
        the sender can retry it in a later window.
        """
        if not (message.verify() if message.supported else message.verify_signature()):
            raise ValueError("invalid BT message signature")
        if now is not None and (message.created_at > now or now - message.created_at > max_age):
            raise ValueError("stale or future BT message")
        message_id = message.message_id
        if message_id in self._messages or message_id in self._relay:
            return False
        peer = self._peer(message.sender)
        if message.nonce in peer.nonces:
            raise ValueError("BT nonce already used by this sender")
        window = (self._clock() if now is None else now) // self.rate_window
        if peer.window != window:
            peer.window, peer.count = window, 0
        if peer.count >= self.rate_limit:
            raise ValueError("BT sender rate limit exceeded")
        peer.count += 1
        peer.nonces[message.nonce] = None
        if len(peer.nonces) > self.nonce_capacity:
            del peer.nonces[next(iter(peer.nonces))]
        if not message.supported:
            self._relay[message_id] = message
            return False
        self._messages[message_id] = message
        return True

    def inventory(self) -> tuple[str, ...]:
        """IDs of accepted messages this node can interpret."""
        return tuple(sorted(self._messages))

    def relay_inventory(self) -> tuple[str, ...]:
        """IDs of newer-version messages kept only to forward unchanged."""
        return tuple(sorted(self._relay))

    def get(self, message_id: str) -> SignedMessage | None:
        return self._messages.get(message_id) or self._relay.get(message_id)

    def _peer(self, sender: str) -> _PeerState:
        state = self._peers.pop(sender, None)
        if state is None:
            state = _PeerState()
            if len(self._peers) >= self.max_peers:
                del self._peers[next(iter(self._peers))]
        self._peers[sender] = state
        return state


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
