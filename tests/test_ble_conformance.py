"""The #127 transport-conformance suite, run again over the simulated BLE backend (#74).

Every test imported below is collected here a second time, unchanged. The one
difference is how a node gets bytes from a hostile relay: here they cross a
``SimulatedAir`` link as BLE fragments of ``MTU`` bytes, the first write is
lost, and then the relay sends every fragment again, in reverse order and
twice. The node's ``BleTransport`` reassembles them, checks their SHA-256 and
hands the result to gossip, so each conformance attack meets lost, reordered
and duplicated fragments on the way. The suite's own assertions then hold as
they do for a direct hand-over: a forgery is rejected without a trace, and a
genuine or re-encoded frame is held only as the genuine frame.
"""

from __future__ import annotations

import asyncio

import pytest

from bt.ble import BleTransport, SimulatedAir, fragment
from bt.bluetooth import MessageStore, SignedMessage
from bt.gossip import Gossip

from . import test_transport_conformance as suite
from .test_transport_conformance import (  # noqa: F401  (collected again here, over BLE)
    test_a_fully_re_signed_message_belongs_to_the_relay_not_the_author,
    test_a_mailbox_holds_no_forgery_and_replays_only_the_genuine_frame,
    test_a_message_id_that_does_not_match_the_content_is_rejected,
    test_a_re_encoded_frame_is_held_only_as_the_genuine_frame,
    test_changing_the_version_nonce_or_another_signed_header_is_rejected,
    test_flipping_any_byte_of_a_frame_is_rejected,
    test_injected_unsigned_or_unauthorised_records_are_rejected,
    test_merging_the_logs_of_nodes_behind_different_relays_gives_the_genuine_log,
    test_re_signing_or_re_encoding_the_signature_is_rejected,
    test_relay_order_duplicates_drops_and_forgeries_never_change_what_a_node_holds,
    test_swapping_one_mailbox_for_another_delivers_the_same_frames,
    test_swapping_the_sender_is_rejected,
    test_truncating_a_frame_or_a_field_is_rejected,
)

MTU = 64
"""The smallest write size, so even a short frame crosses as many fragments."""


async def _relay_over_ble(store: MessageStore, raw: bytes) -> SignedMessage | None:
    air = SimulatedAir()
    relay, node = air.radio("relay"), air.radio("node")
    air.link("relay", "node")
    transport = BleTransport(Gossip(store), node, mtu=MTU)
    writes = fragment(raw, mtu=MTU) if raw else [b""]
    received = []
    for batch in (writes[1:], [write for write in writes[::-1] for _ in range(2)]):
        for write in batch:
            await relay.send("node", write)
        received += (await transport.step()).received
    assert len(received) <= 1
    return received[0] if received else None


def receive_over_ble(store: MessageStore, raw: bytes) -> SignedMessage | None:
    """What a node does with bytes a relay sends over BLE. None if rejected."""
    return asyncio.run(_relay_over_ble(store, raw))


@pytest.fixture(autouse=True)
def _over_ble(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(suite, "_receive", receive_over_ble)
