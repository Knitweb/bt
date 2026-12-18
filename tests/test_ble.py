"""Bluetooth LE transport adapter (#74): fragments, link faults, gossip over BLE, the bleak central."""

from __future__ import annotations

import asyncio
import json
import random
import sys
import types
from typing import Any, Callable

import pytest

from bt.ble import (
    ACK, DEFAULT_MTU, FRAGMENT, HEADER_BYTES, IDENTITY_BYTES, MAX_FRAME_BYTES, MIN_MTU, BleTransport, Reassembler,
    SimulatedAir, advertised_identity, fragment, frame_key, identity_from_advertisement,
)
from bt.bluetooth import (
    BLE_NOTIFY_UUID, BLE_SERVICE_UUID, BLE_WRITE_UUID, MAX_CHUNK_BYTES, BleakLinuxBridge, MessageStore, SignedMessage,
    bluetooth_peer_id, frame, read_log,
)
from bt.descriptor import PeerBook, PeerDescriptor
from bt.gossip import Gossip
from bt.keys import Keypair
from bt.mailbox import Mailbox
from bt.status import mesh_status

from .test_transport_conformance import GENUINE, HEADER_EDITS, INJECTIONS, RE_SIGNINGS, SENDER_SWAPS, _relay_edit

AUTHOR = Keypair.from_private_hex("00" * 31 + "01")
OTHER = Keypair.from_private_hex("00" * 31 + "03")
T0 = 1_750_000_000


def _message(index: int, *, key: Keypair = AUTHOR, critical: bool = False, **payload: Any) -> SignedMessage:
    body = {"cid": f"sha256:{index}", **payload, **({"priority": "critical"} if critical else {})}
    return SignedMessage.sign("record", body, key, created_at=T0, nonce=f"n{index}")


def _node(air: SimulatedAir, name: str, clock: list[int], *, store: MessageStore | None = None, **options: Any) -> BleTransport:
    store = store or MessageStore(clock=lambda: clock[0], rate_limit=10_000)
    return BleTransport(Gossip(store), air.radio(name), **options)


def _steps(*transports: BleTransport, rounds: int = 1, clock: list[int] | None = None, tick: int = 0) -> list[Any]:
    """Step every transport in turn, ``rounds`` times, advancing the clock by ``tick`` after each round."""
    async def go() -> list[Any]:
        reports = []
        for _ in range(rounds):
            for transport in transports:
                reports.append(await transport.step())
            if clock is not None:
                clock[0] += tick
        return reports
    return asyncio.run(go())


def _frames(transport: BleTransport) -> dict[str, bytes]:
    store = transport.gossip.store
    return {key: frame(store.get(key)) for key in store.inventory() + store.relay_inventory()}


# Fragments and reassembly.

def test_fragments_carry_the_exact_frame_with_the_link_header_beside_it():
    raw = frame(_message(1, note="x" * 400))
    for mtu in (MIN_MTU, DEFAULT_MTU, 514, len(raw) + HEADER_BYTES):
        writes = fragment(raw, mtu=mtu, hops=3)
        assert all(len(write) <= mtu and write[0] == FRAGMENT for write in writes)
        assert all(write[1:17] == frame_key(raw) and write[17] == 3 for write in writes)
        assert b"".join(write[HEADER_BYTES:] for write in writes) == raw
        reassembler = Reassembler()
        assert [reassembler.feed("a", write, now=T0) for write in writes][-1] == (raw, 3)
        assert reassembler.pending() == ()
    assert len(fragment(raw, mtu=len(raw) + HEADER_BYTES)) == 1
    assert fragment(raw, hops=999)[0][17] == 255
    for bad in ({"mtu": MIN_MTU - 1}, {"mtu": float(DEFAULT_MTU)}, {"hops": -1}):
        with pytest.raises(ValueError):
            fragment(raw, **bad)


def test_a_lost_fragment_delivers_nothing_until_it_arrives():
    raw = frame(_message(1, note="x" * 400))
    writes = fragment(raw, mtu=MIN_MTU)
    reassembler = Reassembler()
    assert [reassembler.feed("a", write, now=T0) for write in writes[:3] + writes[4:]] == [None] * (len(writes) - 1)
    assert len(reassembler.pending()) == 1
    assert reassembler.feed("a", writes[3], now=T0) == (raw, 0)


def test_reordered_and_duplicated_fragments_give_only_the_genuine_frame():
    raw = frame(_message(1, note="x" * 400))
    writes = fragment(raw, mtu=MIN_MTU)
    for seed in range(5):
        shuffled = writes * 3
        random.Random(seed).shuffle(shuffled)
        reassembler = Reassembler()
        whole = [result for write in shuffled if (result := reassembler.feed("a", write, now=T0)) is not None]
        assert whole and set(whole) == {(raw, 0)}


def test_the_lowest_hop_count_of_a_frames_fragments_is_kept():
    raw = frame(_message(1, note="x" * 400))
    near, far = fragment(raw, mtu=MIN_MTU, hops=2), fragment(raw, mtu=MIN_MTU, hops=5)
    reassembler = Reassembler()
    for write in far[:-1]:
        reassembler.feed("a", write, now=T0)
    assert reassembler.feed("a", near[0], now=T0) is None
    assert reassembler.feed("a", far[-1], now=T0) == (raw, 2)


def test_a_corrupted_fragment_fails_the_integrity_check():
    raw = frame(_message(1, note="x" * 400))
    writes = fragment(raw, mtu=MIN_MTU)
    corrupted = bytearray(writes[2])
    corrupted[-1] ^= 0x01
    reassembler = Reassembler()
    for write in writes[:2] + [bytes(corrupted)] + writes[3:-1]:
        assert reassembler.feed("a", write, now=T0) is None
    with pytest.raises(ValueError, match="integrity"):
        reassembler.feed("a", writes[-1], now=T0)
    assert reassembler.pending() == ()
    assert [reassembler.feed("a", write, now=T0) for write in writes][-1] == (raw, 0)


def _header(*, kind: int = FRAGMENT, key: bytes = b"k" * 16, hops: int = 0, size: int = 10, index: int = 0, count: int = 1) -> bytes:
    return bytes([kind]) + key + bytes([hops]) + size.to_bytes(4, "big") + index.to_bytes(2, "big") + count.to_bytes(2, "big")


MALFORMED = {
    "empty write": b"",
    "header only": _header(),
    "unknown kind": _header(kind=0x09) + b"x",
    "acknowledgement of the wrong length": bytes([ACK]) + b"k" * 15,
    "empty frame announced": _header(size=0) + b"x",
    "oversize frame announced": _header(size=MAX_FRAME_BYTES + 1) + b"x",
    "no fragments": _header(count=0) + b"x",
    "index past the count": _header(index=1, count=1) + b"x",
    "more fragments than bytes": _header(size=2, count=3) + b"x",
    "more fragments than a MIN_MTU link needs": _header(size=MAX_FRAME_BYTES, count=0xFFFF) + b"x",
    "fragment longer than the frame": _header(size=2) + b"xyz",
}


@pytest.mark.parametrize("case", MALFORMED)
def test_a_malformed_fragment_is_refused_and_nothing_is_kept(case):
    reassembler = Reassembler()
    with pytest.raises(ValueError):
        reassembler.feed("a", MALFORMED[case], now=T0)
    assert reassembler.pending() == ()


FRAME_MISFITS: dict[str, Callable[[list[bytes]], bytes]] = {
    "other bytes at a held index": lambda writes: writes[0][:-1] + bytes([writes[0][-1] ^ 1]),
    "other announced size": lambda writes: writes[0][:18] + (int.from_bytes(writes[0][18:22], "big") + 1).to_bytes(4, "big") + writes[0][22:],
    "other fragment count": lambda writes: writes[1][:24] + (len(writes) + 1).to_bytes(2, "big") + writes[1][26:],
    "more bytes than announced": lambda writes: writes[-1] + b"x" * 40,
}


@pytest.mark.parametrize("case", FRAME_MISFITS)
def test_a_fragment_that_does_not_fit_its_transfer_drops_the_transfer(case):
    raw = frame(_message(1, note="x" * 400))
    writes = fragment(raw, mtu=MIN_MTU)
    reassembler = Reassembler()
    for write in writes[:-1]:
        reassembler.feed("a", write, now=T0)
    with pytest.raises(ValueError):
        reassembler.feed("a", FRAME_MISFITS[case](writes), now=T0)
    assert reassembler.pending() == ()


def test_oversize_frames_never_cross_and_a_receiver_refuses_them_by_their_announced_size():
    with pytest.raises(ValueError, match="max_frame_bytes"):
        fragment(b"x" * (MAX_FRAME_BYTES + 1))
    small = Reassembler(max_frame_bytes=1_000)
    writes = fragment(b"{" + b"x" * 1_000 + b"}")
    with pytest.raises(ValueError, match="oversize"):
        small.feed("a", writes[0], now=T0)
    assert small.pending() == ()

    clock, air = [T0 + 1], SimulatedAir()
    sender, receiver = _node(air, "A", clock, max_frame_bytes=1_000, ack_timeout=5), _node(air, "B", clock)
    air.link("A", "B")
    big, fits = _message(1, note="x" * 1_000), _message(2)
    sender.gossip.receive(big)
    sender.gossip.receive(fits)
    first = _steps(sender, receiver, clock=clock)
    assert first[0].oversize == (big.message_id,) and first[0].sent == (fits.message_id,)
    assert _frames(receiver) == {fits.message_id: frame(fits)}
    later = _steps(sender, receiver, rounds=3, clock=clock, tick=10)
    assert all(report.sent == () and report.oversize == () for report in later)


def test_partial_frames_are_bounded_per_link_and_in_all_and_expire():
    firsts = [fragment(frame(_message(index, note="x" * 400)), mtu=MIN_MTU)[0] for index in range(6)]
    reassembler = Reassembler(max_transfers=3, max_link_transfers=2, timeout=10)
    for link, write in zip("aaabbb", firsts):
        reassembler.feed(link, write, now=T0)
    assert [link for link, _ in reassembler.pending()] == ["a", "b", "b"]
    reassembler.expire(now=T0 + 10)
    assert len(reassembler.pending()) == 3
    reassembler.expire(now=T0 + 11)
    assert reassembler.pending() == ()


def test_fragments_from_two_links_never_complete_each_other():
    raw = frame(_message(1, note="x" * 400))
    writes = fragment(raw, mtu=MIN_MTU)
    reassembler = Reassembler()
    for index, write in enumerate(writes):
        assert reassembler.feed("ab"[index % 2], write, now=T0) is None
    assert len(reassembler.pending()) == 2


def test_a_chunk_message_with_max_chunk_bytes_of_hex_data_crosses_ble():
    chunk = SignedMessage.sign("chunk", {"cid": "sha256:big", "data": "ab" * MAX_CHUNK_BYTES, "index": 0},
                               AUTHOR, created_at=T0, nonce="chunk-0")
    assert len(frame(chunk)) <= MAX_FRAME_BYTES
    clock, air = [T0 + 1], SimulatedAir()
    sender, receiver = _node(air, "A", clock), _node(air, "B", clock)
    air.link("A", "B")
    sender.gossip.receive(chunk)
    _steps(sender, receiver)
    assert _frames(receiver) == {chunk.message_id: frame(chunk)}


# The transport over a simulated radio.

def test_a_message_crosses_a_ble_link_byte_for_byte_and_is_acknowledged():
    clock, air = [T0 + 1], SimulatedAir()
    sender, receiver = _node(air, "A", clock), _node(air, "B", clock)
    message = _message(1)
    sender.gossip.receive(message)
    assert _steps(sender)[0].sent == ()  # nobody in reach yet
    air.link("A", "B")
    sent = _steps(sender)[0]
    assert sent.sent == (message.message_id,) and sender.links == ("B",)
    assert sender.unacknowledged("B") == (message.message_id,)
    got, acked = _steps(receiver, sender)
    assert got.received == (message,) and got.rejected == 0
    assert _frames(receiver) == {message.message_id: frame(message)}
    assert message.message_id in receiver.gossip.seen("A")
    assert sender.unacknowledged("B") == () and acked.sent == ()
    clock[0] += 3_600
    assert [report.sent for report in _steps(sender, receiver, rounds=2)] == [()] * 4


def _drop_writes(numbers: set[int]) -> Callable[[str, str, bytes], list[bytes]]:
    """A channel that loses the writes with these sequence numbers, counting from 0."""
    count = [0]
    def channel(sender: str, receiver: str, data: bytes) -> list[bytes]:
        count[0] += 1
        return [] if count[0] - 1 in numbers else [data]
    return channel


def test_a_lost_fragment_is_sent_again_after_the_ack_timeout():
    clock, air = [T0 + 1], SimulatedAir(channel=_drop_writes({1}))
    sender, receiver = _node(air, "A", clock, mtu=MIN_MTU, ack_timeout=30), _node(air, "B", clock, mtu=MIN_MTU)
    air.link("A", "B")
    message = _message(1, note="x" * 200)
    sender.gossip.receive(message)
    first = _steps(sender, receiver)
    assert first[0].sent == (message.message_id,) and first[1].received == ()
    assert len(receiver.reassembler.pending()) == 1
    clock[0] += 29
    assert _steps(sender)[0].sent == ()
    clock[0] += 1
    again = _steps(sender, receiver, sender)
    assert again[0].sent == (message.message_id,) and again[1].received == (message,)
    assert _frames(receiver) == {message.message_id: frame(message)} and sender.unacknowledged("B") == ()


def test_a_link_that_drops_mid_transfer_delivers_after_it_comes_back():
    clock = [T0 + 1]
    air: SimulatedAir
    def cut_after_two(sender: str, receiver: str, data: bytes) -> list[bytes]:
        if len(air._inboxes["B"]) == 2:
            air.unlink("A", "B")
        return [data]
    air = SimulatedAir(channel=cut_after_two)
    sender, receiver = _node(air, "A", clock, mtu=MIN_MTU, ack_timeout=30), _node(air, "B", clock, mtu=MIN_MTU)
    air.link("A", "B")
    message = _message(1, note="x" * 200)
    sender.gossip.receive(message)
    first = _steps(sender, receiver)
    assert first[0].sent == () and first[1].received == ()
    air.channel = lambda sender_name, receiver_name, data: [data]
    air.link("A", "B")
    clock[0] += 30
    later = _steps(sender, receiver, sender)
    assert later[1].received == (message,) and sender.unacknowledged("B") == ()


def test_a_backlog_over_the_receivers_rate_limit_arrives_in_later_windows():
    clock, air = [T0 + 1], SimulatedAir()
    sender = _node(air, "A", clock, ack_timeout=30)
    receiver = _node(air, "B", clock, store=MessageStore(clock=lambda: clock[0], rate_limit=3, rate_window=60))
    air.link("A", "B")
    messages = [_message(index) for index in range(8)]
    for message in messages:
        sender.gossip.receive(message)
    reports = _steps(sender, receiver, sender, rounds=8, clock=clock, tick=30)
    assert sum(report.rejected for report in reports) > 0
    assert _frames(receiver) == {message.message_id: frame(message) for message in messages}


def _lossy(rng: random.Random, *, loss: float, duplicate: float) -> Callable[[str, str, bytes], list[bytes]]:
    def channel(sender: str, receiver: str, data: bytes) -> list[bytes]:
        if rng.random() < loss:
            return []
        return [data, data] if rng.random() < duplicate else [data]
    return channel


@pytest.mark.parametrize("seed", range(3))
def test_a_lossy_reordering_line_delivers_every_frame_intact(seed):
    rng = random.Random(seed)
    clock = [T0 + 1]
    air = SimulatedAir(channel=_lossy(rng, loss=0.2, duplicate=0.2), rng=rng)
    names = "ABCD"
    nodes = [_node(air, name, clock, mtu=MIN_MTU, ack_timeout=10) for name in names]
    for first, second in zip(names, names[1:]):
        air.link(first, second)
    messages = [_message(index, note="x" * 150, critical=index % 2 == 0) for index in range(3)]
    messages += [_message(index, key=OTHER, note="y" * 150) for index in range(3, 6)]
    for message in messages[:3]:
        nodes[0].gossip.receive(message)
    for message in messages[3:]:
        nodes[-1].gossip.receive(message)
    expected = {message.message_id: frame(message) for message in messages}
    for _ in range(60):
        _steps(*nodes, clock=clock, tick=5)
        if all(_frames(node) == expected for node in nodes):
            break
    assert all(_frames(node) == expected for node in nodes)


def test_ble_peers_are_just_another_gossip_link():
    clock, air = [T0 + 1], SimulatedAir()
    names = "ABCDE"
    nodes = {name: _node(air, name, clock) for name in names}
    for first, second in zip(names, names[1:]):
        air.link(first, second)
    message = _message(1)
    nodes["A"].gossip.receive(message)
    reports = _steps(*nodes.values(), rounds=6)
    assert sum(len(report.sent) for report in reports) == len(names) - 1
    assert all(_frames(node) == {message.message_id: frame(message)} for node in nodes.values())
    assert nodes["E"].gossip._hops == {message.message_id: 4}
    assert nodes["C"].gossip.seen("B") == nodes["C"].gossip.seen("D") == {message.message_id}


FORGERIES: dict[str, Callable[[SignedMessage], list[bytes]]] = {
    "fragments with the genuine key and forged bytes": lambda m: [
        write[:HEADER_BYTES] + forged[HEADER_BYTES:]
        for write, forged in zip(fragment(frame(m), mtu=MIN_MTU), fragment(_relay_edit(m, nonce="x" + m.nonce[1:]), mtu=MIN_MTU))],
    **{f"sender swap: {case}": (lambda case: lambda m: fragment(_relay_edit(m, **SENDER_SWAPS[case]), mtu=MIN_MTU))(case)
       for case in SENDER_SWAPS},
    **{f"re-signing: {case}": (lambda case: lambda m: fragment(_relay_edit(m, **RE_SIGNINGS[case](m)), mtu=MIN_MTU))(case)
       for case in RE_SIGNINGS},
    **{f"header edit: {case}": (lambda case: lambda m: fragment(_relay_edit(m, **HEADER_EDITS[case](m)), mtu=MIN_MTU))(case)
       for case in HEADER_EDITS},
    **{f"injection: {case}": (lambda case: lambda m: fragment(INJECTIONS[case](m), mtu=MIN_MTU))(case) for case in INJECTIONS},
    "deeply nested JSON": lambda m: fragment(b"[" * 50_000 + b"]" * 50_000, mtu=DEFAULT_MTU),
}


@pytest.mark.parametrize("case", FORGERIES)
def test_a_forgery_over_ble_is_rejected_without_a_trace_or_an_acknowledgement(case):
    genuine = GENUINE[1]
    clock, air = [genuine.created_at + 1], SimulatedAir()
    relay = air.radio("relay")
    node = _node(air, "node", clock, store=MessageStore(clock=lambda: clock[0], rate_limit=1))
    air.link("relay", "node")

    async def deliver(writes: list[bytes]) -> Any:
        for write in writes:
            await relay.send("node", write)
        return await node.step()

    report = asyncio.run(deliver(FORGERIES[case](genuine)))
    assert report.received == () and report.rejected >= 1
    assert _frames(node) == {} and node.gossip._seen == {} and node.gossip._hops == {}
    assert node.reassembler.pending() == () and asyncio.run(relay.receive()) == []

    report = asyncio.run(deliver(fragment(frame(genuine), mtu=MIN_MTU)))
    assert report.received == (genuine,) and _frames(node) == {genuine.message_id: frame(genuine)}
    assert asyncio.run(relay.receive()) == [("node", bytes([ACK]) + frame_key(frame(genuine)))]


def test_an_offline_capture_hops_over_ble_survives_restarts_and_lands_byte_identical_at_the_base(tmp_path):
    """The #74 acceptance path: A captures with no internet, B carries it, C relays hours later, the base gets the same bytes.

    No step is a user action: the transports run on their own until the
    record has moved, and B and C restart from their logs on the way.
    """
    clock, air = [T0], SimulatedAir()

    def node(name: str) -> BleTransport:
        store = MessageStore(clock=lambda: clock[0], log_path=tmp_path / f"{name}.jsonl", fsync=False)
        return BleTransport(Gossip(store), air.radio(name), mtu=MIN_MTU)

    async def run_until(done: Callable[[], bool], *transports: BleTransport) -> None:
        stop = asyncio.Event()

        async def watch() -> None:
            while not done():
                await asyncio.sleep(0)
            stop.set()

        await asyncio.wait_for(asyncio.gather(watch(), *(t.run(interval=0, stop=stop) for t in transports)), 5)

    record = SignedMessage.sign("record", {"cid": "sha256:field-capture", "role": "vet", "priority": "critical"},
                                AUTHOR, created_at=T0, nonce="capture-1")
    captured = frame(record)
    device_a, device_b = node("A"), node("B")
    device_a.gossip.receive(record)
    air.link("A", "B")
    asyncio.run(run_until(lambda: record.message_id in device_b.gossip.store.inventory(), device_a, device_b))
    air.unlink("A", "B")

    clock[0] += 3 * 3_600  # B carries the record for hours: only relay_ttl bounds its age, never a freshness window
    device_b = node("B")  # restart from its log
    device_c = node("C")
    air.link("B", "C")
    asyncio.run(run_until(lambda: record.message_id in device_c.gossip.store.inventory(), device_b, device_c))
    air.unlink("B", "C")

    clock[0] += 3 * 3_600
    device_c = node("C")  # restart again, then C reaches signal
    base = Gossip(MessageStore(clock=lambda: clock[0], log_path=tmp_path / "base.jsonl", fsync=False))
    for message, hops in device_c.gossip.outbox("base"):
        base.receive(SignedMessage.from_dict(json.loads(frame(message))), peer="C", hops=hops)

    held = base.store.get(record.message_id)
    assert held is not None and held.verify() and frame(held) == captured
    assert held.signature == record.signature and held.payload == record.payload
    assert [frame(message) for message in read_log(tmp_path / "base.jsonl")] == [captured]


# The optional bleak central.

def test_the_bleak_bridge_needs_the_ble_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "bleak", None)
    with pytest.raises(RuntimeError, match=r"bt\[ble\]"):
        BleakLinuxBridge()


class _FakeBleakError(Exception):
    pass


class _FakeClient:
    def __init__(self, device: Any) -> None:
        self.device, self.is_connected, self.writes, self.notify = device, False, [], None

    async def connect(self) -> None:
        if self.device.address == "broken":
            raise _FakeBleakError("connect failed")
        self.is_connected = True

    async def start_notify(self, uuid: str, callback: Any) -> None:
        assert uuid == BLE_NOTIFY_UUID
        self.notify = callback

    async def write_gatt_char(self, uuid: str, data: bytes, response: bool) -> None:
        self.writes.append((uuid, bytes(data), response))

    async def disconnect(self) -> None:
        self.is_connected = False


def test_the_bleak_bridge_scans_for_the_bt_service_writes_fragments_and_takes_notifications(monkeypatch):
    scans: list[Any] = []
    clients: dict[str, _FakeClient] = {}

    class Scanner:
        @staticmethod
        async def discover(timeout: float, service_uuids: list[str] | None = None) -> list[Any]:
            scans.append(service_uuids)
            return [types.SimpleNamespace(address="broken"), types.SimpleNamespace(address="AA:BB")]

    def client(device: Any) -> _FakeClient:
        clients[device.address] = _FakeClient(device)
        return clients[device.address]

    fake = types.SimpleNamespace(BleakScanner=Scanner, BleakClient=client, exc=types.SimpleNamespace(BleakError=_FakeBleakError))
    monkeypatch.setitem(sys.modules, "bleak", fake)
    bridge = BleakLinuxBridge(scan_timeout=0.1)
    with pytest.raises(NotImplementedError):
        asyncio.run(bridge.advertise(b"bt"))
    with pytest.raises(ConnectionError):
        asyncio.run(bridge.send("AA:BB", b"x"))

    clock = [T0 + 1]
    transport = BleTransport(Gossip(MessageStore(clock=lambda: clock[0])), bridge)
    message = _message(1, note="x" * 400)
    transport.gossip.receive(message)
    report = asyncio.run(transport.step())
    assert scans == [[BLE_SERVICE_UUID]] and transport.links == ("AA:BB",) and report.sent == (message.message_id,)
    writes = clients["AA:BB"].writes
    assert {(uuid, response) for uuid, _, response in writes} == {(BLE_WRITE_UUID, False)}
    assert b"".join(data[HEADER_BYTES:] for _, data, _ in writes) == frame(message)

    clients["AA:BB"].notify(None, bytearray([ACK]) + frame_key(frame(message)))
    asyncio.run(transport.step())
    assert transport.unacknowledged("AA:BB") == ()
    asyncio.run(bridge.close())
    assert not clients["AA:BB"].is_connected


# Identity binding: ``own_sender`` ties a BLE address to the peer's bt: sender ID (#74 follow-up).

AUTHOR_ID, OTHER_ID = bluetooth_peer_id(AUTHOR.public_hex), bluetooth_peer_id(OTHER.public_hex)


def test_advertised_identity_round_trips_and_rejects_other_payloads():
    assert identity_from_advertisement(advertised_identity(AUTHOR_ID)) == AUTHOR_ID
    assert len(advertised_identity(AUTHOR_ID)) == IDENTITY_BYTES
    assert identity_from_advertisement(b"") is None
    assert identity_from_advertisement(b"x" * (IDENTITY_BYTES - 1)) is None
    assert identity_from_advertisement(b"x" * (IDENTITY_BYTES + 1)) is None
    for bad in ("not-a-sender-id", "bt:" + "g" * 32, "bt:" + "a" * 31):
        with pytest.raises(ValueError):
            advertised_identity(bad)
    with pytest.raises(ValueError):
        BleTransport(Gossip(MessageStore()), SimulatedAir().radio("A"), own_sender="not-a-sender-id")


def test_two_peers_that_advertise_learn_each_others_bt_id_and_gossip_by_it():
    clock, air = [T0 + 1], SimulatedAir()
    sender = _node(air, "A", clock, own_sender=AUTHOR_ID)
    receiver = _node(air, "B", clock, own_sender=OTHER_ID)
    air.link("A", "B")
    _steps(sender, receiver, rounds=2)  # one round each way for the beacon to be seen
    assert sender.links == (OTHER_ID,) and receiver.links == (AUTHOR_ID,)

    message = _message(1)
    sender.gossip.receive(message)
    sent = _steps(sender)[0]
    assert sent.sent == (message.message_id,) and sender.unacknowledged("B") == (message.message_id,)
    got, acked = _steps(receiver, sender)
    assert got.received == (message,) and acked.sent == () and sender.unacknowledged("B") == ()
    assert message.message_id in receiver.gossip.seen(AUTHOR_ID)
    assert receiver.gossip.seen("A") == frozenset()  # kept by bt: ID, not the raw address


def test_a_profileless_peer_with_no_advertisement_stays_keyed_by_its_address():
    clock, air = [T0 + 1], SimulatedAir()
    sender, receiver = _node(air, "A", clock, own_sender=AUTHOR_ID), _node(air, "B", clock)
    air.link("A", "B")
    message = _message(1)
    sender.gossip.receive(message)
    _steps(sender, receiver, rounds=2)
    assert sender.links == ("B",)
    assert _frames(receiver) == {message.message_id: frame(message)}


def test_two_addresses_claiming_the_same_bt_id_in_one_round_bind_neither():
    clock, air = [T0 + 1], SimulatedAir()
    sender = _node(air, "A", clock)
    impostor_a, impostor_b = air.radio("B1"), air.radio("B2")
    air.link("A", "B1")
    air.link("A", "B2")

    async def advertise_both() -> None:
        await impostor_a.advertise(advertised_identity(OTHER_ID))
        await impostor_b.advertise(advertised_identity(OTHER_ID))

    asyncio.run(advertise_both())
    asyncio.run(sender.step())
    assert sender.links == ("B1", "B2") and OTHER_ID not in sender.links
    assert sender._identities == {}


def test_a_bound_identity_follows_its_peer_across_a_rotated_ble_address():
    clock, air = [T0 + 1], SimulatedAir()
    sender = _node(air, "A", clock)
    gossip = Gossip(MessageStore(clock=lambda: clock[0]))
    receiver = BleTransport(gossip, air.radio("B"), own_sender=OTHER_ID)
    air.link("A", "B")
    _steps(sender, receiver, rounds=2)
    assert sender.links == (OTHER_ID,)

    message = _message(1)
    sender.gossip.receive(message)
    first = _steps(sender, receiver, sender)
    assert first[0].sent == (message.message_id,) and first[2].sent == ()
    assert message.message_id in sender.gossip.seen(OTHER_ID)

    # B's radio address rotates to "B2"; the same node, the same Gossip, keeps its history.
    air.unlink("A", "B")
    rotated = BleTransport(gossip, air.radio("B2"), own_sender=OTHER_ID)
    air.link("A", "B2")
    _steps(sender, rotated, rounds=2)
    assert sender.links == (OTHER_ID,) and "B" not in sender._identities and sender._identities["B2"] == OTHER_ID
    assert all(report.sent == () for report in _steps(sender, rotated, rounds=2))  # no resend after rotation


def test_mesh_status_counts_a_ble_peer_found_only_by_its_advertised_identity_as_a_relay():
    clock, air = [T0 + 1], SimulatedAir()
    sender, relay = _node(air, "A", clock, own_sender=AUTHOR_ID), _node(air, "RELAY", clock, own_sender=OTHER_ID)
    air.link("A", "RELAY")
    _steps(sender, relay, rounds=2)
    assert sender.links == (OTHER_ID,)

    book = PeerBook(clock=lambda: clock[0])
    descriptor = PeerDescriptor.for_key(
        OTHER, kind="bt-node", platform={}, jobs=("relay",), budget={}, software="bt/0.1.0",
        created_at=clock[0], transports=("relay:https://relay.example/",),
    )
    assert book.learn(descriptor.sign(OTHER)) is not None

    status = mesh_status(sender.gossip, own_sender=AUTHOR_ID, now=clock[0], linked=sender.links, peer_book=book)
    assert (status.nearby, status.relays) == (1, 1)


def test_mailbox_replay_and_a_later_ble_step_do_not_both_send_the_same_mail():
    clock, air = [T0 + 1], SimulatedAir()
    sender, receiver = _node(air, "A", clock, own_sender=AUTHOR_ID), _node(air, "B", clock, own_sender=OTHER_ID)
    mailbox = Mailbox(sender.gossip)
    message = _message(1, recipient=OTHER_ID)
    sender.gossip.receive(message)  # held for ordinary gossip relay too
    mailbox.deposit(message)

    delivered = mailbox.replay(OTHER_ID)  # B is reached by some other channel first, while out of BLE range
    assert delivered == (message,) and message.message_id in sender.gossip.seen(OTHER_ID)

    air.link("A", "B")  # B now also comes into BLE range and is identified by its advertised bt: ID
    _steps(sender, receiver, rounds=2)
    assert sender.links == (OTHER_ID,)
    report = _steps(sender)[0]
    assert report.sent == ()  # BLE reads the same bt:-id-keyed seen-set the mailbox already marked
