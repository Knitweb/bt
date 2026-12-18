"""Conflict-free merge of BT message logs (#17), in one replay order (#18).

A message log, such as the ``MessageStore`` log one device captured offline,
is a grow-only set of signed messages keyed on message ID, the canonical hash
of the signed content. Merging is set union, so it is idempotent, commutative
and associative: devices may merge in any order and any number of times and
reach the same set. Nothing is ever removed, so there is nothing to conflict.

Order is derived, never stored: signed ``created_at``, then the lower message
ID (``order_key``, as inside a ``forward_order`` class). Every node that holds
the same set derives the same sequence and the same log bytes.
"""

from __future__ import annotations

from typing import Iterable

from .bluetooth import SignedMessage, frame, order_key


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

    No clock is read, and no ingest limit applies: no ``max_age`` (#79), rate
    limit or nonce check. Those guard live ingest; here they would make the
    result depend on the local clock or on merge order, and an offline capture
    may arrive days later. A sender that reused a nonce on two devices signed
    two different messages, and both are kept.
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
