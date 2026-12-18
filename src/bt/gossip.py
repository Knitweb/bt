"""Multi-hop gossip: each held message goes to each neighbour at most once.

``Gossip`` sits on one ``MessageStore``. It remembers, per neighbour, which
message IDs that neighbour already has, because this node either sent them or
received them from it. Fan-out to a neighbour is ``forward_order`` minus that
seen-set, so priority classes and ``FORWARD_QUOTA`` apply unchanged and nothing
goes back to where it came from.

The hop count travels beside the frame, never inside it: the frame is signed
and frozen. A relay can therefore lie about hops. The hop limit only bounds
how far honest nodes carry a message; message-ID dedup and the seen-sets are
what stop loops and amplification.
"""

from __future__ import annotations

from .bluetooth import MessageStore, SignedMessage, relay_expired

MAX_HOPS = 7
"""Default number of links a message may cross."""


class Gossip:
    """Per-neighbour fan-out over a ``MessageStore``.

    Seen-sets are bounded: at most ``seen_capacity`` IDs per neighbour and
    ``max_peers`` neighbours, least recently used first out. Gossip forwards
    nothing past ``relay_expired`` (the store's ``relay_ttl`` after the signed
    ``created_at``, or an offer's signed expiry), and seen entries older than
    ``relay_ttl`` are dropped, so expiry never causes a repeat send. Seen-sets
    and hop counts live in memory. After a restart a node may send a message
    once more; the receiver drops the duplicate by message ID without spending
    quota.
    """

    def __init__(
        self, store: MessageStore, *, max_hops: int = MAX_HOPS, seen_capacity: int = 4096, max_peers: int = 256,
    ) -> None:
        for name, value in (("max_hops", max_hops), ("seen_capacity", seen_capacity), ("max_peers", max_peers)):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self.store = store
        self.max_hops = max_hops
        self.seen_capacity = seen_capacity
        self.max_peers = max_peers
        self._hops: dict[str, int] = {}
        self._seen: dict[str, dict[str, int]] = {}

    def receive(self, message: SignedMessage, *, peer: str | None = None, hops: int = 0, now: int | None = None) -> bool:
        """Ingest ``message`` that crossed ``hops`` links, last from ``peer``.

        A local message has no ``peer`` and 0 hops. Returns what
        ``MessageStore.ingest`` returns. A message the store rejects raises
        ``ValueError`` and leaves no trace here either. A correctly signed copy
        of a held message returns False without ingest, however old, so
        ``peer`` is still marked. The lowest hop count seen for a message is
        kept, so a shorter path can carry it further.
        """
        if type(hops) is not int or hops < 0:
            raise ValueError("hops must be a non-negative integer")
        message_id = message.message_id
        held = self.store.get(message_id, now=now) is not None and message.verify_signature()
        accepted = False if held else self.store.ingest(message, now=now)
        if self.store.get(message_id, now=now) is not None:
            self._hops[message_id] = min(hops, self._hops.get(message_id, hops))
            if peer is not None:
                self._mark(peer, message_id, message.created_at)
        return accepted

    def outbox(self, peer: str, budget: int | None = None, *, now: int | None = None) -> tuple[tuple[SignedMessage, int], ...]:
        """What to send ``peer`` now: messages in ``forward_order``, each with the hop count to send beside it.

        Skips what ``peer`` already has, messages that have used ``max_hops``
        and messages past ``relay_expired``. Everything returned counts as
        sent to ``peer``, so call this only for frames you transmit.
        """
        clock = self.store._clock() if now is None else now
        horizon = clock - self.store.relay_ttl
        seen = self._seen.get(peer, {})
        for message_id in [key for key, created_at in seen.items() if created_at < horizon]:
            del seen[message_id]
        skip, live = set(seen), {}
        for message_id in self.store.inventory() + self.store.relay_inventory(now=now):
            message = self.store.get(message_id, now=now)
            if relay_expired(message, clock, self.store.relay_ttl):
                skip.add(message_id)
                continue
            live[message_id] = self._hops.get(message_id, 0)
            if live[message_id] >= self.max_hops:
                skip.add(message_id)
        self._hops = live
        sent = []
        for message_id in self.store.forward_order(budget, exclude=skip, now=now):
            message = self.store.get(message_id, now=now)
            self._mark(peer, message_id, message.created_at)
            sent.append((message, live[message_id] + 1))
        return tuple(sent)

    def peers(self) -> tuple[str, ...]:
        """Neighbours with a seen-set, least recently used first."""
        return tuple(self._seen)

    def seen(self, peer: str) -> frozenset[str]:
        """IDs ``peer`` is known to have: this node sent them or received them from it."""
        return frozenset(self._seen.get(peer, ()))

    def mark(self, peer: str, message: SignedMessage) -> None:
        """Record that ``peer`` has ``message``, for example after a mailbox delivered it."""
        self._mark(peer, message.message_id, message.created_at)

    def forget(self, peer: str, message_id: str) -> None:
        """Undo a mark: ``peer`` may lack ``message_id`` after all, e.g. it never acknowledged the transfer.

        The next ``outbox(peer)`` offers the message again, in its
        ``forward_order`` place. If ``peer`` had it anyway, it drops the copy
        by message ID.
        """
        seen = self._seen.get(peer)
        if seen is not None:
            seen.pop(message_id, None)

    def _mark(self, peer: str, message_id: str, created_at: int) -> None:
        """Record that ``peer`` has ``message_id``; refresh both LRU positions."""
        seen = self._seen.pop(peer, None)
        if seen is None:
            seen = {}
            if len(self._seen) >= self.max_peers:
                del self._seen[next(iter(self._seen))]
        self._seen[peer] = seen
        seen.pop(message_id, None)
        seen[message_id] = created_at
        if len(seen) > self.seen_capacity:
            del seen[next(iter(seen))]
