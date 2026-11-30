"""TraceLog tests."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sweave.runtime.trace_log import TraceLog, read_trace


def test_write_and_read_back(tmp_path: Path):
    log = TraceLog("d-1", base_dir=tmp_path)
    log.append("status_changed", {"status": "queued"})
    log.append("prompt_sent", {"prompt": "hello"})
    log.append("status_changed", {"status": "done"})
    log.close()

    events = read_trace("d-1", base_dir=tmp_path)
    # The first append carries the build_stamp event before the
    # caller's first event (v19: every trace says which build ran).
    assert len(events) == 4
    assert events[0]["event"] == "build_stamp"
    assert events[1]["event"] == "status_changed"
    assert events[1]["status"] == "queued"
    assert events[3]["status"] == "done"
    # Every event has the delegation id + ts
    for e in events:
        assert e["delegation_id"] == "d-1"
        assert "ts" in e


def test_read_missing_returns_empty(tmp_path: Path):
    assert read_trace("does-not-exist", base_dir=tmp_path) == []


def test_read_skips_malformed_lines(tmp_path: Path):
    log = TraceLog("d-2", base_dir=tmp_path)
    log.append("ok", {"k": 1})
    log.close()
    # Manually append garbage to the file
    path = log.path
    with path.open("a", encoding="utf-8") as f:
        f.write("not json\n")
        f.write("\n")
    log.append("ok2", {"k": 2})
    log.close()
    events = read_trace("d-2", base_dir=tmp_path)
    # The pre-existing file (garbage appended by hand above) gets no
    # build_stamp event on the next append — the stamp is written once
    # when the trace is created, never re-stamped.
    assert len(events) == 3
    assert [e["event"] for e in events] == ["build_stamp", "ok", "ok2"]


def test_context_manager_closes(tmp_path: Path):
    with TraceLog("d-3", base_dir=tmp_path) as log:
        log.append("e", {"k": 1})
    # File should exist and be readable (stamp + the caller's event)
    events = read_trace("d-3", base_dir=tmp_path)
    assert len(events) == 2


def test_concurrent_writes_are_atomic_per_line(tmp_path: Path):
    """Multiple threads can call append safely (one line at a time)."""
    import threading

    log = TraceLog("d-4", base_dir=tmp_path)
    barrier = threading.Barrier(8)

    def worker(n: int) -> None:
        barrier.wait()
        for i in range(20):
            log.append("ev", {"thread": n, "i": i})

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    log.close()
    events = read_trace("d-4", base_dir=tmp_path)
    # Exactly ONE build_stamp even though the first appends raced: the
    # existence check sits under the write lock, so no double stamp.
    assert len(events) == 8 * 20 + 1, f"expected 161 events, got {len(events)}"
    assert sum(1 for e in events if e["event"] == "build_stamp") == 1
    # Every line must be valid JSON
    for e in events:
        json.dumps(e)  # raises if malformed


# --- v19 build stamp -------------------------------------------------------


@pytest.mark.integration
def test_first_append_stamps_before_the_callers_event(tmp_path: Path):
    """The FIRST append writes one build_stamp event (which Sweave build
    produced this run) before the caller's event; the second append
    writes no second stamp."""
    log = TraceLog("d-stamp", base_dir=tmp_path)
    log.append("status_changed", {"status": "queued"})
    log.append("prompt_sent", {"prompt": "hi"})
    log.close()

    events = read_trace("d-stamp", base_dir=tmp_path)
    assert events[0]["event"] == "build_stamp"
    assert events[1]["event"] == "status_changed"
    # One stamp, and only one — a later append never re-stamps.
    stamps = [e for e in events if e["event"] == "build_stamp"]
    assert len(stamps) == 1
    # Small, path-free stamp: the three build facts (+ the standard
    # ts/event/delegation_id envelope), JSON-serialisable.
    assert set(stamps[0]) == {"ts", "event", "delegation_id", "backend", "commit", "dirty"}
    assert isinstance(stamps[0]["dirty"], bool)
    json.dumps(stamps[0])


def test_preexisting_trace_file_gets_no_stamp(tmp_path: Path):
    """A trace file that already exists (a record written by an older
    build, a hand-written file) is appended to as-is — no extra stamp
    event is injected on its first append in this process."""
    import json as _json

    path = TraceLog.path_for(tmp_path, "d-pre")
    path.write_text(_json.dumps({"ts": "t", "event": "status_changed"}) + "\n", encoding="utf-8")

    log = TraceLog("d-pre", base_dir=tmp_path)
    log.append("prompt_sent", {"prompt": "hi"})
    log.close()

    events = read_trace("d-pre", base_dir=tmp_path)
    assert [e["event"] for e in events] == ["status_changed", "prompt_sent"]
