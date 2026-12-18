"""Plain-language mesh and relay status for the trade UI (#84)."""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from bt.bluetooth import MessageStore, SignedMessage, bluetooth_peer_id
from bt.descriptor import PeerBook, PeerDescriptor
from bt.gossip import Gossip
from bt.keys import Keypair
from bt.mailbox import Mailbox
from bt.market import BtMarket
from bt.merge import reconcile
from bt.models import Pair
from bt.chains import BT_ON_KNITWEB, PULSE
from bt.readiness import REAL_FUNDS, SIGNED_DRY_RUN
from bt.status import ICONS, NOUNS, STRINGS, TONES, MeshStatus, mesh_status

ROOT = Path(__file__).resolve().parents[1]
T0 = 1_750_000_000
NOW = T0 + 100
ME, NGO, RELAY, FORESTER, VET = (Keypair.from_private_hex("00" * 31 + f"{index:02x}") for index in range(0x21, 0x26))
ME_ID, NGO_ID, RELAY_ID, FORESTER_ID, VET_ID = (bluetooth_peer_id(key.public_hex) for key in (ME, NGO, RELAY, FORESTER, VET))
JARGON = ("envelope", "nonce", "dht", "signature", "signed", "handtekening", "hash", "gossip", "ttl", "crdt", "message id", "bt:")


def _record(key: Keypair, index: int, *, critical: bool = False, created_at: int = T0) -> SignedMessage:
    payload: dict[str, object] = {"cid": f"sha256:{index}"}
    if critical:
        payload["priority"] = "critical"
    return SignedMessage.sign("record", payload, key, created_at=created_at, nonce=f"r{index}")


def _profile(key: Keypair, *, transports: tuple[str, ...] = (), status: str = "active", created_at: int = T0) -> SignedMessage:
    return PeerDescriptor.for_key(
        key, kind="bt-node", platform={}, jobs=("relay",), budget={}, software="bt/0.1.0",
        created_at=created_at, transports=transports, status=status,
    ).sign(key)


def _node() -> tuple[Gossip, PeerBook]:
    store = MessageStore(clock=lambda: NOW, rate_limit=10_000)
    return Gossip(store), PeerBook(clock=lambda: NOW)


def _texts(status: MeshStatus, lang: str = "en") -> list[str]:
    return [line["text"] for line in status.describe(lang)]


# State derivation ----------------------------------------------------------


def test_a_device_with_no_link_and_nothing_to_send_is_plainly_offline():
    assert MeshStatus().states() == ("offline_idle", "no_profile")
    assert _texts(MeshStatus()) == ["Offline — nothing waiting to be sent", "No profile shared — this device still passes messages on"]
    assert _texts(MeshStatus(), "nl") == ["Offline — er wacht niets op verzending", "Geen profiel gedeeld — dit apparaat geeft wel berichten door"]


def test_offline_messages_wait_in_the_mailbox_with_a_count():
    status = MeshStatus(pending=2)
    assert status.states()[0] == "offline"
    assert _texts(status)[0] == "Offline — messages wait in the mailbox (2)"
    assert _texts(status, "nl")[0] == "Offline — berichten wachten in de postbus (2)"


def test_connected_line_names_peers_and_relays_with_correct_plurals():
    assert _texts(MeshStatus(nearby=3, relays=2))[:2] == ["Connected to 3 peers via 2 relays", "Everything is sent"]
    assert _texts(MeshStatus(nearby=3, relays=2), "nl")[:2] == ["Verbonden met 3 peers via 2 relays", "Alles is verstuurd"]
    assert _texts(MeshStatus(nearby=1, relays=1))[0] == "Connected to 1 peer via 1 relay"
    assert _texts(MeshStatus(nearby=2))[0] == "Connected to 2 peers nearby, no relay"
    assert _texts(MeshStatus(nearby=1), "nl")[0] == "Verbonden met 1 peer in de buurt, zonder relay"


def test_waiting_urgent_mailbox_and_late_lines_appear_only_when_counted():
    status = MeshStatus(nearby=1, pending=4, urgent=1, mailbox=3, late=2, profile=True)
    assert status.states() == ("nearby", "sending", "urgent", "mailbox", "late", "profile")
    assert _texts(status)[1:] == [
        "Waiting to be sent (4)", "Urgent messages go first (1)", "Keeping mail for devices that are offline (3)",
        "Arrived too late and left out (2)", "Profile shared with the network",
    ]
    assert MeshStatus(nearby=1).states() == ("nearby", "sent", "no_profile")


def test_order_lines_say_sealed_or_passed_on_and_whether_money_moves():
    status = MeshStatus(pending=1, sealed_orders=1, sent_orders=2, trial_orders=2, real_orders=1)
    assert status.states()[-4:] == ("sealed", "passed_on", "trial", "real_funds")
    assert _texts(status)[-4:] == [
        "Order sealed, will be sent when a device is in reach (1)", "Order passed on to the network (2)",
        "Order is a trial (dry-run), no money moves (2)", "Order uses real money (1)",
    ]
    assert _texts(MeshStatus(trial_orders=1), "nl")[-1] == "Order is proefversie (dry-run), er gaat geen geld om (1)"


def test_unknown_language_falls_back_to_english():
    assert MeshStatus(pending=1).describe("fr") == MeshStatus(pending=1).describe("en")


def test_every_state_has_an_icon_a_tone_and_text_in_both_languages():
    assert set(ICONS) == set(TONES) == set(STRINGS["en"]) == set(STRINGS["nl"])
    assert set(TONES.values()) <= {"ok", "wait", "info", "warn"}
    assert all(icon.strip() for icon in ICONS.values())
    everything = MeshStatus(nearby=2, relays=1, pending=1, urgent=1, mailbox=1, late=1, profile=True,
                            sealed_orders=1, sent_orders=1, trial_orders=1, real_orders=1)
    for lang in STRINGS:
        for line in everything.describe(lang) + MeshStatus().describe(lang):
            assert line["icon"] == ICONS[line["state"]] and line["text"].strip()  # never colour alone


def test_no_line_uses_protocol_jargon_in_either_language():
    templates = [text for strings in STRINGS.values() for text in strings.values()]
    templates += [word for nouns in NOUNS.values() for pair in nouns.values() for word in pair]
    for text in templates:
        lowered = text.lower()
        assert not [word for word in JARGON if word in lowered], text
        assert not re.search(r"[0-9a-f]{12,}", text), text


# Counts from the transport layer -------------------------------------------


def test_own_messages_wait_until_a_peer_has_them_and_urgent_ones_are_counted():
    gossip, book = _node()
    for message in (_record(ME, 1), _record(ME, 2, critical=True), _record(VET, 3)):
        gossip.receive(message, now=NOW)
    status = mesh_status(gossip, own_sender=ME_ID, now=NOW)
    assert (status.nearby, status.pending, status.urgent) == (0, 2, 1)
    assert status.states()[0] == "offline"

    gossip.outbox(NGO_ID, budget=1, now=NOW)  # the urgent one goes first
    status = mesh_status(gossip, own_sender=ME_ID, now=NOW, linked=[NGO_ID])
    assert (status.nearby, status.pending, status.urgent) == (1, 1, 0)
    gossip.outbox(NGO_ID, now=NOW)
    # Still sent after the peer walks away: it left this device.
    assert mesh_status(gossip, own_sender=ME_ID, now=NOW).pending == 0


def test_sent_messages_do_not_turn_back_into_waiting_after_the_relay_window():
    clock = [NOW]
    gossip = Gossip(MessageStore(clock=lambda: clock[0], rate_limit=10_000))
    sent, unsent = _record(ME, 1), _record(ME, 2)
    for message in (sent, unsent):
        gossip.receive(message, now=NOW)
    gossip.outbox(NGO_ID, budget=1, now=NOW)
    orders = {sent.message_id: "ord-a", unsent.message_id: "ord-b"}
    status = mesh_status(gossip, own_sender=ME_ID, now=NOW, orders=orders)
    assert (status.pending, status.sealed_orders, status.sent_orders) == (1, 1, 1)

    later = T0 + gossip.store.relay_ttl + 1
    clock[0] = later
    assert gossip.outbox(NGO_ID, now=later) == ()  # gossip forgets both: too old to send
    status = mesh_status(gossip, own_sender=ME_ID, now=later, orders=orders)
    assert (status.pending, status.sealed_orders, status.sent_orders, status.trial_orders) == (0, 0, 0, 2)
    assert status.states()[0] == "offline_idle"


def test_reading_status_never_marks_anything_as_sent():
    gossip, book = _node()
    gossip.receive(_record(ME, 1), now=NOW)
    for _ in range(3):
        mesh_status(gossip, own_sender=ME_ID, now=NOW, linked=[NGO_ID], peer_book=book)
    assert gossip.peers() == () and gossip.seen(NGO_ID) == frozenset()
    assert len(gossip.outbox(NGO_ID, now=NOW)) == 1


def test_profileless_linked_peers_count_as_nearby_and_only_fresh_relay_profiles_as_relays():
    gossip, book = _node()
    for message in (
        _profile(RELAY, transports=("relay:https://relay.example/",)),
        _profile(FORESTER, transports=(f"ble:{FORESTER_ID}",)),
        _profile(VET, transports=("relay:https://old.example/",), status="withdrawn"),
    ):
        assert book.learn(message) is not None
    linked = [NGO_ID, RELAY_ID, FORESTER_ID, VET_ID, NGO_ID]
    status = mesh_status(gossip, own_sender=ME_ID, now=NOW, linked=linked, peer_book=book)
    assert (status.nearby, status.relays) == (4, 1)
    assert _texts(status)[0] == "Connected to 4 peers via 1 relay"

    stale = mesh_status(gossip, own_sender=ME_ID, now=T0 + 2 * 86_400, linked=linked, peer_book=book)
    assert (stale.nearby, stale.relays) == (4, 0)
    assert mesh_status(gossip, own_sender=ME_ID, now=NOW, linked=linked).relays == 0


def test_profile_is_shared_only_while_this_device_publishes_an_active_one():
    gossip, _ = _node()
    assert mesh_status(gossip, own_sender=ME_ID, now=NOW).profile is False  # opted out: still works
    gossip.receive(_profile(VET), now=NOW)
    assert mesh_status(gossip, own_sender=ME_ID, now=NOW).profile is False  # someone else's
    gossip.receive(_profile(ME), now=NOW)
    assert mesh_status(gossip, own_sender=ME_ID, now=NOW).profile is True
    gossip.receive(_profile(ME, status="withdrawn", created_at=T0 + 1), now=NOW)
    assert mesh_status(gossip, own_sender=ME_ID, now=NOW).profile is False


def test_mailbox_and_late_captures_are_counted():
    gossip, _ = _node()
    mailbox = Mailbox(gossip)
    mail = SignedMessage.sign("dm-ciphertext", {"ciphertext_cid": "cid:1", "recipient": NGO_ID}, VET, created_at=T0, nonce="m1")
    assert mailbox.deposit(mail, now=NOW)
    old = _record(VET, 9, created_at=NOW - 8 * 86_400)
    result = reconcile([], [old, _record(VET, 10)], now=NOW)
    status = mesh_status(gossip, own_sender=ME_ID, now=NOW, mailbox=mailbox, reconciled=result)
    assert (status.mailbox, status.late) == (1, 1)
    assert mesh_status(gossip, own_sender=ME_ID, now=T0 + 2 * 86_400, mailbox=mailbox).mailbox == 0


def test_orders_are_sealed_until_passed_on_and_dry_run_unless_the_gate_accepted_them():
    gossip, _ = _node()
    first, second = _record(ME, 1), _record(ME, 2)
    for message in (first, second):
        gossip.receive(message, now=NOW)
    orders = {first.message_id: "ord-a", second.message_id: "ord-b"}
    market = BtMarket(Pair(PULSE, BT_ON_KNITWEB))
    status = mesh_status(gossip, own_sender=ME_ID, now=NOW, market=market, orders=orders)
    assert (status.sealed_orders, status.sent_orders, status.trial_orders, status.real_orders) == (2, 0, 2, 0)
    assert market.order_mode("ord-a") == SIGNED_DRY_RUN

    gossip.outbox(NGO_ID, budget=1, now=NOW)

    class GateAccepted:
        def order_mode(self, order_id: str) -> str:
            return REAL_FUNDS if order_id == "ord-b" else SIGNED_DRY_RUN

    status = mesh_status(gossip, own_sender=ME_ID, now=NOW, market=GateAccepted(), orders=orders)
    assert (status.sealed_orders, status.sent_orders, status.trial_orders, status.real_orders) == (1, 1, 1, 1)
    assert mesh_status(gossip, own_sender=ME_ID, now=NOW, orders=orders).trial_orders == 2  # no market: dry-run


def test_status_from_real_state_shows_no_ids():
    gossip, book = _node()
    gossip.receive(_profile(ME), now=NOW)
    gossip.receive(_record(ME, 1, critical=True), now=NOW)
    book.learn(_profile(RELAY, transports=("relay:https://relay.example/",)))
    status = mesh_status(gossip, own_sender=ME_ID, now=NOW, linked=[RELAY_ID], peer_book=book,
                         orders={_record(ME, 1).message_id: "ord-a"})
    for lang in STRINGS:
        for line in status.describe(lang):
            assert not re.search(r"[0-9a-f]{12,}|did:|bt:", line["text"]), line


# The browser copy ----------------------------------------------------------

CASES = [
    MeshStatus(),
    MeshStatus(pending=2),
    MeshStatus(nearby=1, relays=1),
    MeshStatus(nearby=3, relays=2, pending=1, urgent=1),
    MeshStatus(nearby=2, mailbox=5, late=1, profile=True),
    MeshStatus(pending=1, sealed_orders=1, trial_orders=1),
    MeshStatus(nearby=4, sent_orders=3, sealed_orders=1, trial_orders=2, real_orders=2),
]


def test_browser_copy_has_the_same_strings_and_icons():
    js = (ROOT / "docs" / "mesh-status.js").read_text(encoding="utf-8")
    for lang, strings in STRINGS.items():
        for text in strings.values():
            assert json.dumps(text, ensure_ascii=False) in js, (lang, text)
    for icon in ICONS.values():
        assert json.dumps(icon, ensure_ascii=False) in js
    assert "innerHTML" not in js


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_browser_copy_describes_every_case_exactly_like_python():
    script = (
        f"require({json.dumps(str(ROOT / 'docs' / 'mesh-status.js'))});"
        "const cases = JSON.parse(process.argv[1]);"
        "console.log(JSON.stringify(cases.map(([counts, lang]) => globalThis.BTMeshStatus.describe(counts, lang))));"
    )
    cases = [(dataclasses.asdict(status), lang) for status in CASES for lang in ("en", "nl", "xx")]
    output = subprocess.run(["node", "-e", script, json.dumps(cases)], capture_output=True, text=True, check=True).stdout
    assert json.loads(output) == [MeshStatus(**counts).describe(lang) for counts, lang in cases]
