"""Bluetooth LE transport adapter: BT frames over a BLE link (#74).

``BleTransport`` moves ``bt.bluetooth.v1`` frames between a node's ``Gossip``
and an injected radio, any ``RadioBridge``. A BLE link takes at most ``mtu``
bytes per write, so each frame goes out as fragments and is put back together
before anything reads it. The relay never changes a byte: the receiver checks
the reassembled bytes against the SHA-256 the sender put in every fragment,
then parses them strictly and hands the message to gossip, which checks the
author's signature. A BLE peer is just another gossip link, keyed by the
radio's address for it.

A receiver acknowledges every frame that gossip took, new or a copy. A
message the sender saw no acknowledgement for within ``ack_timeout`` seconds
is offered to that link again (``Gossip.forget``), so a lost fragment, a link
that drops mid-transfer or a store that refused a message for its rate limit
only delays delivery.

These rules sit on top of the frozen wire format and do not change it; see
docs/ARCHITECTURE.md, "Bluetooth LE Transport". Fragment layout, big-endian::

    offset  size  field
         0     1  kind: 0x01 fragment
         1    16  key: the first 16 bytes of SHA-256 over the whole frame
        17     1  hops, as gossip counts them, at most 255
        18     4  size of the whole frame in bytes
        22     2  index of this fragment
        24     2  count of fragments
        26     -  fragment bytes

An acknowledgement is kind 0x02 followed by the 16-byte key.

``SimulatedAir`` is an in-memory radio for tests and demos. The real radio is
``bluetooth.BleakLinuxBridge`` (``pip install 'bt[ble]'``).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import struct
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .bluetooth import RadioBridge, SignedMessage, frame
from .gossip import Gossip

FRAGMENT = 0x01
ACK = 0x02
KEY_BYTES = 16
_HEADER = struct.Struct(">B16sBIHH")
HEADER_BYTES = _HEADER.size
"""26 bytes of link header in front of each fragment."""
MIN_MTU = 64
"""Smallest write size this adapter uses; above BLE's 23-byte default, which every current phone raises."""
DEFAULT_MTU = 182
"""Largest write on a link: the negotiated ATT MTU minus 3. iOS negotiates 185."""
MAX_FRAME_BYTES = 131_072
"""Largest frame that goes over BLE; a ``chunk`` message with ``MAX_CHUNK_BYTES`` of hex data fits."""
ACK_TIMEOUT = 30
"""Seconds to wait for an acknowledgement before a message is offered to the link again."""
REASSEMBLY_TIMEOUT = 60
"""Seconds a partial frame waits for its next fragment before it is dropped."""


def frame_key(raw: bytes) -> bytes:
    """The key every fragment of ``raw`` carries: the first 16 bytes of its SHA-256."""
    return hashlib.sha256(raw).digest()[:KEY_BYTES]


def fragment(raw: bytes, *, mtu: int = DEFAULT_MTU, hops: int = 0, max_frame_bytes: int = MAX_FRAME_BYTES) -> list[bytes]:
    """The writes that carry ``raw`` over a link taking ``mtu`` bytes per write, in order.

    Raises ValueError for an empty frame or one over ``max_frame_bytes``: such
    a frame never goes over BLE.
    """
    if type(mtu) is not int or mtu < MIN_MTU:
        raise ValueError(f"mtu must be an integer of at least {MIN_MTU}")
    if type(hops) is not int or hops < 0:
        raise ValueError("hops must be a non-negative integer")
    if not raw or len(raw) > max_frame_bytes:
        raise ValueError("frame is empty or larger than max_frame_bytes")
    step = mtu - HEADER_BYTES
    count = -(-len(raw) // step)
    if count > 0xFFFF:
        raise ValueError("frame needs more than 65535 fragments at this mtu")
    key = frame_key(raw)
    return [
        _HEADER.pack(FRAGMENT, key, min(hops, 255), len(raw), index, count) + raw[index * step:(index + 1) * step]
        for index in range(count)
    ]


@dataclass
class _Transfer:
    size: int
    count: int
    hops: int
    updated: int
    received: int = 0
    parts: dict[int, bytes] = field(default_factory=dict)


class Reassembler:
    """Puts fragments back into whole frames, per link, and drops anything inconsistent.

    A partial frame is keyed by link and frame key, so one link cannot complete
    or spoil another link's transfer. Bounds: a frame is at most
    ``max_frame_bytes`` and has at most as many fragments as a ``MIN_MTU`` link
    needs for it; at most ``max_link_transfers`` partial frames per link and
    ``max_transfers`` in all, the oldest dropped first; a partial frame with no
    new fragment for ``timeout`` seconds is dropped. An oversize frame is
    refused from its announced size, before anything is kept.
    """

    def __init__(
        self, *, max_frame_bytes: int = MAX_FRAME_BYTES, max_transfers: int = 64, max_link_transfers: int = 16,
        timeout: int = REASSEMBLY_TIMEOUT,
    ) -> None:
        for name, value in (
            ("max_frame_bytes", max_frame_bytes), ("max_transfers", max_transfers),
            ("max_link_transfers", max_link_transfers), ("timeout", timeout),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.max_frame_bytes = max_frame_bytes
        self.max_transfers = max_transfers
        self.max_link_transfers = max_link_transfers
        self.timeout = timeout
        self._max_count = -(-max_frame_bytes // (MIN_MTU - HEADER_BYTES))
        self._transfers: dict[tuple[str, bytes], _Transfer] = {}

    def feed(self, link: str, data: bytes, *, now: int) -> tuple[bytes, int] | None:
        """Add one fragment from ``link``; return ``(frame, hops)`` once its frame is whole and intact.

        ``hops`` is the lowest count any of the frame's fragments carried. An
        exact duplicate fragment returns None. Raises ValueError, keeping
        nothing, for a malformed fragment or one announcing an oversize frame.
        A fragment that does not fit its transfer (other size or count, other
        bytes at a held index, more bytes than announced) raises and drops the
        transfer, and so does a whole frame that fails the SHA-256 check.
        """
        self.expire(now=now)
        if len(data) <= HEADER_BYTES or data[0] != FRAGMENT:
            raise ValueError("not a BT fragment")
        _, key, hops, size, index, count = _HEADER.unpack_from(data)
        part = bytes(data[HEADER_BYTES:])
        if not 0 < size <= self.max_frame_bytes:
            raise ValueError("fragment announces an empty or oversize frame")
        if not 0 < count <= min(size, self._max_count) or index >= count or len(part) > size:
            raise ValueError("fragment header is inconsistent")
        slot = (link, key)
        transfer = self._transfers.get(slot)
        if transfer is None:
            transfer = self._open(slot, _Transfer(size, count, hops, now))
        held = transfer.parts.get(index)
        if (size, count) != (transfer.size, transfer.count) or (held is not None and held != part) \
                or (held is None and transfer.received + len(part) > size):
            del self._transfers[slot]
            raise ValueError("fragment does not fit its transfer")
        transfer.updated, transfer.hops = now, min(transfer.hops, hops)
        if held is not None:
            return None
        transfer.parts[index] = part
        transfer.received += len(part)
        if len(transfer.parts) < count:
            return None
        del self._transfers[slot]
        raw = b"".join(transfer.parts[number] for number in range(count))
        if len(raw) != size or frame_key(raw) != key:
            raise ValueError("reassembled frame fails its integrity check")
        return raw, transfer.hops

    def pending(self) -> tuple[tuple[str, bytes], ...]:
        """``(link, key)`` of every partial frame, oldest first."""
        return tuple(self._transfers)

    def expire(self, *, now: int) -> None:
        """Drop partial frames that had no new fragment for ``timeout`` seconds."""
        for slot in [slot for slot, transfer in self._transfers.items() if now - transfer.updated > self.timeout]:
            del self._transfers[slot]

    def _open(self, slot: tuple[str, bytes], transfer: _Transfer) -> _Transfer:
        same_link = [held for held in self._transfers if held[0] == slot[0]]
        if len(same_link) >= self.max_link_transfers:
            del self._transfers[same_link[0]]
        if len(self._transfers) >= self.max_transfers:
            del self._transfers[next(iter(self._transfers))]
        self._transfers[slot] = transfer
        return transfer


@dataclass(frozen=True)
class Exchange:
    """What one ``BleTransport.step`` did."""

    received: tuple[SignedMessage, ...] = ()
    """Messages that arrived whole and that gossip took, new ones and copies of held ones."""
    rejected: int = 0
    """Writes or frames dropped: malformed, inconsistent, failing the SHA-256 check, or refused by the store."""
    sent: tuple[str, ...] = ()
    """IDs of messages whose fragments all went out, in transmit order."""
    oversize: tuple[str, ...] = ()
    """IDs of messages over ``max_frame_bytes``; they never go out over BLE."""


class BleTransport:
    """BLE binding of a node's ``Gossip``: one ``step`` receives, acknowledges, retries and sends.

    ``step`` reads the store's clock and never passes ``now`` to gossip, so the
    ``max_age`` window does not refuse a record that waited hours for a link;
    the store's ``relay_ttl`` bounds that instead. Partial frames and
    unacknowledged sends live in memory. After a restart the node offers its
    messages again, and receivers drop the copies by message ID.

    Links are keyed by the radio's address, which is not authenticated, as
    with any gossip peer; receivers check each message's author, never the
    link. A forged acknowledgement can only stop retries over that one link.
    """

    def __init__(
        self, gossip: Gossip, radio: RadioBridge, *, mtu: int = DEFAULT_MTU, max_frame_bytes: int = MAX_FRAME_BYTES,
        ack_timeout: int = ACK_TIMEOUT, reassembler: Reassembler | None = None,
    ) -> None:
        if type(mtu) is not int or mtu < MIN_MTU:
            raise ValueError(f"mtu must be an integer of at least {MIN_MTU}")
        for name, value in (("max_frame_bytes", max_frame_bytes), ("ack_timeout", ack_timeout)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.gossip = gossip
        self.radio = radio
        self.mtu = mtu
        self.max_frame_bytes = max_frame_bytes
        self.ack_timeout = ack_timeout
        self.reassembler = reassembler or Reassembler(max_frame_bytes=max_frame_bytes)
        self.links: tuple[str, ...] = ()
        """Peers in reach at the last ``step``, for ``status.mesh_status(linked=...)``."""
        self._unacked: dict[str, dict[bytes, tuple[str, int]]] = {}

    async def step(self, budget: int | None = None) -> Exchange:
        """Receive and acknowledge what arrived, re-offer what was never acknowledged, then send.

        ``budget`` caps the messages sent to each link, as in ``Gossip.outbox``.
        """
        now = self.gossip.store._clock()
        received: list[SignedMessage] = []
        rejected = 0
        for link, data in await self.radio.receive():
            if data[:1] == bytes([ACK]) and len(data) == 1 + KEY_BYTES:
                self._unacked.get(link, {}).pop(bytes(data[1:]), None)
                continue
            try:
                whole = self.reassembler.feed(link, data, now=now)
                if whole is None:
                    continue
                raw, hops = whole
                message = SignedMessage.from_dict(json.loads(raw))
                self.gossip.receive(message, peer=link, hops=hops)
            except (ValueError, RecursionError):
                rejected += 1
                continue
            received.append(message)
            await self._write(link, [bytes([ACK]) + frame_key(raw)])
        self._retry(now)
        self.links = tuple(sorted({peer for peer, _ in await self.radio.nearby()}))
        sent: list[str] = []
        oversize: list[str] = []
        for link in self.links:
            reachable = True
            for message, hops in self.gossip.outbox(link, budget):
                raw = frame(message)
                if len(raw) > self.max_frame_bytes:
                    oversize.append(message.message_id)
                    continue
                self._unacked.setdefault(link, {})[frame_key(raw)] = (message.message_id, now)
                reachable = reachable and await self._write(link, fragment(raw, mtu=self.mtu, hops=hops, max_frame_bytes=self.max_frame_bytes))
                if reachable:
                    sent.append(message.message_id)
        return Exchange(tuple(received), rejected, tuple(sent), tuple(oversize))

    async def run(self, *, interval: float = 1.0, budget: int | None = None, stop: asyncio.Event | None = None) -> None:
        """``step`` every ``interval`` seconds until ``stop`` is set: relaying needs no user action."""
        stop = stop or asyncio.Event()
        while not stop.is_set():
            await self.step(budget)
            try:
                await asyncio.wait_for(stop.wait(), interval)
            except TimeoutError:
                pass

    def unacknowledged(self, link: str) -> tuple[str, ...]:
        """IDs of messages sent to ``link`` that it has not acknowledged yet."""
        return tuple(message_id for message_id, _ in self._unacked.get(link, {}).values())

    async def _write(self, link: str, writes: list[bytes]) -> bool:
        """Send ``writes`` to ``link`` in order; False if the link failed, and the rest is not sent."""
        try:
            for data in writes:
                await self.radio.send(link, data)
        except OSError:
            return False
        return True

    def _retry(self, now: int) -> None:
        """Forget sends older than ``ack_timeout`` with no acknowledgement, so gossip offers them again."""
        for link, waiting in list(self._unacked.items()):
            for key, (message_id, sent_at) in list(waiting.items()):
                if now - sent_at >= self.ack_timeout:
                    del waiting[key]
                    self.gossip.forget(link, message_id)
            if not waiting:
                del self._unacked[link]


Channel = Callable[[str, str, bytes], Iterable[bytes]]
"""What arrives for one write from sender to receiver: nothing (lost), the bytes, copies or altered bytes."""


class SimulatedAir:
    """In-memory radio medium for tests and demos: who is in range, and what happens to writes in flight.

    ``channel`` decides what arrives for each write; by default the bytes, once.
    With ``rng`` every ``receive`` batch is shuffled, so writes arrive out of
    order. A write to a radio out of range raises ConnectionError, as a
    dropped BLE link does.
    """

    def __init__(self, *, channel: Channel | None = None, rng: random.Random | None = None) -> None:
        self.channel: Channel = channel or (lambda sender, receiver, data: [data])
        self.rng = rng
        self._inboxes: dict[str, list[tuple[str, bytes]]] = {}
        self._adverts: dict[str, bytes] = {}
        self._links: set[frozenset[str]] = set()

    def radio(self, name: str) -> "SimulatedRadio":
        self._inboxes.setdefault(name, [])
        return SimulatedRadio(self, name)

    def link(self, first: str, second: str) -> None:
        """Bring two radios into range of each other."""
        self._links.add(frozenset((first, second)))

    def unlink(self, first: str, second: str) -> None:
        """Take two radios out of range; writes in flight still arrive."""
        self._links.discard(frozenset((first, second)))

    def in_range(self, first: str, second: str) -> bool:
        return frozenset((first, second)) in self._links


class SimulatedRadio:
    """One device's ``RadioBridge`` on a ``SimulatedAir``."""

    def __init__(self, air: SimulatedAir, name: str) -> None:
        self.air = air
        self.name = name

    async def advertise(self, payload: bytes) -> None:
        self.air._adverts[self.name] = bytes(payload)

    async def nearby(self) -> list[tuple[str, bytes]]:
        return [(peer, self.air._adverts.get(peer, b"")) for peer in sorted(self.air._inboxes)
                if peer != self.name and self.air.in_range(self.name, peer)]

    async def send(self, peer: str, payload: bytes) -> None:
        if not self.air.in_range(self.name, peer):
            raise ConnectionError(f"{peer} is out of range")
        for data in self.air.channel(self.name, peer, bytes(payload)):
            self.air._inboxes[peer].append((self.name, bytes(data)))

    async def receive(self) -> list[tuple[str, bytes]]:
        batch, self.air._inboxes[self.name] = self.air._inboxes[self.name], []
        if self.air.rng is not None:
            self.air.rng.shuffle(batch)
        return batch
