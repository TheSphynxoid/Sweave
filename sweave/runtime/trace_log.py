"""Per-delegation structured trace log.

Each delegation gets a JSONL file at ``~/.sweave/traces/{delegation_id}.jsonl``
(one JSON object per line). The trace captures everything a human or a
later tool needs to reconstruct what happened:

* status transitions (queued → running → review → done/failed)
* prompts sent to the agent
* output chunks from the agent
* tool calls and their results
* error payloads

The format is intentionally simple so it can be tailed (``tail -f``),
ingested into a log pipeline, or parsed with one ``json.loads`` per line.

This module is dependency-free (stdlib only) and can be imported from
both sync (ProjectManager) and async (JobRunner) contexts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sweave.security import require_safe_identifier
from sweave.timestamps import stamp

# Event type vocabulary (free-form strings; we don't enforce a closed set
# but a few common ones are documented here for reference).
#
#   "build_stamp"     -- FIRST line of every trace: which Sweave build
#                        (backend version + short commit + dirty flag)
#                        produced the run the trace records
#   "status_changed"  -- status transition; payload must include "status"
#   "prompt_sent"     -- prompt text sent to the agent
#   "output_chunk"    -- a chunk of agent output (M1.8 streams these)
#   "tool_call"       -- agent invoked a tool; payload has tool_name + args
#   "tool_result"     -- tool returned; payload has tool_name + result
#   "error"           -- agent or harness raised; payload has the error
#   "metadata"        -- arbitrary structured context (worktree, branch, PR)


def _now_iso() -> str:
    return stamp()


#: Process-wide observers of every appended trace record (spend limits
#: Task 3: the spend meter is a projection of these events, so it hangs
#: off the one writer instead of being a second store).
_LISTENERS: list[Callable[[dict[str, Any]], None]] = []


def add_trace_listener(fn: Callable[[dict[str, Any]], None]) -> Callable[[], None]:
    """Call ``fn(record)`` after every trace line is written; returns a
    remover. A raising listener is logged and skipped — a trace write
    never fails because an observer did."""
    _LISTENERS.append(fn)

    def _remove() -> None:
        try:
            _LISTENERS.remove(fn)
        except ValueError:
            pass

    return _remove


def _notify(record: dict[str, Any]) -> None:
    for fn in list(_LISTENERS):
        try:
            fn(record)
        except Exception as e:  # noqa: BLE001 -- observers never fail a write
            logging.getLogger(__name__).warning("trace listener failed: %s", e)


class TraceLog:
    """JSONL trace writer for a single delegation.

    Call :meth:`append` to write one event. The first call to ``append``
    creates the parent directory if it does not exist, writes one
    ``build_stamp`` event (which Sweave build produced this run) and then
    the caller's event; subsequent calls are just ``append + flush`` for
    crash-safety.

    Threading: a single TraceLog is safe to use from one asyncio loop OR
    multiple threads, but not both at once. The runner (M1.prep step 6)
    is single-loop; the agent process (if it ever writes) is a separate
    process with its own TraceLog instance.
    """

    def __init__(self, delegation_id: str, base_dir: Path | None = None) -> None:
        self.delegation_id = require_safe_identifier(
            delegation_id, field="delegation_id"
        )
        self.base_dir = base_dir or Path.home() / ".sweave" / "traces"
        self.path = self.path_for(self.base_dir, self.delegation_id)
        self._lock = threading.Lock()
        self._fp: Any = None  # lazily opened

    @classmethod
    def path_for(cls, base_dir: Path, delegation_id: str) -> Path:
        """The single writer of the trace-path shape (2026-10-02
        security pass).

        Every ``{id}.jsonl`` path — writer *and* readers (the detail
        view, ``read_trace``, the CLI) — resolves through here, so the
        "identifiers are path-safe" invariant has one owner
        (:mod:`sweave.security`) and one path constructor. Backslash
        traversal and absolute ids die here instead of at whichever
        call site happened to remember.
        """
        safe_id = require_safe_identifier(delegation_id, field="delegation_id")
        return base_dir / f"{safe_id}.jsonl"

    def _ensure_open(self) -> None:
        if self._fp is not None:
            return
        self.base_dir.mkdir(parents=True, exist_ok=True)
        # Open in line-buffered append mode so each write is durable on
        # close / flush; the fsync per line is the caller's choice.
        self._fp = open(self.path, "a", encoding="utf-8", buffering=1)

    def _write_record(self, record: dict[str, Any]) -> None:
        """Serialise + append one record + fsync (caller holds the lock).

        The ONE write path — every line (the caller's event and the
        first-append build stamp) goes through here, so the redaction
        boundary cannot be bypassed. 2026-10-02 security pass: the trace
        is a *persistent* store that outlives the turn — a secret that
        leaked into a prompt or a tool output must not persist in
        plaintext (the review bundle established the rule; traces share
        ``sweave.security.redact_secrets``). Never fails a write:
        redaction degrades to the original line.
        """
        line = json.dumps(record, ensure_ascii=False)
        try:
            from sweave.security import redact_secrets

            line, _redactions = redact_secrets(line)
        except Exception:  # noqa: BLE001 -- a trace write never fails on redaction
            pass
        self._ensure_open()
        self._fp.write(line + "\n")
        self._fp.flush()
        try:
            os.fsync(self._fp.fileno())
        except OSError:
            pass

    def append(self, event: str, payload: dict[str, Any] | None = None) -> None:
        """Append one event to the trace.

        ``payload`` may be omitted for status-only events. The written
        object always has ``ts`` and ``event``; the rest of the payload
        is preserved verbatim. The FIRST append to a fresh trace writes
        one ``build_stamp`` event before the caller's event (see
        :meth:`_write_record` + the event vocabulary above); a
        pre-existing trace file is appended to as-is — the stamp is
        written once per run, never re-stamped.
        """
        record = {
            "ts": _now_iso(),
            "event": event,
            "delegation_id": self.delegation_id,
        }
        if payload:
            record.update(payload)
        stamp_record: dict[str, Any] | None = None
        with self._lock:
            # Build stamp (v19): on the FIRST append to a trace — the
            # file does not exist yet — carry one ``build_stamp`` event
            # before the caller's event, so the trace itself says which
            # Sweave build produced the run it records. Covers task,
            # chat and handoff traces whichever writer path opens the
            # trace; the event vocabulary is free-form orchestrator-side
            # (GOTCHAS.md "Session lifecycle" gotcha 8) and consumers
            # filter by event name (the spend meter folds a fixed set).
            # The existence check sits under THIS INSTANCE's write lock,
            # so racing first appends on one TraceLog cannot both stamp;
            # the lock is per-instance and separate instances for the
            # same delegation path exist (job_runner's runner +
            # permission-bridge instances, short-lived router instances)
            # — one writer per delegation is the module contract, not
            # something this lock enforces across instances. The stamp
            # keeps
            # the stamp-small rule (version + short sha + flag, no
            # paths); a stamp failure degrades to missing fields — it
            # never loses the caller's event.
            if not self.path.exists():
                stamp_record = {
                    "ts": _now_iso(),
                    "event": "build_stamp",
                    "delegation_id": self.delegation_id,
                }
                try:
                    from sweave.version import process_build_stamp

                    stamp_record.update(process_build_stamp())
                except Exception:  # noqa: BLE001 -- a stamp never fails a write
                    pass
                self._write_record(stamp_record)
            self._write_record(record)
        # Listeners are notified outside the write lock (unchanged
        # ordering — a listener must never be able to deadlock a write).
        if stamp_record is not None:
            _notify(stamp_record)
        _notify(record)

    def fsync(self) -> None:
        """Force a flush to disk. Mostly for tests."""
        with self._lock:
            if self._fp is not None:
                self._fp.flush()
                try:
                    os.fsync(self._fp.fileno())
                except OSError:
                    pass

    def close(self) -> None:
        with self._lock:
            if self._fp is not None:
                try:
                    self._fp.flush()
                    os.fsync(self._fp.fileno())
                except OSError:
                    pass
                self._fp.close()
                self._fp = None

    # -- async wrappers --------------------------------------------------

    async def aappend(self, event: str, payload: dict[str, Any] | None = None) -> None:
        """Async wrapper around :meth:`append`. File I/O happens on a
        thread to keep the event loop responsive for large output chunks.
        """
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.append, event, payload)

    async def aclose(self) -> None:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.close)

    # -- context-manager sugar ------------------------------------------

    def __enter__(self) -> TraceLog:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    async def __aenter__(self) -> TraceLog:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()


def read_trace(delegation_id: str, base_dir: Path | None = None) -> list[dict]:
    """Read every line of a trace file. For debugging / Children detail view.

    Malformed lines are skipped with a warning, never raised — the trace
    is a debugging artefact, not a critical store.
    """
    base = base_dir or Path.home() / ".sweave" / "traces"
    path = TraceLog.path_for(base, delegation_id)
    if not path.exists():
        return []
    out: list[dict] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out
