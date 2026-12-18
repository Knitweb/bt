"""Plain-language mesh and relay status for the trade UI (#84).

``mesh_status`` reads a node's transport state and counts what a user needs to
know; ``MeshStatus.describe`` turns the counts into short lines, each an icon
plus a text label, in English or Dutch. No line names a protocol detail, so
the same lines serve Low-literacy roles.

Reading status never changes delivery: it uses only inventories and
seen-sets, never ``Gossip.outbox`` or ``Mailbox.replay``, which mark messages
as sent.

docs/mesh-status.js holds the same ``describe`` for the browser;
tests/test_mesh_status.py checks that both give the same lines.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Iterable, Mapping

from .bluetooth import PRIORITY_CRITICAL, priority_class, relay_expired
from .descriptor import PeerBook
from .gossip import Gossip
from .mailbox import Mailbox
from .market import BtMarket
from .merge import EXPIRED_CAPTURE, Reconciled
from .readiness import REAL_FUNDS

RELAY_TRANSPORT = "relay:"
"""Prefix of a descriptor transport that names a relay, e.g. ``relay:https://...``."""

ICONS = {
    "connected": "⇄", "nearby": "⇄", "offline": "⊘", "offline_idle": "⊘",
    "sending": "✉", "sent": "✓", "urgent": "⚑", "mailbox": "⌂", "late": "◷",
    "profile": "◉", "no_profile": "○", "sealed": "⧖", "passed_on": "✓",
    "trial": "⚗", "real_funds": "¤",
}
"""One glyph per state, always shown beside its text: colour is never the only cue."""

TONES = {
    "connected": "ok", "nearby": "ok", "offline": "wait", "offline_idle": "info",
    "sending": "wait", "sent": "ok", "urgent": "info", "mailbox": "info", "late": "warn",
    "profile": "info", "no_profile": "info", "sealed": "wait", "passed_on": "ok",
    "trial": "info", "real_funds": "warn",
}

STRINGS = {
    "en": {
        "connected": "Connected to {nearby} via {relays}",
        "nearby": "Connected to {nearby} nearby, no relay",
        "offline": "Offline — messages wait in the mailbox ({pending})",
        "offline_idle": "Offline — nothing waiting to be sent",
        "sending": "Waiting to be sent ({pending})",
        "sent": "Everything is sent",
        "urgent": "Urgent messages go first ({urgent})",
        "mailbox": "Keeping mail for devices that are offline ({mailbox})",
        "late": "Arrived too late and left out ({late})",
        "profile": "Profile shared with the network",
        "no_profile": "No profile shared — this device still passes messages on",
        "sealed": "Order sealed, will be sent when a device is in reach ({sealed_orders})",
        "passed_on": "Order passed on to the network ({sent_orders})",
        "trial": "Order is a trial (dry-run), no money moves ({trial_orders})",
        "real_funds": "Order uses real money ({real_orders})",
    },
    "nl": {
        "connected": "Verbonden met {nearby} via {relays}",
        "nearby": "Verbonden met {nearby} in de buurt, zonder relay",
        "offline": "Offline — berichten wachten in de postbus ({pending})",
        "offline_idle": "Offline — er wacht niets op verzending",
        "sending": "Wacht op verzending ({pending})",
        "sent": "Alles is verstuurd",
        "urgent": "Spoedberichten gaan voor ({urgent})",
        "mailbox": "Bewaart post voor apparaten die offline zijn ({mailbox})",
        "late": "Te laat binnengekomen, niet meegenomen ({late})",
        "profile": "Profiel gedeeld met het netwerk",
        "no_profile": "Geen profiel gedeeld — dit apparaat geeft wel berichten door",
        "sealed": "Order verzegeld, wordt verstuurd zodra er verbinding is ({sealed_orders})",
        "passed_on": "Order doorgegeven aan het netwerk ({sent_orders})",
        "trial": "Order is proefversie (dry-run), er gaat geen geld om ({trial_orders})",
        "real_funds": "Order gebruikt echt geld ({real_orders})",
    },
}
"""Every line in both languages. The trade UI renders ``en``; ``nl`` is ready for i18n."""

NOUNS = {
    "en": {"nearby": ("peer", "peers"), "relays": ("relay", "relays")},
    "nl": {"nearby": ("peer", "peers"), "relays": ("relay", "relays")},
}
"""Singular and plural for counts that stand inside a sentence."""


@dataclass(frozen=True)
class MeshStatus:
    """What the user needs to know about the mesh, as counts."""

    nearby: int = 0
    """Devices linked now, with or without a profile."""
    relays: int = 0
    """Of those, the ones whose profile names a relay transport."""
    pending: int = 0
    """This device's messages that no other device has yet."""
    urgent: int = 0
    """Of those, the signed critical ones, which are sent first."""
    mailbox: int = 0
    """Mail kept for devices that are offline."""
    late: int = 0
    """Offline captures left out at the last sync because they were too old."""
    profile: bool = False
    """This device shares a fresh, active profile with the network."""
    sealed_orders: int = 0
    """This device's orders that no other device has yet."""
    sent_orders: int = 0
    """This device's orders that at least one other device has."""
    trial_orders: int = 0
    """Orders in signed dry-run mode: no money moves."""
    real_orders: int = 0
    """Orders the real-funds gate accepted."""

    def states(self) -> tuple[str, ...]:
        """The lines to show, the connection line first."""
        if self.nearby:
            states = ["connected" if self.relays else "nearby", "sending" if self.pending else "sent"]
        else:
            states = ["offline" if self.pending else "offline_idle"]
        for state, count in (("urgent", self.urgent), ("mailbox", self.mailbox), ("late", self.late)):
            if count:
                states.append(state)
        states.append("profile" if self.profile else "no_profile")
        for state, count in (
            ("sealed", self.sealed_orders), ("passed_on", self.sent_orders),
            ("trial", self.trial_orders), ("real_funds", self.real_orders),
        ):
            if count:
                states.append(state)
        return tuple(states)

    def describe(self, lang: str = "en") -> list[dict[str, str]]:
        """Each line as ``{state, icon, tone, text}``; the first one is the badge."""
        strings, nouns = STRINGS.get(lang, STRINGS["en"]), NOUNS.get(lang, NOUNS["en"])
        values: dict[str, object] = asdict(self)
        for key, (one, other) in nouns.items():
            count = values[key]
            values[key] = f"{count} {one if count == 1 else other}"
        return [
            {"state": state, "icon": ICONS[state], "tone": TONES[state], "text": strings[state].format(**values)}
            for state in self.states()
        ]

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def mesh_status(
    gossip: Gossip,
    *,
    own_sender: str,
    now: int,
    linked: Iterable[str] = (),
    peer_book: PeerBook | None = None,
    mailbox: Mailbox | None = None,
    reconciled: Reconciled | None = None,
    market: BtMarket | None = None,
    orders: Mapping[str, str] | None = None,
) -> MeshStatus:
    """Count a node's mesh state for ``own_sender`` (its ``bt:`` sender ID).

    ``linked`` is the link layer's word for which peers are in reach now (for
    example the senders a ``RadioBridge.nearby()`` call returned): message
    history alone cannot say who is still there. A linked peer with no
    profile counts as nearby; it counts as a relay only if ``peer_book`` holds
    its fresh, active descriptor naming a ``relay:`` transport.

    A message of this node counts as sent once any peer's gossip seen-set has
    it, because this node sent it there or a mailbox replayed it there.
    Seen-sets live in memory and are bounded, so after a restart a message can
    count as waiting again; the next contact sends it once more and the
    receiver drops the copy. Only messages inside the relay window (signed
    ``created_at`` at most ``relay_ttl`` before ``now`` and, for an offer, not
    past its signed expiry) count as waiting or sent: gossip never sends other
    ones and forgets who had them.

    ``orders`` maps the message ID that carries each of this node's orders to
    its ``BtMarket`` order ID; ``market.order_mode`` says whether real money is
    involved. Without a market every order is a dry-run (#134). An order
    outside the relay window is neither sealed nor passed on any more.
    """
    store = gossip.store
    linked = frozenset(linked)
    seen: set[str] = set()
    for peer in gossip.peers():
        seen |= gossip.seen(peer)

    relays = 0
    if peer_book is not None:
        for peer in linked:
            descriptor = peer_book.get(peer)
            if peer_book.standing(peer, now=now).profiled and any(
                    transport.startswith(RELAY_TRANSPORT) for transport in descriptor.transports):
                relays += 1

    own = []
    for message_id in store.inventory() + store.relay_inventory(now=now):
        message = store.get(message_id, now=now)
        if message is not None and message.sender == own_sender:
            own.append(message)
    pending = [
        message for message in own
        if not relay_expired(message, now, store.relay_ttl) and message.message_id not in seen
    ]

    profiles = PeerBook(clock=lambda: now)
    for message in own:
        if message.message_type == "capability":
            profiles.learn(message)

    sealed = sent = trial = real = 0
    for message_id, order_id in (orders or {}).items():
        message = store.get(message_id, now=now)
        live = message is None or not relay_expired(message, now, store.relay_ttl)
        if message_id in seen and live:
            sent += 1
        elif message is not None and live:
            sealed += 1
        if market is not None and market.order_mode(order_id) == REAL_FUNDS:
            real += 1
        else:
            trial += 1

    return MeshStatus(
        nearby=len(linked),
        relays=relays,
        pending=len(pending),
        urgent=sum(1 for message in pending if priority_class(message) == PRIORITY_CRITICAL),
        mailbox=len(mailbox.inventory(now=now)) if mailbox is not None else 0,
        late=sum(1 for reason in reconciled.rejected.values() if reason == EXPIRED_CAPTURE) if reconciled else 0,
        profile=profiles.standing(own_sender, now=now).profiled,
        sealed_orders=sealed,
        sent_orders=sent,
        trial_orders=trial,
        real_orders=real,
    )
