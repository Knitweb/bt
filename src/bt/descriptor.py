"""Signed peer descriptors: how BT nodes find each other without a directory.

A descriptor is an ordinary ``bt.bluetooth.v1`` ``capability`` message whose
payload describes the signing node. It travels, deduplicates and expires like
any other message, so a node that knows one bootstrap peer learns that peer's
other peers by syncing its store. The fields follow the browser light-node
profile in Knitweb/pulse (``docs/LIGHTNODE.md``); see docs/ARCHITECTURE.md for
the field mapping.

A node may also stay profileless: it publishes no descriptor and can still
relay, because receivers check each message's author, never the relay.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Callable, NamedTuple

from .bluetooth import DEFAULT_RATE_LIMIT, DEFAULT_RATE_WINDOW, SignedMessage
from .canonical import digest_hex
from .keys import Keypair

STATUSES = frozenset({"active", "withdrawn", "offline"})
DESCRIPTOR_TTL = 86_400
"""Seconds a descriptor stays fresh after its signed ``created_at``; re-sign before then."""
BASE_TRUST = 0
"""Trust every peer starts with. A descriptor alone does not raise it."""

_FIELDS = frozenset({
    "node_id", "pubkey", "delegation", "kind", "platform", "jobs", "budget",
    "software", "transports", "features", "prev", "status",
})
_PLATFORM_KEYS = frozenset({"brand", "platform"})
_PUBLIC_KEY_HEX = re.compile(r"[0-9a-f]{64}")
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def did_key(public_key: str) -> str:
    """``did:key`` of a raw Ed25519 public key (multicodec 0xed01, base58btc)."""
    raw = b"\xed\x01" + bytes.fromhex(public_key)
    number, digits = int.from_bytes(raw, "big"), ""
    while number:
        number, rest = divmod(number, 58)
        digits = _BASE58[rest] + digits
    return "did:key:z" + "1" * (len(raw) - len(raw.lstrip(b"\0"))) + digits


def _text(value: object, name: str, *, optional: bool = False) -> None:
    if optional and value is None:
        return
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")


def _tokens(value: object, name: str) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)) or not all(isinstance(item, str) and item for item in value):
        raise ValueError(f"{name} must be a list of non-empty strings")
    if list(value) != sorted(set(value)):
        raise ValueError(f"{name} must be unique and sorted")
    return tuple(value)


@dataclass(frozen=True)
class PeerDescriptor:
    """What a node says about itself. ``created_at`` is the envelope's signed time."""

    node_id: str
    pubkey: dict[str, str]
    kind: str
    platform: dict[str, str]
    jobs: tuple[str, ...]
    budget: dict[str, int]
    software: str
    created_at: int
    transports: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
    delegation: str | None = None
    prev: str | None = None
    status: str = "active"

    def __post_init__(self) -> None:
        pubkey = self.pubkey
        if not isinstance(pubkey, dict) or set(pubkey) != {"alg", "key"} or pubkey["alg"] != "ed25519":
            raise ValueError("pubkey must be {alg: ed25519, key}; BT signs with Ed25519 only")
        if not isinstance(pubkey["key"], str) or not _PUBLIC_KEY_HEX.fullmatch(pubkey["key"]):
            raise ValueError("pubkey key must be 64 lowercase hex characters")
        if self.node_id != did_key(pubkey["key"]):
            raise ValueError("node_id does not match pubkey")
        for name in ("kind", "software"):
            _text(getattr(self, name), name)
        for name in ("delegation", "prev"):
            _text(getattr(self, name), name, optional=True)
        if not isinstance(self.platform, dict) or not set(self.platform) <= _PLATFORM_KEYS \
                or not all(isinstance(value, str) for value in self.platform.values()):
            raise ValueError("platform holds only coarse brand and platform strings")
        if not isinstance(self.budget, dict) or not all(
                isinstance(key, str) and type(value) is int and value >= 0 for key, value in self.budget.items()):
            raise ValueError("budget values must be non-negative integers")
        for name in ("jobs", "transports", "features"):
            object.__setattr__(self, name, _tokens(getattr(self, name), name))
        if self.status not in STATUSES:
            raise ValueError("unknown descriptor status")
        if type(self.created_at) is not int or self.created_at < 0:
            raise ValueError("created_at must be a non-negative integer")

    @classmethod
    def for_key(cls, keypair: Keypair, **fields: Any) -> "PeerDescriptor":
        """A descriptor for ``keypair``: fills ``node_id`` and ``pubkey``."""
        return cls(node_id=did_key(keypair.public_hex), pubkey={"alg": "ed25519", "key": keypair.public_hex}, **fields)

    def payload(self) -> dict[str, Any]:
        return {
            "budget": dict(self.budget), "delegation": self.delegation, "features": list(self.features),
            "jobs": list(self.jobs), "kind": self.kind, "node_id": self.node_id, "platform": dict(self.platform),
            "prev": self.prev, "pubkey": dict(self.pubkey), "software": self.software, "status": self.status,
            "transports": list(self.transports),
        }

    def sign(self, keypair: Keypair) -> SignedMessage:
        """The ``capability`` message that carries this descriptor.

        The nonce is derived from the content, so re-signing the same version
        gives the same message and a new version gets a new nonce.
        """
        if keypair.public_hex != self.pubkey["key"]:
            raise ValueError("descriptor must be signed by its own key")
        payload = self.payload()
        nonce = "pd-" + digest_hex({"created_at": self.created_at, "payload": payload})[:32]
        return SignedMessage.sign("capability", payload, keypair, created_at=self.created_at, nonce=nonce)

    @classmethod
    def from_message(cls, message: SignedMessage) -> "PeerDescriptor":
        """Parse and bind a received descriptor; ValueError if it is not a valid one."""
        if not message.verify():
            raise ValueError("invalid descriptor signature")
        payload = message.payload
        if message.message_type != "capability" or set(payload) != _FIELDS:
            raise ValueError("not a peer descriptor")
        descriptor = cls(**payload, created_at=message.created_at)
        if descriptor.pubkey["key"] != message.public_key:
            raise ValueError("descriptor key is not the signing key")
        return descriptor


class Standing(NamedTuple):
    """How a node treats a peer. Profileless peers get base trust and default limits."""

    profiled: bool
    trust: int
    rate_limit: int
    rate_window: int


class PeerBook:
    """The newest valid descriptor per node, learned from received messages.

    Anything that fails to verify, parse or bind is dropped and never offered
    for dialing. A newer signed ``created_at`` replaces the held version, and
    the lower message ID breaks a tie, so every node converges on the same view
    whatever the arrival order. ``prev`` is kept for audit, not checked: gossip
    can skip versions.
    """

    def __init__(self, *, ttl: int = DESCRIPTOR_TTL, clock: Callable[[], int] | None = None) -> None:
        if type(ttl) is not int or ttl <= 0:
            raise ValueError("ttl must be a positive integer")
        self.ttl = ttl
        self._clock = clock or (lambda: int(time.time()))
        self._peers: dict[str, tuple[PeerDescriptor, str]] = {}
        self._senders: dict[str, str] = {}

    def learn(self, message: SignedMessage) -> PeerDescriptor | None:
        """Keep ``message`` if it is a valid descriptor newer than the held one."""
        try:
            descriptor = PeerDescriptor.from_message(message)
        except (TypeError, ValueError):
            return None
        held = self._peers.get(descriptor.node_id)
        if held is not None and (descriptor.created_at, held[1]) <= (held[0].created_at, message.message_id):
            return None
        self._peers[descriptor.node_id] = (descriptor, message.message_id)
        self._senders[message.sender] = descriptor.node_id
        return descriptor

    def get(self, peer: str) -> PeerDescriptor | None:
        """The held descriptor for a ``node_id`` or a ``bt:`` sender ID."""
        held = self._peers.get(self._senders.get(peer, peer))
        return None if held is None else held[0]

    def dial_candidates(self, *, now: int | None = None) -> tuple[PeerDescriptor, ...]:
        """Active, fresh descriptors that name at least one transport, by ``node_id``."""
        held = (self._peers[node_id][0] for node_id in sorted(self._peers))
        return tuple(item for item in held if self._live(item, now) and item.transports)

    def standing(self, peer: str, *, now: int | None = None) -> Standing:
        """Base trust and default limits for every peer, with or without a descriptor."""
        return Standing(self._live(self.get(peer), now), BASE_TRUST, DEFAULT_RATE_LIMIT, DEFAULT_RATE_WINDOW)

    def _live(self, descriptor: PeerDescriptor | None, now: int | None) -> bool:
        if descriptor is None or descriptor.status != "active":
            return False
        return (self._clock() if now is None else now) - descriptor.created_at <= self.ttl
