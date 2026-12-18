"""``bt sync``: reconcile this node's message log with peer or capture logs (#33).

``plan`` reads the logs and works out the result with ``merge.reconcile``.
``render`` prints the result as a diff, whose text depends only on the log
contents, ``now``, ``max_age`` and ``max_clock_skew``. File paths, the order of the source logs
and the clock do not change it. A dry run, the default, prints the diff and
writes nothing. ``apply`` then atomically writes the reconciled log:
``merged_log`` of the result, which every node with the same inputs writes
byte for byte. Applying the same inputs a second time writes nothing.

A log has one writer: run ``--apply`` only while the node that owns the log
is stopped.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
from pathlib import Path
from typing import Iterable, NamedTuple

from .bluetooth import SignedMessage, frame, read_log
from .bluetooth import MAX_CLOCK_SKEW
from .merge import CAPTURE_MAX_AGE, merged_log, reconcile


class SyncPlan(NamedTuple):
    now: int
    max_age: int
    max_clock_skew: int
    before: bytes
    """The local log as it is now; empty when there is no log yet."""
    after: bytes
    """The reconciled log, as ``apply`` writes it."""
    held: int
    """Messages in the local log."""
    sources: tuple[tuple[str, int], ...]
    """SHA-256 and message count of each source log, sorted."""
    added: tuple[SignedMessage, ...]
    """Messages the local log lacks and gains, in replay order."""
    rejected: tuple[tuple[SignedMessage, str], ...]
    """Captures left out (expired or future-dated), with the reason, in replay order."""
    conflicts: tuple[tuple[str, int, bytes, bool], ...]
    """Per message ID seen with more than one valid frame, when the log does not
    hold the frame kept yet: the ID, the number of frames, the frame kept (the
    smallest), and whether it replaces a held copy."""
    duplicates: int
    """Copies dropped because their message ID was already counted."""
    reordered: bool
    """True when the held lines are not yet in replay order."""


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _order(message: SignedMessage) -> tuple[int, str]:
    return message.created_at, message.message_id


def plan(
    log: str | os.PathLike[str], sources: Iterable[str | os.PathLike[str]], *,
    now: int, max_age: int = CAPTURE_MAX_AGE, max_clock_skew: int = MAX_CLOCK_SKEW,
) -> SyncPlan:
    """What syncing ``sources`` into ``log`` changes, without changing anything.

    A missing ``log`` counts as empty. Every line of every log must verify as
    ``read_log`` checks it, or ValueError is raised and there is no plan.
    """
    path = Path(log)
    before = path.read_bytes() if path.exists() else b""
    held = read_log(path) if path.exists() else ()
    paths = [Path(source) for source in sources]
    captures = [read_log(source) for source in paths]
    result = reconcile(held, *captures, now=now, max_age=max_age, max_future_skew=max_clock_skew)

    held_frames = {message.message_id: frame(message) for message in held}
    kept = {message.message_id: frame(message) for message in result.messages}
    seen: dict[str, SignedMessage] = {}
    frames: dict[str, set[bytes]] = {}
    for message in (*held, *(message for capture in captures for message in capture)):
        seen.setdefault(message.message_id, message)
        frames.setdefault(message.message_id, set()).add(frame(message))
    copies = len(held) + sum(len(capture) for capture in captures)

    return SyncPlan(
        now=now,
        max_age=max_age,
        max_clock_skew=max_clock_skew,
        before=before,
        after=merged_log(result.messages),
        held=len(held),
        sources=tuple(sorted(
            (_sha256(source.read_bytes()), len(capture)) for source, capture in zip(paths, captures)
        )),
        added=tuple(message for message in result.messages if message.message_id not in held_frames),
        rejected=tuple(sorted(
            ((seen[message_id], reason) for message_id, reason in result.rejected.items()),
            key=lambda item: _order(item[0]),
        )),
        conflicts=tuple(
            (message_id, len(frames[message_id]), raw, message_id in held_frames)
            for message_id, raw in sorted(kept.items())
            if len(frames[message_id]) > 1 and held_frames.get(message_id) != raw
        ),
        duplicates=copies - len(frames),
        reordered=[message.message_id for message in held]
        != [message.message_id for message in result.messages if message.message_id in held_frames],
    )


def render(sync: SyncPlan) -> str:
    """The diff of ``sync`` as text: the same plan always gives the same bytes."""
    lines = [
        f"now {sync.now}  max_age {sync.max_age}  max_clock_skew {sync.max_clock_skew}",
        f"local {sync.held} messages {_sha256(sync.before)}",
        *(f"from {digest} {count} messages" for digest, count in sync.sources),
        f"add {len(sync.added)}",
        *(f"  + {m.created_at} {m.message_id} {m.message_type} {m.sender}" for m in sync.added),
        f"reject {len(sync.rejected)}",
        *(f"  - {m.created_at} {m.message_id} {reason}" for m, reason in sync.rejected),
        f"conflict {len(sync.conflicts)}",
        *(
            f"  ~ {message_id} {count} frames, keep {_sha256(raw)}" + (", replaces the held copy" if replaces else "")
            for message_id, count, raw, replaces in sync.conflicts
        ),
        f"duplicate {sync.duplicates}",
    ]
    if sync.reordered:
        lines.append("reorder held lines into replay order")
    if sync.after == sync.before:
        lines.append("result unchanged")
    else:
        lines.append(f"result {sync.after.count(b'\n')} messages {_sha256(sync.after)}")
    return "\n".join(lines) + "\n"


def apply(log: str | os.PathLike[str], sync: SyncPlan) -> bool:
    """Write ``sync.after`` to ``log`` atomically; False when it already holds those bytes.

    Refuses, with ValueError, when ``log`` changed since ``sync`` was planned.
    """
    path = Path(log)
    current = path.read_bytes() if path.exists() else b""
    if current != sync.before:
        raise ValueError("the local log changed since the dry run; plan again")
    if sync.after == current:
        return False
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".sync")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(sync.after)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    if os.name == "posix":
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return True
