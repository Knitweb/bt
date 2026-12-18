"""BT's short-range, record-neutral Bluetooth protocol.

This module deliberately carries *signed records*, never private keys, money or
matching logic.  A concrete radio bridge can use BLE/BlueZ while tests and
desktop nodes use the exact same framed message contract.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

from .canonical import canonical_bytes, record_id
from .keys import Keypair, verify

PROTOCOL = "bt.bluetooth.v1"
SCHEMA_VERSION = 1
MAX_CHUNK_BYTES = 48_000
MESSAGE_TYPES = frozenset({
    "capability", "inventory", "want", "record", "chunk",
    "presence", "offer", "dm-invite", "dm-accept", "dm-ciphertext",
})
DEFAULT_RATE_LIMIT = 60
DEFAULT_RATE_WINDOW = 60
"""Default per-sender ingest limit: messages per window of seconds."""
RELAY_TTL = 86_400
"""Default ``relay_ttl``: seconds a relayed message is kept after its signed ``created_at``."""
MAX_RELAY_TTL = 7 * 86_400
"""Hard maximum for ``relay_ttl``, so relay and mailbox storage is always garbage-collected."""
MAX_CLOCK_SKEW = 300
"""Default ``max_clock_skew`` (#79): seconds a signed ``created_at`` may lie ahead of the local clock.

The default is 300 s and is configurable; see ``clock_skew``. It bounds only the
future side. How old a message may be is the business of ``relay_ttl``.
"""
CLOCK_SKEW_ENV = "BT_MAX_CLOCK_SKEW"
"""Environment variable that overrides ``MAX_CLOCK_SKEW`` for a store, a mailbox or ``bt sync``."""
PRIORITY_CRITICAL = 0
PRIORITY_NORMAL = 1
FORWARD_QUOTA = (3, 1)
"""Forwarding slots per round for the critical and the normal class.

While both classes have messages waiting, at most 3 of every 4 slots go to
critical messages, so normal traffic is never starved. A class with nothing
waiting gives its slots to the other.
"""


_PROTOCOL_VERSION = re.compile(r"bt\.bluetooth\.v([1-9][0-9]{0,8})")
_PUBLIC_KEY_HEX = re.compile(r"[0-9a-f]{64}")
_SIGNATURE_HEX = re.compile(r"[0-9a-f]{128}")
_REQUIRED_FIELDS = frozenset({"message_type", "sender", "public_key", "created_at", "nonce", "payload", "protocol", "signature"})
_WIRE_FIELDS = _REQUIRED_FIELDS | {"message_id"}


def clock_skew(value: int | None = None) -> int:
    """The future-skew bound in whole seconds: ``value``, else ``BT_MAX_CLOCK_SKEW``, else ``MAX_CLOCK_SKEW``.

    An invalid setting raises ValueError and never falls back to the default:
    a bound that is silently wrong is worse than a node that does not start.
    It must be an integer from 0 to ``MAX_RELAY_TTL``, so a message is never
    held for more than ``relay_ttl`` plus this bound, and so at most twice
    ``MAX_RELAY_TTL``. Only the constructor of a store (or a CLI) reads the
    environment; ``merge`` and ``reconcile`` stay functions of their arguments.
    """
    if value is None:
        text = os.environ.get(CLOCK_SKEW_ENV)
        if text is None:
            return MAX_CLOCK_SKEW
        if not (text.isascii() and text.isdigit()):
            raise ValueError(f"{CLOCK_SKEW_ENV} must be a whole number of seconds")
        value = int(text)
    if type(value) is not int or not 0 <= value <= MAX_RELAY_TTL:
        raise ValueError("max_clock_skew must be an integer from 0 to MAX_RELAY_TTL")
    return value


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
            value["nonce"], value["payload"], value["signature"], value["protocol"],
        )
        if "message_id" in value and value["message_id"] != message.message_id:
            raise ValueError("BT message ID does not match its content")
        return message


def priority_class(message: SignedMessage) -> int:
    """Forwarding class, read only from signed content.

    A message is critical only if this node can interpret its version and its
    signed payload holds ``"priority": "critical"``. Any other value, and every
    relay-only newer version, is normal. A relay cannot add or change the tag
    without breaking the signature.
    """
    if message.supported and message.payload.get("priority") == "critical":
        return PRIORITY_CRITICAL
    return PRIORITY_NORMAL


def signed_expiry(message: SignedMessage) -> int | None:
    """The signed ``expires_at`` of an offer this node interprets, else None.

    An offer says in its signed payload until when it stands. Read only from
    signed content: a relay cannot add, move or remove it without breaking the
    signature. No other v1 type has one, and a relay-only newer version is
    never interpreted, so only ``relay_ttl`` bounds those.
    """
    expiry = message.payload.get("expires_at") if message.supported and message.message_type == "offer" else None
    return expiry if type(expiry) is int else None


def relay_expired(message: SignedMessage, clock: int, relay_ttl: int) -> bool:
    """True once a relay stops holding and forwarding ``message`` (#87).

    Absolute and signed: ``relay_ttl`` seconds after its signed ``created_at``,
    or when its signed offer expiry has passed, whichever comes first. Both
    bounds are read from the message, and the same clock gives the same answer
    on every node. The frame carries no TTL or hop counter that a relay could
    rewrite; hops travel beside it (see ``gossip``). A message may be held at
    most ``relay_ttl`` plus ``max_clock_skew`` seconds from arrival, because
    ingest refuses a ``created_at`` further ahead than that.
    """
    expiry = signed_expiry(message)
    return clock - message.created_at > relay_ttl or (expiry is not None and clock > expiry)


def order_key(item: tuple[str, SignedMessage]) -> tuple[int, str]:
    """Sort key of a ``(message_id, message)`` pair: signed ``created_at``, then message ID.

    Read only from signed content, so every node holding the same messages
    derives the same order. Transmit order and replay order (``merge``) share it.
    """
    return item[1].created_at, item[0]


def transmit_order(held: Iterable[tuple[str, SignedMessage]]) -> list[str]:
    """Message IDs of ``(message_id, message)`` pairs in transmit order.

    Within a ``priority_class``, older signed ``created_at`` goes first, then the
    lower message ID. Classes take turns by ``FORWARD_QUOTA``, critical first.
    """
    queues: list[list[str]] = [[] for _ in FORWARD_QUOTA]
    for message_id, message in sorted(held, key=order_key):
        queues[priority_class(message)].append(message_id)
    order: list[str] = []
    cursors = [0] * len(queues)
    while any(cursor < len(queue) for cursor, queue in zip(cursors, queues)):
        for index, share in enumerate(FORWARD_QUOTA):
            taken = queues[index][cursors[index]:cursors[index] + share]
            order.extend(taken)
            cursors[index] += len(taken)
    return order


class RadioBridge(Protocol):
    """Minimal BLE backend contract, injected into ``ble.BleTransport``.

    Bytes are opaque to the radio: ``ble`` fragments of BT frames, or a short
    beacon for ``advertise``. ``nearby`` lists the peers in reach with their
    advertisement, ``send`` writes to one peer and raises OSError (such as
    ConnectionError) if the link is gone, and ``receive`` drains what peers
    wrote since the last call, as ``(peer, bytes)`` in arrival order.
    """

    async def advertise(self, payload: bytes) -> None: ...
    async def nearby(self) -> list[tuple[str, bytes]]: ...
    async def send(self, peer: str, payload: bytes) -> None: ...
    async def receive(self) -> list[tuple[str, bytes]]: ...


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
    sender whose last accepted message is oldest is evicted first. Eviction
    forgets only nonces and counters; exact replays are still caught by
    message-ID deduplication.

    With ``log_path`` every accepted message is appended, before it is stored,
    as one line holding its exact ``frame()`` bytes. A new store on the same
    path replays the log in order and rebuilds the same inventories and nonce
    caches; rate counters start empty. ``fsync`` makes each append durable
    before ``ingest`` returns.

    A relay-only message (a newer schema version) expires ``relay_ttl`` seconds
    after its signed ``created_at``, measured with ``now`` or the injected
    clock; ``relay_ttl`` is at most ``MAX_RELAY_TTL``. Expired relays leave
    ``relay_inventory``, ``get`` and, on ``compact``, the log. Messages this
    node can interpret never expire from the store, but ``Gossip`` and
    ``Mailbox`` stop relaying them by the same ``relay_expired`` rule.

    Ingest refuses a signed ``created_at`` more than ``max_clock_skew`` seconds
    ahead of the clock (#79; default ``MAX_CLOCK_SKEW``, 300 s). A date far in
    the future would otherwise stretch ``relay_ttl`` without bound. Messages
    from the past are never refused for their age alone: ``max_age`` is an
    opt-in freshness window for a caller that wants one.

    ``forward_order`` picks what to send in a short contact window: signed
    critical messages first, each class capped by ``FORWARD_QUOTA``.

    A log has one writer: one store, in one thread. Directory entries are
    synced on POSIX only. If a failed append cannot be rolled back, the store
    refuses further appends until it is reopened.
    """

    def __init__(
        self, *, rate_limit: int = DEFAULT_RATE_LIMIT, rate_window: int = DEFAULT_RATE_WINDOW, nonce_capacity: int = 256,
        max_peers: int = 256, clock: Callable[[], int] | None = None,
        relay_ttl: int = RELAY_TTL, log_path: str | os.PathLike[str] | None = None, fsync: bool = True,
        max_clock_skew: int | None = None,
    ) -> None:
        for name, value in (
            ("rate_limit", rate_limit), ("rate_window", rate_window), ("nonce_capacity", nonce_capacity),
            ("max_peers", max_peers), ("relay_ttl", relay_ttl),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if relay_ttl > MAX_RELAY_TTL:
            raise ValueError("relay_ttl must not exceed MAX_RELAY_TTL")
        self.rate_limit = rate_limit
        self.rate_window = rate_window
        self.nonce_capacity = nonce_capacity
        self.max_peers = max_peers
        self.relay_ttl = relay_ttl
        self.max_clock_skew = clock_skew(max_clock_skew)
        self.fsync = fsync
        self.log_path = None if log_path is None else Path(log_path)
        self._clock = clock or (lambda: int(time.time()))
        self._messages: dict[str, SignedMessage] = {}
        self._relay: dict[str, SignedMessage] = {}
        self._peers: dict[str, _PeerState] = {}
        self._log_broken = False
        if self.log_path is not None:
            self._load(self.log_path)

    def ingest(self, message: SignedMessage, *, now: int | None = None, max_age: int | None = None) -> bool:
        """Store a message; True only if it is new and this node can interpret it.

        A newer schema version is kept unchanged for relaying (``relay_inventory``)
        and returns False. Duplicates and relays already past ``relay_ttl``
        return False and use no quota. A bad signature, a ``created_at`` more
        than ``max_clock_skew`` ahead of ``now`` (or the clock), a message older
        than ``max_age`` if one is given, a reused nonce or a sender over its
        rate limit raises ValueError. A rejected message leaves no trace, and a
        rate-limited one is not remembered, so the sender can retry it in a
        later window.
        """
        if not (message.verify() if message.supported else message.verify_signature()):
            raise ValueError("invalid BT message signature")
        clock = self._clock() if now is None else now
        if message.created_at - clock > self.max_clock_skew:
            raise ValueError("future BT message")
        if max_age is not None and clock - message.created_at > max_age:
            raise ValueError("stale BT message")
        message_id = message.message_id
        if message_id in self._messages or message_id in self._relay:
            return False
        if not message.supported and self._expired(message, now):
            return False
        peer = self._peers.get(message.sender)
        if peer is not None and message.nonce in peer.nonces:
            raise ValueError("BT nonce already used by this sender")
        window = (self._clock() if now is None else now) // self.rate_window
        count = peer.count if peer is not None and peer.window == window else 0
        if count >= self.rate_limit:
            raise ValueError("BT sender rate limit exceeded")
        self._append(message)
        peer = self._admit(message)
        peer.window, peer.count = window, count + 1
        return message.supported

    def inventory(self) -> tuple[str, ...]:
        """IDs of accepted messages this node can interpret."""
        return tuple(sorted(self._messages))

    def relay_inventory(self, *, now: int | None = None) -> tuple[str, ...]:
        """IDs of unexpired newer-version messages kept only to forward unchanged."""
        self.expire(now=now)
        return tuple(sorted(self._relay))

    def forward_order(
        self, budget: int | None = None, *, exclude: Iterable[str] = (), now: int | None = None,
    ) -> tuple[str, ...]:
        """IDs of every message to forward, in transmit order, at most ``budget``.

        Covers ``inventory()`` and the unexpired ``relay_inventory()``. Within a
        ``priority_class``, older signed ``created_at`` goes first, then the lower
        message ID. Classes take turns by ``FORWARD_QUOTA``, critical first. The
        order depends only on signed content, so nodes holding the same messages
        pick the same order, and a smaller budget picks a prefix of a larger one.

        ``exclude`` holds IDs the peer already has, such as those sent in earlier
        contacts. They are skipped but keep their places, so repeated short
        contacts with one peer walk the same order and the quota bound holds
        across contacts. Priority changes only this order: never verification,
        dedup or replay state.
        """
        if budget is not None and (type(budget) is not int or budget < 0):
            raise ValueError("budget must be a non-negative integer")
        skip = frozenset(exclude)
        self.expire(now=now)
        order = transmit_order((*self._messages.items(), *self._relay.items()))
        picked = [message_id for message_id in order if message_id not in skip]
        return tuple(picked if budget is None else picked[:budget])

    def get(self, message_id: str, *, now: int | None = None) -> SignedMessage | None:
        message = self._messages.get(message_id)
        if message is None:
            message = self._relay.get(message_id)
            if message is not None and self._expired(message, now):
                return None
        return message

    def expire(self, *, now: int | None = None) -> tuple[str, ...]:
        """Drop relays older than ``relay_ttl`` from memory and return their IDs."""
        dropped = tuple(sorted(key for key, message in self._relay.items() if self._expired(message, now)))
        for message_id in dropped:
            del self._relay[message_id]
        return dropped

    def compact(self, *, now: int | None = None) -> int:
        """Expire relays, then atomically rewrite the log with only live lines.

        Line order and bytes are kept. Returns the number of lines removed. A
        restart after compaction no longer knows the nonces of dropped relays;
        those relays are expired, so ``ingest`` refuses them anyway.
        """
        self.expire(now=now)
        if self.log_path is None:
            return 0
        live = set(self._messages) | set(self._relay)
        lines = self.log_path.read_bytes().split(b"\n")[:-1]
        keep: list[bytes] = []
        for line in lines:
            message_id = SignedMessage.from_dict(json.loads(line)).message_id
            if message_id in live:
                live.discard(message_id)
                keep.append(line + b"\n")
        descriptor, temporary = tempfile.mkstemp(dir=self.log_path.parent, prefix=self.log_path.name + ".", suffix=".compact")
        try:
            with os.fdopen(descriptor, "wb") as log:
                log.writelines(keep)
                log.flush()
                if self.fsync:
                    os.fsync(log.fileno())
            os.replace(temporary, self.log_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temporary)
            raise
        self._sync_directory()
        return len(lines) - len(keep)

    def _expired(self, message: SignedMessage, now: int | None) -> bool:
        return relay_expired(message, self._clock() if now is None else now, self.relay_ttl)

    def _admit(self, message: SignedMessage) -> _PeerState:
        """Record an accepted message: its nonce, its sender's recency, the message."""
        peer = self._peers.pop(message.sender, None)
        if peer is None:
            peer = _PeerState()
            if len(self._peers) >= self.max_peers:
                del self._peers[next(iter(self._peers))]
        self._peers[message.sender] = peer
        peer.nonces[message.nonce] = None
        if len(peer.nonces) > self.nonce_capacity:
            del peer.nonces[next(iter(peer.nonces))]
        (self._messages if message.supported else self._relay)[message.message_id] = message
        return peer

    def _append(self, message: SignedMessage) -> None:
        if self.log_path is None:
            return
        if self._log_broken:
            raise OSError("BT message log has an unrolled-back append; reopen the store")
        with open(self.log_path, "ab") as log:
            start = log.tell()
            try:
                log.write(frame(message) + b"\n")
                log.flush()
                if self.fsync:
                    os.fsync(log.fileno())
            except BaseException:
                try:
                    log.truncate(start)
                    if self.fsync:
                        os.fsync(log.fileno())
                except OSError:
                    self._log_broken = True
                raise

    def _load(self, path: Path) -> None:
        """Replay the log in order; skip and cut off a torn last line."""
        if not path.exists():
            path.touch()
            self._sync_directory()
            return
        data = path.read_bytes()
        messages, end = _parse_log(data)
        for message in messages:
            if message.message_id not in self._messages and message.message_id not in self._relay:
                self._admit(message)
        if end < len(data):
            with open(path, "r+b") as log:
                log.truncate(end)
                if self.fsync:
                    os.fsync(log.fileno())

    def _sync_directory(self) -> None:
        if self.fsync and os.name == "posix" and self.log_path is not None:
            descriptor = os.open(self.log_path.parent, os.O_RDONLY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)


def frame(message: SignedMessage) -> bytes:
    """Canonical payload for BLE characteristics or Pulse transport adapters."""
    return canonical_bytes(message.to_dict())


def _parse_log(data: bytes) -> tuple[list[SignedMessage], int]:
    """Messages of a log in line order, and the offset just past its last whole line."""
    end = data.rfind(b"\n") + 1
    messages = []
    for number, line in enumerate(data[:end].split(b"\n")[:-1], 1):
        try:
            message = SignedMessage.from_dict(json.loads(line))
        except ValueError as exc:
            raise ValueError(f"corrupt BT message log line {number}") from exc
        valid = message.verify() if message.supported else message.verify_signature()
        if not valid or frame(message) != line:
            raise ValueError(f"corrupt BT message log line {number}")
        messages.append(message)
    return messages, end


def read_log(path: str | os.PathLike[str]) -> tuple[SignedMessage, ...]:
    """Every message of a ``MessageStore`` log, in line order, checked as a restart checks it.

    A line that does not parse, verify or re-frame to the same bytes raises
    ValueError. A torn last line is skipped; the file is never changed, so a
    log can be read while its store is open, or copied from another device.
    """
    return tuple(_parse_log(Path(path).read_bytes())[0])


BLE_SERVICE_UUID = "c8bb30d2-ec5d-4409-add7-56c07893a16c"
"""GATT service a BT peripheral advertises and serves."""
BLE_WRITE_UUID = "c146a90b-7975-4ea9-9231-8efec8f888bf"
"""Characteristic a central writes fragments to (write without response)."""
BLE_NOTIFY_UUID = "380a4caf-4679-4077-a78b-3803a1b7e270"
"""Characteristic a peripheral sends fragments on, as notifications."""


class BleakLinuxBridge:
    """Optional BLE central on ``bleak``: a ``RadioBridge`` for ``ble.BleTransport``.

    Bleak supplies a central, not a portable GATT peripheral across all Linux
    distributions. ``nearby`` connects to peripherals that advertise
    ``BLE_SERVICE_UUID``; ``send`` writes to ``BLE_WRITE_UUID``; notifications
    on ``BLE_NOTIFY_UUID`` come back from ``receive``. Node operators provide
    the BlueZ GATT server that advertises and serves that service, so
    ``advertise`` raises instead of faking radio I/O. Set the transport's
    ``mtu`` to at most the negotiated ATT MTU minus 3. Not yet run on real
    hardware.
    """

    def __init__(self, *, scan_timeout: float = 5.0) -> None:
        try:
            import bleak  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError("BT BLE support requires: pip install 'bt[ble]'") from exc
        self.bleak = bleak
        self.scan_timeout = scan_timeout
        self._clients: dict[str, Any] = {}
        self._inbox: list[tuple[str, bytes]] = []

    async def scan(self, timeout: float = 5.0) -> list[str]:
        devices = await self.bleak.BleakScanner.discover(timeout=timeout)
        return sorted(device.address for device in devices if device.address)

    async def advertise(self, payload: bytes) -> None:
        raise NotImplementedError("bleak is a BLE central; a BlueZ GATT server advertises the BT service")

    async def nearby(self) -> list[tuple[str, bytes]]:
        """Connect to new peripherals that advertise the BT service; list every connected one."""
        devices = await self.bleak.BleakScanner.discover(timeout=self.scan_timeout, service_uuids=[BLE_SERVICE_UUID])
        for device in devices:
            held = self._clients.get(device.address)
            if held is not None and held.is_connected:
                continue
            client = self.bleak.BleakClient(device)
            try:
                await client.connect()
                await client.start_notify(BLE_NOTIFY_UUID, self._notified(device.address))
            except (self.bleak.exc.BleakError, OSError):
                continue
            self._clients[device.address] = client
        for address in [address for address, client in self._clients.items() if not client.is_connected]:
            del self._clients[address]
        return [(address, b"") for address in sorted(self._clients)]

    async def send(self, peer: str, payload: bytes) -> None:
        client = self._clients.get(peer)
        if client is None or not client.is_connected:
            raise ConnectionError(f"{peer} is not connected")
        try:
            await client.write_gatt_char(BLE_WRITE_UUID, payload, response=False)
        except self.bleak.exc.BleakError as exc:
            raise ConnectionError(str(exc)) from exc

    async def receive(self) -> list[tuple[str, bytes]]:
        batch, self._inbox = self._inbox, []
        return batch

    async def close(self) -> None:
        for client in self._clients.values():
            with contextlib.suppress(self.bleak.exc.BleakError, OSError):
                await client.disconnect()
        self._clients.clear()

    def _notified(self, address: str) -> Callable[[Any, bytearray], None]:
        def received(_characteristic: Any, data: bytearray) -> None:
            self._inbox.append((address, bytes(data)))
        return received
