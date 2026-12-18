"""Conflict-free merge of BT message logs (#17), in one replay order (#18).

A message log, such as the ``MessageStore`` log one device captured offline,
is a grow-only set of signed messages keyed on message ID, the canonical hash
of the signed content. Merging is set union, so it is idempotent, commutative
and associative: devices may merge in any order and any number of times and
reach the same set. Nothing is ever removed, so there is nothing to conflict.

Order is derived, never stored: signed ``created_at``, then the lower message
ID (``order_key``, as inside a ``forward_order`` class). Every node that holds
the same set derives the same sequence and the same log bytes.

``reconcile`` is where a node takes offline captures into the log it holds: a
capture whose signed ``created_at`` is too old is left out (#32).
"""

from __future__ import annotations

from typing import Iterable, NamedTuple

from .bluetooth import MAX_CLOCK_SKEW, MAX_RELAY_TTL, SignedMessage, frame, order_key

CAPTURE_MAX_AGE = MAX_RELAY_TTL
"""Default ``max_age`` of ``reconcile``: no relay or mailbox holds a message longer."""
EXPIRED_CAPTURE = "expired capture"
FUTURE_CAPTURE = "future capture"


class Reconciled(NamedTuple):
    messages: tuple[SignedMessage, ...]
    """The new log, in replay order, as ``merge`` gives it."""
    rejected: dict[str, str]
    """Message ID to reason, for each capture left out."""


def merge(*logs: Iterable[SignedMessage]) -> tuple[SignedMessage, ...]:
    """The union of ``logs`` by message ID, in replay order.

    Every message must verify as a restart from a log checks it: ``verify()``
    for a version this node interprets, ``verify_signature()`` for a newer one,
    which is kept unchanged. Otherwise ValueError is raised and nothing is
    returned.

    One message ID can come with two valid frames only if its author signed the
    same content twice (Ed25519 allows more than one valid signature). The
    smaller ``frame()`` is kept, so the result never depends on which log held
    which copy.

    No clock is read, and no ingest limit applies: no clock-skew bound (#79),
    rate limit or nonce check. Those guard live ingest; here they would make
    the result depend on the local clock or on merge order, and an offline
    capture may arrive days later. ``reconcile`` is where a node takes
    captures in, and it applies the clock bounds there. A sender that reused a
    nonce on two devices signed two different messages, and both are kept.
    """
    messages: dict[bytes, SignedMessage] = {}
    kept: dict[str, bytes] = {}
    for log in logs:
        for message in log:
            raw = frame(message)
            if raw not in messages:
                if not (message.verify() if message.supported else message.verify_signature()):
                    raise ValueError("invalid BT message in log")
                messages[raw] = message
            message_id = message.message_id
            if message_id not in kept or raw < kept[message_id]:
                kept[message_id] = raw
    held = {message_id: messages[raw] for message_id, raw in kept.items()}
    return tuple(message for _, message in sorted(held.items(), key=order_key))


def merged_log(*logs: Iterable[SignedMessage]) -> bytes:
    """``merge(*logs)`` as ``MessageStore`` log bytes: one ``frame()`` per line.

    Identical on every node for the same union. A ``MessageStore`` opened on
    these bytes holds exactly the merged messages.
    """
    return b"".join(frame(message) + b"\n" for message in merge(*logs))


def reconcile(
    held: Iterable[SignedMessage], *captures: Iterable[SignedMessage], now: int,
    max_age: int = CAPTURE_MAX_AGE, max_future_skew: int = MAX_CLOCK_SKEW,
) -> Reconciled:
    """Merge offline ``captures`` into the ``held`` log, leaving out expired and future-dated captures.

    A captured message that ``held`` lacks is left out, with ``EXPIRED_CAPTURE``,
    when its signed ``created_at`` is more than ``max_age`` seconds before
    ``now``. ``created_at`` is signed, so nobody but the author can make an old
    capture look fresh. A message ``held`` already has is never checked again
    and never removed: syncing the same capture twice, or re-injecting a merged
    message, leaves the log unchanged.

    ``max_future_skew`` bounds how far ``created_at`` may lie after ``now``
    (``FUTURE_CAPTURE``, #79). It defaults to ``MAX_CLOCK_SKEW`` and, like
    ``max_age``, is an argument: this function never reads the environment, so
    the same inputs give the same result. A capture of any age in the past is
    kept up to ``max_age``; the future side has its own bound.

    ``now`` is passed, never read from a clock, so the same inputs give the
    same result on every node. Messages are verified as ``merge`` verifies them.
    """
    if type(now) is not int:
        raise ValueError("now must be an integer")
    if type(max_age) is not int or max_age <= 0:
        raise ValueError("max_age must be a positive integer")
    if type(max_future_skew) is not int or max_future_skew < 0:
        raise ValueError("max_future_skew must be a non-negative integer")
    held = tuple(held)
    known = {message.message_id for message in held}
    kept: list[SignedMessage] = []
    rejected: dict[str, str] = {}
    for message in merge(held, *captures):
        if message.message_id not in known:
            if now - message.created_at > max_age:
                rejected[message.message_id] = EXPIRED_CAPTURE
                continue
            if message.created_at - now > max_future_skew:
                rejected[message.message_id] = FUTURE_CAPTURE
                continue
        kept.append(message)
    return Reconciled(tuple(kept), rejected)
