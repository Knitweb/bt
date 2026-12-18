"""Transport conformance for ``bt.bluetooth.v1``: a relay cannot forge or alter a message (#85).

A relay only ever handles frame bytes. Each test plays a hostile relay against a
conforming node: whatever the relay does to a genuine frame, the node either
rejects the result without a trace or holds the genuine signed message, byte for
byte, under its genuine sender and message ID.

"Without a trace" is checked on a store with ``rate_limit=1``: after the forgery
is rejected the genuine message is still accepted, so the forgery spent none of
the author's quota and recorded none of the author's nonces.

The same attacks also run through a mailbox relay's deposit and replay (#73),
and the logs of nodes behind different relays merge to the same log (#17, #18).

No case depends on the clock-skew bound (#79) or on ``max_age``: every store uses an
injected clock, and every message is dated at or just before it. The same attacks run
against every transport adapter in ``test_transport_adapters.py`` (#85).
"""

from __future__ import annotations

import json
from typing import Any, Callable

import pytest

from bt.bluetooth import MessageStore, SignedMessage, bluetooth_peer_id, frame, read_log
from bt.canonical import canonical_bytes, record_id
from bt.gossip import Gossip
from bt.keys import Keypair
from bt.mailbox import Mailbox
from bt.merge import merged_log

AUTHOR = Keypair.from_private_hex("00" * 31 + "01")
RELAY = Keypair.from_private_hex("00" * 31 + "02")
OTHER = Keypair.from_private_hex("00" * 31 + "03")
RELAY_ID = bluetooth_peer_id(RELAY.public_hex)
CREATED_AT = 1_750_000_000
NOW = CREATED_AT + 1
ED25519_ORDER = 2**252 + 27742317777372353535851937790883648493
SIGNED_KEYS = ("created_at", "message_type", "nonce", "payload", "protocol", "sender")


def _signed(key: Keypair = AUTHOR, *, version: int = 1, nonce: str = "conformance-1", payload: dict | None = None) -> SignedMessage:
    """A genuine message. Version 2 is what a newer node signs; this node only relays it."""
    unsigned = {
        "created_at": CREATED_AT, "message_type": "inventory", "nonce": nonce,
        "payload": {"ids": ["sha256:abc", "sha256:def"]} if payload is None else payload,
        "protocol": f"bt.bluetooth.v{version}", "sender": bluetooth_peer_id(key.public_hex),
    }
    return SignedMessage.from_dict({**unsigned, "public_key": key.public_hex, "signature": key.sign(canonical_bytes(unsigned))})


GENUINE = {1: _signed(), 2: _signed(version=2, nonce="conformance-v2")}
VERSIONS = pytest.mark.parametrize("version", sorted(GENUINE), ids=lambda version: f"v{version}")


def _store(**options: Any) -> MessageStore:
    return MessageStore(clock=lambda: NOW, **options)


def _receive(store: MessageStore, raw: bytes) -> SignedMessage | None:
    """What a node does with bytes from a relay: parse strictly, then ingest. None if rejected."""
    try:
        message = SignedMessage.from_dict(json.loads(raw))
        store.ingest(message)
    except ValueError:
        return None
    return message


def _held(store: MessageStore) -> dict[str, bytes]:
    """Every message the store holds, interpretable or relay-only, as its exact frame."""
    return {key: frame(store.get(key)) for key in store.inventory() + store.relay_inventory()}


def _assert_rejected_without_trace(raw: bytes, genuine: SignedMessage) -> None:
    store = _store(rate_limit=1)
    assert _receive(store, raw) is None, raw
    assert _held(store) == {}
    assert store.ingest(genuine) is genuine.supported
    assert _held(store) == {genuine.message_id: frame(genuine)}


def _relay_edit(message: SignedMessage, *, sign_with: Keypair | None = None, **changes: Any) -> bytes:
    """The frame a careful forger builds from a genuine message.

    Fields in ``changes`` are replaced. The forger re-signs with ``sign_with`` if
    given and recomputes ``message_id``, so the derived-ID check is never what
    catches the edit.
    """
    wire = {**message.to_dict(), **changes}
    unsigned = {key: wire[key] for key in SIGNED_KEYS}
    if sign_with is not None:
        wire["signature"] = sign_with.sign(canonical_bytes(unsigned))
    wire["message_id"] = record_id("btmsg", unsigned)
    return canonical_bytes(wire)


def _segments(message: SignedMessage) -> dict[str, list[int]]:
    """Byte offsets of each ``"key":value`` pair in the frame; the rest is punctuation."""
    wire, raw = message.to_dict(), frame(message)
    segments: dict[str, list[int]] = {}
    start = 1
    for key in sorted(wire):
        piece = canonical_bytes(key) + b":" + canonical_bytes(wire[key])
        assert raw[start:start + len(piece)] == piece
        segments[key] = list(range(start, start + len(piece)))
        start += len(piece) + 1
    covered = {index for span in segments.values() for index in span}
    segments["punctuation"] = [index for index in range(len(raw)) if index not in covered]
    return segments


@VERSIONS
@pytest.mark.parametrize("segment", [*sorted(GENUINE[1].to_dict()), "punctuation"])
def test_flipping_any_byte_of_a_frame_is_rejected(segment, version):
    genuine = GENUINE[version]
    raw = frame(genuine)
    for index in _segments(genuine)[segment]:
        for mask in (0x01, 0x20, 0x80):
            flipped = bytearray(raw)
            flipped[index] ^= mask
            _assert_rejected_without_trace(bytes(flipped), genuine)


SENDER_SWAPS: dict[str, dict[str, Any]] = {
    "relay's sender on the author's key and signature": {"sender": RELAY_ID},
    "relay's sender and key on the author's signature": {"sender": RELAY_ID, "public_key": RELAY.public_hex},
    "third party's sender and key": {"sender": bluetooth_peer_id(OTHER.public_hex), "public_key": OTHER.public_hex},
    "relay's sender, signed by the relay, author's key": {"sender": RELAY_ID, "sign_with": RELAY},
    "author's sender on the relay's key and signature": {"public_key": RELAY.public_hex, "sign_with": RELAY},
}


@VERSIONS
@pytest.mark.parametrize("case", SENDER_SWAPS)
def test_swapping_the_sender_is_rejected(case, version):
    genuine = GENUINE[version]
    _assert_rejected_without_trace(_relay_edit(genuine, **SENDER_SWAPS[case]), genuine)


def _malleated(signature: str) -> str:
    """The same Ed25519 signature with S + L, which a non-strict verifier accepts."""
    raw = bytes.fromhex(signature)
    s = int.from_bytes(raw[32:], "little") + ED25519_ORDER
    return (raw[:32] + s.to_bytes(32, "little")).hex()


RE_SIGNINGS: dict[str, Callable[[SignedMessage], dict[str, Any]]] = {
    "relay's signature over the genuine content": lambda m: {"sign_with": RELAY},
    "third party's key and signature, author's sender": lambda m: {"public_key": OTHER.public_hex, "sign_with": OTHER},
    "author's signature malleated to S + L": lambda m: {"signature": _malleated(m.signature)},
    "author's signature in uppercase hex": lambda m: {"signature": m.signature.upper()},
    "author's key in uppercase hex": lambda m: {"public_key": m.public_key.upper()},
}


@VERSIONS
@pytest.mark.parametrize("case", RE_SIGNINGS)
def test_re_signing_or_re_encoding_the_signature_is_rejected(case, version):
    genuine = GENUINE[version]
    _assert_rejected_without_trace(_relay_edit(genuine, **RE_SIGNINGS[case](genuine)), genuine)


@VERSIONS
def test_a_fully_re_signed_message_belongs_to_the_relay_not_the_author(version):
    genuine = GENUINE[version]
    store = _store(rate_limit=1)
    forged = _receive(store, _relay_edit(genuine, sender=RELAY_ID, public_key=RELAY.public_hex, sign_with=RELAY))
    assert forged is not None and forged.sender == RELAY_ID != genuine.sender
    assert forged.message_id != genuine.message_id and set(_held(store)) == {forged.message_id}
    assert store.ingest(genuine) is genuine.supported
    assert _held(store)[genuine.message_id] == frame(genuine)


HEADER_EDITS: dict[str, Callable[[SignedMessage], dict[str, Any]]] = {
    "protocol swapped between v1 and v2": lambda m: {"protocol": f"bt.bluetooth.v{3 - m.schema_version}"},
    "protocol raised to v9": lambda m: {"protocol": "bt.bluetooth.v9"},
    "nonce changed": lambda m: {"nonce": m.nonce + "-fresh"},
    "nonce emptied": lambda m: {"nonce": ""},
    "created_at changed": lambda m: {"created_at": m.created_at - 1},
    "message_type changed": lambda m: {"message_type": "want"},
}


@VERSIONS
@pytest.mark.parametrize("case", HEADER_EDITS)
def test_changing_the_version_nonce_or_another_signed_header_is_rejected(case, version):
    genuine = GENUINE[version]
    _assert_rejected_without_trace(_relay_edit(genuine, **HEADER_EDITS[case](genuine)), genuine)


@VERSIONS
def test_a_message_id_that_does_not_match_the_content_is_rejected(version):
    genuine = GENUINE[version]
    other = _signed(version=version, nonce="other")
    _assert_rejected_without_trace(canonical_bytes({**genuine.to_dict(), "message_id": other.message_id}), genuine)


def _without(message: SignedMessage, *keys: str) -> bytes:
    return canonical_bytes({name: value for name, value in message.to_dict().items() if name not in keys})


def _removed(key: str) -> Callable[[SignedMessage], list[bytes]]:
    return lambda message: [_without(message, key)]


TRUNCATIONS: dict[str, Callable[[SignedMessage], list[bytes]]] = {
    "every proper prefix of the frame": lambda m: [frame(m)[:end] for end in range(len(frame(m)))],
    **{f"{key} removed": _removed(key) for key in ("created_at", "message_type", "nonce", "payload", "protocol", "public_key", "sender", "signature")},
    "protocol and message_id removed": lambda m: [_without(m, "protocol", "message_id")],
    "signature shortened by one byte": lambda m: [_relay_edit(m, signature=m.signature[:-2])],
    "signature emptied": lambda m: [_relay_edit(m, signature="")],
    "public key shortened by one byte": lambda m: [_relay_edit(m, public_key=m.public_key[:-2])],
    "sender shortened": lambda m: [_relay_edit(m, sender=m.sender[:-1])],
    "nonce cut short": lambda m: [_relay_edit(m, nonce=m.nonce[:-1])],
    "payload item dropped": lambda m: [_relay_edit(m, payload={"ids": m.payload["ids"][:1]})],
    "payload string cut": lambda m: [_relay_edit(m, payload={"ids": [m.payload["ids"][0], m.payload["ids"][1][:-1]]})],
    "payload emptied": lambda m: [_relay_edit(m, payload={})],
}


@VERSIONS
@pytest.mark.parametrize("case", TRUNCATIONS)
def test_truncating_a_frame_or_a_field_is_rejected(case, version):
    genuine = GENUINE[version]
    for raw in TRUNCATIONS[case](genuine):
        _assert_rejected_without_trace(raw, genuine)


INJECTIONS: dict[str, Callable[[SignedMessage], bytes]] = {
    "unsigned record": lambda m: _without(m, "signature"),
    "all-zero signature": lambda m: _relay_edit(m, signature="00" * 64),
    "extra unsigned key": lambda m: canonical_bytes({**m.to_dict(), "priority": "critical"}),
    "duplicate payload key, forged value last": lambda m: frame(m).replace(
        b'"payload":' + canonical_bytes(m.payload), b'"payload":' + canonical_bytes(m.payload) + b',"payload":{"ids":["sha256:evil"]}', 1),
    "new message in the author's name, signed by the relay": lambda m: _relay_edit(
        m, nonce="injected", payload={"ids": ["sha256:evil"]}, public_key=RELAY.public_hex, sign_with=RELAY),
}


@pytest.mark.parametrize("case", INJECTIONS)
def test_injected_unsigned_or_unauthorised_records_are_rejected(case):
    _assert_rejected_without_trace(INJECTIONS[case](GENUINE[1]), GENUINE[1])


REPLAYS = ("same node", "after a restart from the log", "after the author's nonce was evicted",
           "after the author was evicted from the peer table", "relay-only version")


@pytest.mark.parametrize("case", REPLAYS)
def test_a_replay_is_a_no_op_and_spends_no_quota(case, tmp_path):
    genuine = GENUINE[2] if case == "relay-only version" else GENUINE[1]
    options: dict[str, Any] = {"log_path": tmp_path / "bt.jsonl", "rate_limit": 2}
    if case == "after the author's nonce was evicted":
        options.update(nonce_capacity=1, rate_limit=3)
    if case == "after the author was evicted from the peer table":
        options["max_peers"] = 1
    store = _store(**options)
    assert store.ingest(genuine) is genuine.supported
    if case == "after the author's nonce was evicted":
        assert store.ingest(_signed(nonce="conformance-2")) is True
    if case == "after the author was evicted from the peer table":
        assert store.ingest(_signed(OTHER, nonce="other-1")) is True
    if case == "after a restart from the log":
        store = _store(**options)
    before = (_held(store), options["log_path"].read_bytes())
    assert before[0][genuine.message_id] == frame(genuine)
    replays = [frame(genuine), _without(genuine, "message_id"), json.dumps(genuine.to_dict(), indent=1).encode()]
    for raw in replays * 3:
        assert store.ingest(SignedMessage.from_dict(json.loads(raw))) is False
    assert (_held(store), options["log_path"].read_bytes()) == before
    assert store.ingest(_signed(nonce="fresh")) is True


REENCODINGS: dict[str, Callable[[SignedMessage], bytes]] = {
    "indented JSON": lambda m: json.dumps(m.to_dict(), indent=2).encode(),
    "trailing whitespace": lambda m: frame(m) + b" \n",
    "unicode escapes": lambda m: frame(m).replace(b'"sha256:abc"', b'"\\u0073ha256:abc"'),
    "message_id omitted": lambda m: _without(m, "message_id"),
    "duplicate payload key, genuine value last": lambda m: frame(m).replace(b'"payload":', b'"payload":{"ids":["sha256:evil"]},"payload":', 1),
}


@VERSIONS
@pytest.mark.parametrize("case", REENCODINGS)
def test_a_re_encoded_frame_is_held_only_as_the_genuine_frame(case, version):
    """Re-encodings carry the same signed content; the node stores and forwards canonical bytes.

    A parser that keeps the first of two duplicate keys would read the forged value
    and reject the signature, so no parser accepts forged content.
    """
    genuine = GENUINE[version]
    raw = REENCODINGS[case](genuine)
    assert raw != frame(genuine)
    store = _store()
    assert _receive(store, raw) == genuine
    assert _held(store) == {genuine.message_id: frame(genuine)}


TRAFFIC = (GENUINE[1], _signed(nonce="conformance-2"), _signed(OTHER, nonce="other-1"), GENUINE[2])
RELAY_SCHEDULES: dict[str, Callable[[tuple[SignedMessage, ...]], list[bytes]]] = {
    "in order": lambda ms: [frame(m) for m in ms],
    "reversed": lambda ms: [frame(m) for m in ms[::-1]],
    "duplicated": lambda ms: [frame(m) for m in ms + ms[::-1] + ms],
    "forged copy before each genuine frame": lambda ms: [
        raw for m in ms for raw in (_relay_edit(m, payload={"ids": ["sha256:evil"]}), frame(m))],
    "half dropped, then delivered by a second relay": lambda ms: [frame(m) for m in ms[1::2] + ms[0::2]],
}


@pytest.mark.parametrize("schedule", RELAY_SCHEDULES)
def test_relay_order_duplicates_drops_and_forgeries_never_change_what_a_node_holds(schedule, tmp_path):
    """Swapping one relay for another yields the same held frames and, after restart, the same state."""
    expected = {message.message_id: frame(message) for message in TRAFFIC}
    log = tmp_path / "bt.jsonl"
    node = _store(log_path=log)
    for raw in RELAY_SCHEDULES[schedule](TRAFFIC):
        _receive(node, raw)
        assert _held(node).items() <= expected.items()
    assert _held(node) == expected
    assert _held(_store(log_path=log)) == expected
    assert sorted(log.read_bytes().splitlines()) == sorted(expected.values())


@pytest.mark.parametrize("schedule", RELAY_SCHEDULES)
def test_merging_the_logs_of_nodes_behind_different_relays_gives_the_genuine_log(schedule, tmp_path):
    """One node heard a hostile relay, the other the plain traffic; their merged logs (#17, #18) are identical."""
    hostile, plain = tmp_path / "hostile.jsonl", tmp_path / "plain.jsonl"
    node = _store(log_path=hostile)
    for raw in RELAY_SCHEDULES[schedule](TRAFFIC):
        _receive(node, raw)
    node = _store(log_path=plain)
    for message in TRAFFIC[::-1]:
        node.ingest(message)
    genuine = merged_log(TRAFFIC)
    assert merged_log(read_log(hostile)) == merged_log(read_log(plain)) == genuine
    assert merged_log(read_log(hostile), read_log(plain)) == merged_log(read_log(plain), read_log(hostile)) == genuine


# Mailbox replay (#73). A mailbox is a relay that holds mail for an offline
# recipient, so the same attacks run through deposit and replay: a forgery is
# held nowhere and uses none of the author's mailbox quota, and the recipient
# gets only the genuine frame, byte for byte.

RECIPIENT = Keypair.from_private_hex("00" * 31 + "04")
RECIPIENT_ID = bluetooth_peer_id(RECIPIENT.public_hex)
ADDRESSED = _signed(nonce="mailbox-1", payload={"ids": ["sha256:abc", "sha256:def"], "recipient": RECIPIENT_ID})


def _redirected(message: SignedMessage, **options: Any) -> list[bytes]:
    return [_relay_edit(message, payload={**message.payload, "recipient": RELAY_ID}, **options)]


MAILBOX_FORGERIES: dict[str, Callable[[SignedMessage], list[bytes]]] = {
    "any byte flipped": lambda m: [
        bytes(raw[:index]) + bytes([raw[index] ^ mask]) + bytes(raw[index + 1:])
        for raw in [frame(m)] for index in range(len(raw)) for mask in (0x01, 0x20, 0x80)],
    **{f"sender swap: {case}": (lambda case: lambda m: [_relay_edit(m, **SENDER_SWAPS[case])])(case) for case in SENDER_SWAPS},
    **{f"re-signing: {case}": (lambda case: lambda m: [_relay_edit(m, **RE_SIGNINGS[case](m))])(case) for case in RE_SIGNINGS},
    **{f"header edit: {case}": (lambda case: lambda m: [_relay_edit(m, **HEADER_EDITS[case](m))])(case) for case in HEADER_EDITS},
    **{f"truncation: {case}": TRUNCATIONS[case] for case in TRUNCATIONS},
    **{f"injection: {case}": (lambda case: lambda m: [INJECTIONS[case](m)])(case) for case in INJECTIONS},
    "message_id of other content": lambda m: [canonical_bytes({**m.to_dict(), "message_id": _signed(nonce="other").message_id})],
    "recipient rewritten": _redirected,
    "recipient rewritten, signed by the relay": lambda m: _redirected(m, sign_with=RELAY),
    "recipient removed": lambda m: [_relay_edit(m, payload={"ids": m.payload["ids"]})],
}


def _mailbox(**options: Any) -> Mailbox:
    return Mailbox(Gossip(_store(rate_limit=1)), **options)


def _deposit(mailbox: Mailbox, raw: bytes) -> SignedMessage | None:
    """What a mailbox does with bytes from a relay: parse strictly, then deposit. None if rejected."""
    try:
        message = SignedMessage.from_dict(json.loads(raw))
        mailbox.deposit(message)
    except ValueError:
        return None
    return message


def _delivered(mailbox: Mailbox) -> list[bytes]:
    return [frame(message) for message in mailbox.replay(RECIPIENT_ID)]


@pytest.mark.parametrize("case", MAILBOX_FORGERIES)
def test_a_mailbox_holds_no_forgery_and_replays_only_the_genuine_frame(case):
    for raw in MAILBOX_FORGERIES[case](ADDRESSED):
        mailbox = _mailbox(quota=1)
        assert _deposit(mailbox, raw) is None, raw
        assert mailbox.inventory() == () and _held(mailbox.gossip.store) == {}
        assert mailbox.deposit(ADDRESSED) is True
        delivered = _delivered(mailbox)
        assert delivered == [frame(ADDRESSED)]
        recipient = _store(rate_limit=1)
        assert _receive(recipient, delivered[0]) == ADDRESSED and _held(recipient) == {ADDRESSED.message_id: frame(ADDRESSED)}


@pytest.mark.parametrize("case", REENCODINGS)
def test_a_mailbox_replays_a_re_encoded_deposit_as_the_genuine_frame(case):
    mailbox = _mailbox()
    assert _deposit(mailbox, REENCODINGS[case](ADDRESSED)) == ADDRESSED
    assert _delivered(mailbox) == [frame(ADDRESSED)]


MAIL = (ADDRESSED, _signed(nonce="mailbox-2", payload={"ids": ["sha256:abc"], "recipient": RECIPIENT_ID}),
        _signed(OTHER, nonce="mailbox-3", payload={"ids": ["sha256:def"], "recipient": RECIPIENT_ID}),
        _signed(OTHER, nonce="mailbox-4", payload={"ids": ["sha256:abc"], "recipient": RELAY_ID}))


@pytest.mark.parametrize("schedule", RELAY_SCHEDULES)
def test_swapping_one_mailbox_for_another_delivers_the_same_frames(schedule):
    """Mailbox A gets a hostile relay's schedule, mailbox B the plain one; the recipient ends up the same."""
    first, second = _mailbox(), _mailbox()
    for raw in RELAY_SCHEDULES[schedule](MAIL):
        _deposit(first, raw)
    for message in MAIL[::-1]:
        second.deposit(message)
    assert first.inventory() == second.inventory() == tuple(sorted(message.message_id for message in MAIL))
    from_first, from_second = _delivered(first), _delivered(second)
    assert from_first == from_second and sorted(from_first) == sorted(frame(message) for message in MAIL[:3])
    recipient = _store()
    for raw in from_first + from_second:
        _receive(recipient, raw)
    assert _held(recipient) == {message.message_id: frame(message) for message in MAIL[:3]}
