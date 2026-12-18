"""Mailbox relay: hold addressed messages for offline peers, replay them on reconnect.

A ``Mailbox`` holds verified ``bt.bluetooth.v1`` messages whose signed payload
names a ``recipient``, the field the market beacon's direct messages already
use. The recipient is read only from signed content, so a relay cannot
redirect mail. A relay-only newer version is refused: this node never
interprets its payload.

The mailbox keeps the message object and replays ``frame()``, so the
recipient gets the author's exact bytes and checks the author, never the
mailbox. Any mailbox can stand in for another; a second one that holds the
same mail replays the same frames in the same order.

Mail is bounded per signed author (``quota``), per recipient and in total.
Over a bound the mailbox keeps the oldest mail by signed ``created_at``, then
the lower message ID. Mail lives ``relay_ttl`` seconds (the store's, at most
``MAX_RELAY_TTL``) after its signed ``created_at``. It leaves only by expiry or
eviction, never by delivery: the gossip seen-set stops a second delivery to
the same peer. An offer's signed expiry ends its hold early (``relay_expired``).
A ``created_at`` further ahead than the store's ``max_clock_skew`` is refused, so
no mail is held for more than ``relay_ttl`` plus that skew.
"""

from __future__ import annotations

from typing import Callable

from .bluetooth import SignedMessage, relay_expired, transmit_order
from .gossip import Gossip

DEFAULT_QUOTA = 32
"""Mail one signed author may have held at once, with or without a peer descriptor."""


def recipient_of(message: SignedMessage) -> str | None:
    """The signed ``recipient`` of a message this node interprets, else None."""
    recipient = message.payload.get("recipient") if message.supported else None
    return recipient if isinstance(recipient, str) and recipient else None


class Mailbox:
    """Bounded store-and-forward for addressed messages, beside a ``Gossip``.

    Every author gets the same ``quota``. A profileless peer deposits like any
    other; a descriptor buys no extra quota (see ``descriptor.PeerBook``). The
    quota follows the signed sender, not the link peer that handed the message
    over, because only the sender is authenticated.

    State lives in memory. Mail is not put in the gossip store, so the store's
    log and inventories are untouched; call ``Gossip.receive`` as well if the
    mail should also spread by gossip. The recipient's identity is the
    caller's word, as for ``Gossip.outbox``: authenticate the link before
    ``replay``. Replay deduplicates through the gossip seen-set keyed by the
    recipient's ``bt:`` sender ID, so key ``Gossip`` peers by that ID too;
    otherwise replay and gossip may both send the same mail, which the
    recipient drops by message ID.
    """

    def __init__(self, gossip: Gossip, *, quota: int = DEFAULT_QUOTA, per_recipient: int = 256, capacity: int = 4096) -> None:
        for name, value in (("quota", quota), ("per_recipient", per_recipient), ("capacity", capacity)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.gossip = gossip
        self.quota = quota
        self.per_recipient = per_recipient
        self.capacity = capacity
        self._mail: dict[str, SignedMessage] = {}

    @property
    def ttl(self) -> int:
        """Seconds mail lives after its signed ``created_at``: the store's ``relay_ttl``."""
        return self.gossip.store.relay_ttl

    def deposit(self, message: SignedMessage, *, now: int | None = None) -> bool:
        """Hold ``message`` for its signed recipient; True if it is newly held.

        Raises ValueError, and changes nothing, for a message that does not
        verify as ``bt.bluetooth.v1``, names no recipient or is dated more than
        ``max_clock_skew`` ahead of the clock (#79). Returns False, and
        changes nothing, for mail already held, mail the recipient is known to
        have, mail more than ``ttl`` from the clock either way, and mail that is
        itself the one dropped because a bound is full.
        """
        if not message.verify():
            raise ValueError("mailbox holds only verified bt.bluetooth.v1 messages")
        recipient = recipient_of(message)
        if recipient is None:
            raise ValueError("mailbox message has no signed recipient")
        if message.created_at - self._clock(now) > self.gossip.store.max_clock_skew:
            raise ValueError("future BT message")
        message_id = message.message_id
        if message_id in self._mail or message_id in self.gossip.seen(recipient) or not self._live(message, now):
            return False
        self.expire(now=now)
        self._mail[message_id] = message
        self._evict(lambda held: held.sender == message.sender, self.quota)
        self._evict(lambda held: recipient_of(held) == recipient, self.per_recipient)
        self._evict(lambda held: True, self.capacity)
        return message_id in self._mail

    def replay(self, recipient: str, budget: int | None = None, *, now: int | None = None) -> tuple[SignedMessage, ...]:
        """Mail for ``recipient`` that it does not have yet, in transmit order, at most ``budget``.

        Call this when ``recipient`` reconnects, before ``Gossip.outbox``. The
        order is ``forward_order``'s: priority classes, ``FORWARD_QUOTA``, then
        age and message ID. What is returned is marked in the recipient's
        seen-set, so neither replay nor gossip sends it to that peer again.
        Send ``frame(message)``. The mailbox counts no hops: delivery to the
        addressee is the last hop, so ``max_hops`` never blocks it.
        """
        if budget is not None and (type(budget) is not int or budget < 0):
            raise ValueError("budget must be a non-negative integer")
        self.expire(now=now)
        seen = self.gossip.seen(recipient)
        box = [(key, message) for key, message in self._mail.items() if recipient_of(message) == recipient]
        order = [key for key in transmit_order(box) if key not in seen]
        sent = tuple(self._mail[key] for key in (order if budget is None else order[:budget]))
        for message in sent:
            self.gossip.mark(recipient, message)
        return sent

    def inventory(self, *, now: int | None = None) -> tuple[str, ...]:
        """IDs of all held mail."""
        self.expire(now=now)
        return tuple(sorted(self._mail))

    def get(self, message_id: str, *, now: int | None = None) -> SignedMessage | None:
        message = self._mail.get(message_id)
        return message if message is not None and self._live(message, now) else None

    def expire(self, *, now: int | None = None) -> tuple[str, ...]:
        """Drop mail outside the TTL window and return its IDs."""
        dropped = tuple(sorted(key for key, message in self._mail.items() if not self._live(message, now)))
        for message_id in dropped:
            del self._mail[message_id]
        return dropped

    def _clock(self, now: int | None) -> int:
        return self.gossip.store._clock() if now is None else now

    def _live(self, message: SignedMessage, now: int | None) -> bool:
        """Within ``ttl`` of the clock, either way, and not past a signed offer expiry."""
        clock = self._clock(now)
        return abs(clock - message.created_at) <= self.ttl and not relay_expired(message, clock, self.ttl)

    def _evict(self, belongs: Callable[[SignedMessage], bool], bound: int) -> None:
        """Keep the ``bound`` oldest mail in a group, by signed ``created_at`` then message ID."""
        group = sorted((message.created_at, key) for key, message in self._mail.items() if belongs(message))
        for _, key in group[bound:]:
            del self._mail[key]
