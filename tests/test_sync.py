"""``bt sync``: a deterministic dry-run diff before the reconciled log is written (#33)."""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from bt.bluetooth import MessageStore, SignedMessage, frame, read_log
from bt.canonical import canonical_bytes
from bt.cli import main
from bt.merge import CAPTURE_MAX_AGE, EXPIRED_CAPTURE, merge, merged_log, reconcile
from bt.sync import apply, plan, render

from .test_merge import KEYS, T0, _message, _second_signature

DAY = 86_400
NOW = T0 + 30 * DAY


def _copies(message: SignedMessage) -> list[SignedMessage]:
    """The message and two more valid signatures by its author, smallest frame first."""
    signed = canonical_bytes(message.unsigned_dict())
    copies = [message] + [
        SignedMessage.from_dict({**message.to_dict(), "signature": _second_signature(KEYS[0], signed, salt)})
        for salt in (b"phone", b"laptop")
    ]
    return sorted(copies, key=frame)


def _write(path: Path, messages: list[SignedMessage]) -> Path:
    path.write_bytes(b"".join(frame(message) + b"\n" for message in messages))
    return path


@pytest.fixture
def logs(tmp_path: Path) -> dict:
    """A local log in arrival order and three overlapping capture logs."""
    old = _message(KEYS[0], 1, created_at=NOW - 3 * DAY)
    newer = _message(KEYS[1], 2, created_at=NOW - 2 * DAY)
    small_held, _, large_held = _copies(_message(KEYS[0], 3, created_at=NOW - DAY))
    fresh = [_message(KEYS[1], 10 + index, created_at=NOW - 3600 * index) for index in range(4)]
    small_new, middle_new, _ = _copies(_message(KEYS[0], 20, created_at=NOW - 60))
    stale = _message(KEYS[2], 30, created_at=NOW - CAPTURE_MAX_AGE - 1)
    held = [newer, large_held, old]  # arrival order, not replay order
    sources = [
        _write(tmp_path / "phone.jsonl", [fresh[0], fresh[1], small_held, stale, middle_new]),
        _write(tmp_path / "laptop.jsonl", [fresh[1], fresh[2], newer, small_new]),
        _write(tmp_path / "relay.jsonl", [fresh[3], stale, old]),
    ]
    return {
        "local": _write(tmp_path / "node.jsonl", held), "sources": sources, "held": held,
        "added": sorted([*fresh, small_new], key=lambda m: (m.created_at, m.message_id)),
        "stale": stale, "small_held": small_held, "large_held": large_held, "small_new": small_new,
    }


def _sync(capsys, local: Path, sources: list[Path], *extra: str) -> tuple[int, str]:
    code = main(["sync", str(local), *map(str, sources), "--now", str(NOW), *extra])
    return code, capsys.readouterr().out


def test_dry_run_prints_one_diff_for_every_run_and_source_order(logs, capsys):
    before = logs["local"].read_bytes()
    outputs = {_sync(capsys, logs["local"], list(order)) for order in itertools.permutations(logs["sources"])}
    outputs.add(_sync(capsys, logs["local"], logs["sources"]))
    assert len(outputs) == 1
    ((code, output),) = outputs
    assert code == 0 and output.endswith("dry run: nothing written; --apply writes this result\n")
    assert logs["local"].read_bytes() == before
    assert str(logs["local"].parent) not in output


def test_dry_run_flag_is_the_default_and_excludes_apply(logs, capsys):
    before = logs["local"].read_bytes()
    assert _sync(capsys, logs["local"], logs["sources"], "--dry-run") == _sync(capsys, logs["local"], logs["sources"])
    assert logs["local"].read_bytes() == before
    with pytest.raises(SystemExit) as refused:
        main(["sync", str(logs["local"]), str(logs["sources"][0]), "--dry-run", "--apply"])
    assert refused.value.code == 2 and "not allowed with" in capsys.readouterr().err
    assert logs["local"].read_bytes() == before


def test_diff_lists_added_events_expired_captures_and_resolved_conflicts(logs):
    sync = plan(logs["local"], logs["sources"], now=NOW)
    assert sync.added == tuple(logs["added"])
    assert sync.rejected == ((logs["stale"], EXPIRED_CAPTURE),)
    conflicts = {message_id: (count, raw, replaces) for message_id, count, raw, replaces in sync.conflicts}
    assert conflicts == {
        logs["small_held"].message_id: (2, frame(logs["small_held"]), True),
        logs["small_new"].message_id: (2, frame(logs["small_new"]), False),
    }
    assert sync.duplicates == 6  # second copies of fresh[1], newer, old, stale and of both conflicting IDs
    assert sync.reordered
    text = render(sync)
    assert f"  - {logs['stale'].created_at} {logs['stale'].message_id} expired capture\n" in text
    assert f"  ~ {logs['small_held'].message_id} 2 frames, keep sha256:" in text and ", replaces the held copy\n" in text
    assert "add 5\n" in text and "reject 1\n" in text and "conflict 2\n" in text and "duplicate 6\n" in text
    assert "reorder held lines into replay order\n" in text


def test_apply_writes_the_order_independent_merge_and_is_idempotent(logs, capsys):
    _, dry = _sync(capsys, logs["local"], logs["sources"])
    code, applied = _sync(capsys, logs["local"], logs["sources"][::-1], "--apply")
    assert code == 0 and applied.endswith("\napplied\n")
    assert applied.rsplit("\n", 2)[0] == dry.rsplit("\n", 2)[0]  # the same diff, then what was done

    captures = [read_log(path) for path in logs["sources"]]
    expected = merged_log(reconcile(logs["held"], *captures, now=NOW).messages)
    assert logs["local"].read_bytes() == expected
    assert read_log(logs["local"]) == tuple(
        message for message in merge(logs["held"], *captures) if message.message_id != logs["stale"].message_id
    )

    code, again = _sync(capsys, logs["local"], logs["sources"], "--apply")
    assert code == 0 and again.endswith("result unchanged\napplied: nothing to write\n")
    assert "add 0\n" in again and "reorder" not in again and "conflict 0\n" in again
    assert logs["local"].read_bytes() == expected


def test_the_diff_names_exactly_the_frames_apply_changes(logs):
    before = set(logs["local"].read_bytes().splitlines())
    sync = plan(logs["local"], logs["sources"], now=NOW)
    assert apply(logs["local"], sync) is True
    after = set(logs["local"].read_bytes().splitlines())
    replaced = [raw for _, _, raw, replaces in sync.conflicts if replaces]
    assert after - before == {frame(message) for message in sync.added} | set(replaced)
    assert before - after == {frame(logs["large_held"])}


def test_applied_log_opens_as_a_store(logs):
    apply(logs["local"], plan(logs["local"], logs["sources"], now=NOW))
    store = MessageStore(clock=lambda: NOW, log_path=logs["local"])
    expected = {message.message_id for message in (*logs["held"], *logs["added"])}
    assert set(store.inventory()) == expected


def test_a_missing_local_log_starts_empty(logs, tmp_path, capsys):
    local = tmp_path / "new-node.jsonl"
    code, output = _sync(capsys, local, logs["sources"])
    assert code == 0 and "local 0 messages" in output and not local.exists()
    assert _sync(capsys, local, logs["sources"], "--apply")[0] == 0
    captures = [read_log(path) for path in logs["sources"]]
    assert local.read_bytes() == merged_log(reconcile([], *captures, now=NOW).messages)


def test_a_forged_capture_refuses_the_whole_sync(logs, tmp_path, capsys):
    genuine = _message(KEYS[0], 40, created_at=NOW)
    forged = {**genuine.to_dict(), "payload": {"cid": "sha256:evil"}}
    bad = tmp_path / "forged.jsonl"
    bad.write_bytes(frame(genuine) + b"\n" + canonical_bytes(forged) + b"\n")
    before = logs["local"].read_bytes()
    code = main(["sync", str(logs["local"]), str(bad), "--now", str(NOW), "--apply"])
    assert code == 2 and "refused" in capsys.readouterr().err
    assert logs["local"].read_bytes() == before


def test_apply_refuses_a_log_that_changed_after_the_plan(logs):
    sync = plan(logs["local"], logs["sources"], now=NOW)
    _write(logs["local"], logs["held"][:1])
    with pytest.raises(ValueError, match="changed"):
        apply(logs["local"], sync)
    assert read_log(logs["local"]) == tuple(logs["held"][:1])
