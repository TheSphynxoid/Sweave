"""Soft total limit (incident 2026-09-11, slice 3).

The turn budget was a hard kill: an unwitnessed cap expiry failed the
delegation even when the human would rather keep waiting. Now the first
unwitnessed expiry files a blocking keep/stop question (``kind`` =
``question``, existing inline card) instead of failing:
* keep -> exactly one full re-arm, then the next unwitnessed expiry fails;
* stop / skip -> the turn fails now with ``turn_stopped_by_user``;
* a pending non-soft hold keeps the old hold path (no soft question);
* no store -> old fail-fast (best-effort).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from sweave.runtime.delegation_store import Delegation, PerProjectDelegationStores
from sweave.runtime.escalation import EscalationStore
from sweave.runtime.job_runner import JobRunner
from sweave.runtime.trace_log import TraceLog, read_trace


class _StubTool:
    async def execute(self, agent, task, model=None, task_id=None):
        raise AssertionError("direct _bounded_turn tests never touch the tool")


def _runner(tmp_path: Path, store, timeout: float = 0.2) -> JobRunner:
    rt = SimpleNamespace(escalation_store=store)
    return JobRunner(
        delegate_tool=_StubTool(),
        delegation_stores=PerProjectDelegationStores(),
        specialist_runtime=rt,  # type: ignore[arg-type]
        turn_timeout=timeout,
    )


def _delegation() -> Delegation:
    return Delegation(agent="backend", task="slow work", model="")


def _trace(tmp_path: Path, did: str = "d-soft") -> TraceLog:
    return TraceLog(did, base_dir=tmp_path)


def _events(tmp_path: Path, did: str = "d-soft") -> list[str]:
    return [e["event"] for e in read_trace(did, base_dir=tmp_path)]


async def _wait_soft_question(store, did: str) -> dict[str, Any]:
    for _ in range(500):
        await asyncio.sleep(0.01)
        rec = await store.get(delegation_id=did)
        if (
            rec
            and rec.get("status") == "pending"
            and (rec.get("metadata") or {}).get("soft_limit")
        ):
            return rec
    raise AssertionError("soft-limit question never filed")


@pytest.mark.asyncio
async def test_keep_arms_once_then_second_expiry_fails(tmp_path: Path):
    """Keep -> one full re-arm; the next unwitnessed expiry fails loud
    (never asks twice in one turn)."""
    store = EscalationStore(base_dir=tmp_path, timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    done = asyncio.Event()

    async def work():
        await done.wait()
        return "SENTINEL"

    async def driver():
        rec = await _wait_soft_question(store, d.delegation_id)
        first_id = rec["escalation_id"]
        await store.answer(delegation_id=d.delegation_id, response="Keep waiting")
        return first_id

    main = asyncio.ensure_future(runner._bounded_turn(work(), d, _trace(tmp_path)))
    first_id = await driver()
    ok, out = await main
    # The work never finishes: the keep re-arm expires once more and
    # the second unwitnessed expiry fails (no second question).
    assert (ok, out) == (False, None)
    rec = await store.get(delegation_id=d.delegation_id)
    assert rec["escalation_id"] == first_id  # asked exactly once
    events = _events(tmp_path)
    assert "turn_soft_limit_asked" in events
    assert "turn_soft_limit_extended" in events
    assert "turn_timeout" in events


@pytest.mark.asyncio
async def test_keep_then_finish_returns_success(tmp_path: Path):
    """Keep -> work finishes inside the re-armed budget -> success."""
    store = EscalationStore(base_dir=tmp_path, timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    done = asyncio.Event()

    async def work():
        await done.wait()
        return "SENTINEL"

    async def driver():
        await _wait_soft_question(store, d.delegation_id)
        await store.answer(delegation_id=d.delegation_id, response="Keep waiting")
        # Finish inside the re-armed budget: wait for the extension
        # event, then complete immediately (well before it expires).
        for _ in range(500):
            await asyncio.sleep(0.01)
            if "turn_soft_limit_extended" in _events(tmp_path):
                break
        done.set()

    main = asyncio.ensure_future(runner._bounded_turn(work(), d, _trace(tmp_path)))
    await driver()
    ok, out = await main
    # The keep re-arm fired and the work finished inside it -> success.
    assert (ok, out) == (True, "SENTINEL")
    assert "turn_soft_limit_extended" in _events(tmp_path)


@pytest.mark.asyncio
async def test_stop_fails_now_with_user_stopped(tmp_path: Path):
    """'Stop it' fails the turn immediately with the user_stopped detail."""
    store = EscalationStore(base_dir=tmp_path, timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()

    async def work():
        await asyncio.sleep(1000)
        return "NEVER"

    async def driver():
        await _wait_soft_question(store, d.delegation_id)
        await store.answer(delegation_id=d.delegation_id, response="Stop it")

    main = asyncio.ensure_future(runner._bounded_turn(work(), d, _trace(tmp_path)))
    await driver()
    ok, out = await main
    assert (ok, out) == (False, "user_stopped")
    events = _events(tmp_path)
    assert "turn_soft_limit_stop" in events
    assert "turn_timeout" not in events


@pytest.mark.asyncio
async def test_non_soft_hold_takes_old_path_no_soft_question(tmp_path: Path):
    """A pending permission hold keeps the existing hold path; no soft
    question is filed alongside it."""
    store = EscalationStore(base_dir=tmp_path, timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    done = asyncio.Event()

    await store.create(
        delegation_id=d.delegation_id,
        question="Permission required: ...",
        options=["allow once", "deny"],
        kind="permission",
        audience="human",
        timeout_seconds=None,
        metadata={"requestID": "per_x"},
    )

    async def work():
        await done.wait()
        return "SENTINEL"

    async def driver():
        # Wait for the hold to engage (event-gated, not sleep-gated),
        # answer it, then finish: the turn must succeed with no soft
        # question ever filed.
        for _ in range(500):
            await asyncio.sleep(0.01)
            if any(
                e.get("event") == "turn_extended"
                for e in read_trace("d-soft", base_dir=tmp_path)
            ):
                break
        await store.answer(delegation_id=d.delegation_id, response="allow once")
        done.set()

    main = asyncio.ensure_future(runner._bounded_turn(work(), d, _trace(tmp_path)))
    await driver()
    ok, out = await main
    assert (ok, out) == (True, "SENTINEL")
    events = _events(tmp_path)
    assert "turn_soft_limit_asked" not in events
    assert any(
        e.get("event") == "turn_extended" and e.get("reason") == "escalation_pending"
        for e in read_trace("d-soft", base_dir=tmp_path)
    )


@pytest.mark.asyncio
async def test_no_store_fails_fast_as_before(tmp_path: Path):
    """No runtime/store wired: old fail-fast, no question possible."""
    runner = JobRunner(
        delegate_tool=_StubTool(),
        delegation_stores=PerProjectDelegationStores(),
        specialist_runtime=None,
        turn_timeout=0.2,
    )
    d = _delegation()

    async def work():
        await asyncio.sleep(1000)
        return "NEVER"

    ok, out = await runner._bounded_turn(work(), d, _trace(tmp_path))
    assert (ok, out) == (False, None)
    assert "turn_timeout" in _events(tmp_path)


# -- The question says elapsed time + last activity (A4 small fix) -----


def _write_trace(
    tmp_path: Path, did: str, events: list[tuple[str, dict[str, Any], Any]]
) -> TraceLog:
    """Hand-written trace lines with explicit ts values (no sleeps)."""
    traces = tmp_path / "traces"
    traces.mkdir(parents=True, exist_ok=True)
    lines = []
    for event, payload, ts in events:
        rec = {"ts": ts.isoformat() if hasattr(ts, "isoformat") else ts, "event": event}
        rec.update(payload)
        lines.append(json.dumps(rec, ensure_ascii=False))
    (traces / f"{did}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return TraceLog(did, base_dir=traces)


@pytest.mark.asyncio
async def test_soft_question_names_elapsed_and_last_activity(tmp_path: Path):
    """A4 small fix: the human reads how long the turn has actually run
    and what it was last doing — never the budget, never 'defer activity'."""
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    now = datetime.now()
    d.started_at = now - timedelta(minutes=14)  # the record owns the start
    trace = _write_trace(
        tmp_path,
        d.delegation_id,
        [
            ("status_changed", {"status": "running"}, now - timedelta(minutes=14)),
            ("tool.started", {"tool": "bash"}, now - timedelta(minutes=8)),
        ],
    )

    assert await runner._ask_soft_limit(d, trace, budget=14400.0) is True
    rec = await store.get(delegation_id=d.delegation_id)
    text = str(rec.get("question") or "")
    assert "14400" not in text  # the budget, not the elapsed time
    assert "defer activity" not in text
    assert "14 min" in text  # elapsed run time, minutes under an hour
    assert "bash" in text  # the last tool in flight
    assert "8 min" in text  # how old the last activity is
    assert "Keep waiting or stop it?" in text  # parsing + options untouched
    # Forensics: the measured facts ride the record's metadata.
    meta = rec["metadata"]
    assert meta["soft_limit"] is True and meta["agent"] == "backend"
    assert 13 * 60 <= meta["elapsed_s"] <= 15 * 60
    assert "bash" in meta["last_pulse"]
    asked = [
        e for e in read_trace(d.delegation_id, base_dir=tmp_path / "traces")
        if e.get("event") == "turn_soft_limit_asked"
    ]
    assert asked and asked[-1].get("budget") == 14400.0
    assert 13 * 60 <= asked[-1]["elapsed_s"] <= 15 * 60
    assert "bash" in asked[-1]["last_pulse"]


@pytest.mark.asyncio
async def test_soft_question_honest_when_no_pulse_events(tmp_path: Path):
    """No pulse at all: say so, invent no number, still no budget."""
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    now = datetime.now()
    d.started_at = now - timedelta(minutes=3)
    trace = _write_trace(
        tmp_path,
        d.delegation_id,
        [("status_changed", {"status": "running"}, now - timedelta(minutes=3))],
    )

    assert await runner._ask_soft_limit(d, trace, budget=14400.0) is True
    rec = await store.get(delegation_id=d.delegation_id)
    text = str(rec.get("question") or "")
    assert "14400" not in text
    assert "defer activity" not in text
    assert "no tool or reasoning activity recorded yet" in text
    assert "ago" not in text  # no invented last-activity age
    meta = rec["metadata"]
    assert "last_pulse" not in meta  # only known keys are recorded
    assert meta["elapsed_s"] >= 120  # the start is still known


@pytest.mark.asyncio
async def test_soft_question_survives_unreadable_trace(tmp_path: Path):
    """A trace that was never written: the question still files with
    honest fallback text, never crashes."""
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    ghost = TraceLog("ghost", base_dir=tmp_path / "traces")

    assert await runner._ask_soft_limit(d, ghost, budget=14400.0) is True
    rec = await store.get(delegation_id=d.delegation_id)
    text = str(rec.get("question") or "")
    assert "14400" not in text
    assert "defer activity" not in text
    assert "Keep waiting or stop it?" in text
    meta = rec["metadata"]
    assert "elapsed_s" not in meta and "last_pulse" not in meta


@pytest.mark.asyncio
async def test_soft_question_uses_pulse_age_when_no_start(tmp_path: Path):
    """No ``started_at`` on the record but an old pulse: fall back to the pulse
    age with honest 'quiet for' phrasing — never an invented elapsed."""
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    trace = _write_trace(
        tmp_path,
        d.delegation_id,
        [
            ("status_changed", {"status": "running"}, "not-a-timestamp"),
            ("tool.completed", {"tool": "bash"},
             (datetime.now() - timedelta(hours=2)).isoformat()),
        ],
    )

    assert await runner._ask_soft_limit(d, trace, budget=14400.0) is True
    rec = await store.get(delegation_id=d.delegation_id)
    text = str(rec.get("question") or "")
    assert "14400" not in text
    assert "quiet for" in text  # honest pulse-age fallback
    assert "bash" in text
    assert "2 h" in text or "2h" in text  # hours+minutes formatting
    assert "elapsed_s" not in rec["metadata"]
    assert "bash" in rec["metadata"]["last_pulse"]


def test_fmt_duration_minutes_and_hours(tmp_path: Path):
    """Minutes under an hour; hours+minutes above (the question's units)."""
    fmt = _runner(tmp_path, EscalationStore(base_dir=tmp_path / "esc",
                                            timeout_seconds=None))._fmt_duration
    assert fmt(45.0) == "45 seconds"
    assert fmt(14 * 60) == "14 minutes"
    assert fmt(59 * 60) == "59 minutes"
    assert fmt(60 * 60) == "1 hour"
    assert fmt(90 * 60) == "1 hour 30 minutes"
    assert fmt(2 * 3600 + 5 * 60) == "2 hours 5 minutes"


def test_fmt_duration_singular_units(tmp_path: Path):
    """Reviewer N1 (parallel1 run): "1 minutes" read wrong."""
    fmt = _runner(tmp_path, EscalationStore(base_dir=tmp_path / "esc",
                                            timeout_seconds=None))._fmt_duration
    assert fmt(1.0) == "1 second"
    assert fmt(60.0) == "1 minute"
    assert fmt(3660.0) == "1 hour 1 minute"
    assert fmt(2 * 3600 + 60) == "2 hours 1 minute"


@pytest.mark.asyncio
async def test_soft_question_names_the_open_bash_command(tmp_path: Path):
    """The brief asked for the command in flight, not just "bash": a
    long test run and a hung agent must read differently."""
    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    now = datetime.now()
    cmd = "python -m pytest tests -n auto -q   " + "-x " * 60
    trace = _write_trace(
        tmp_path,
        d.delegation_id,
        [
            ("status_changed", {"status": "running"}, now - timedelta(minutes=14)),
            ("tool.started", {"tool": "bash", "state": {"input": {"command": cmd}}},
             now - timedelta(minutes=8)),
        ],
    )
    assert await runner._ask_soft_limit(d, trace, budget=14400.0) is True
    rec = await store.get(delegation_id=d.delegation_id)
    text = str(rec.get("question") or "")
    assert "python -m pytest tests -n auto -q -x" in text  # whitespace collapsed
    assert "-x " * 40 not in text  # shortened


@pytest.mark.asyncio
async def test_soft_question_survives_tz_aware_stamps(tmp_path: Path):
    """Reviewer N2: an aware ts made `now - ts` raise TypeError, so the
    question was never filed. Unreadable start -> fall back, still ask.
    Trace stamps carry their offset since 2026-11-28 (sweave.timestamps),
    so an aware trace stamp is now read, not skipped."""
    from datetime import UTC

    store = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
    runner = _runner(tmp_path, store)
    d = _delegation()
    aware = datetime.now(UTC)
    d.started_at = aware - timedelta(minutes=14)
    trace = _write_trace(
        tmp_path,
        d.delegation_id,
        [
            ("status_changed", {"status": "running"}, aware - timedelta(minutes=14)),
            ("tool.started", {"tool": "bash"}, aware - timedelta(minutes=8)),
        ],
    )
    assert runner._turn_elapsed(d) is None
    pulse = runner._last_pulse(trace)
    assert pulse is not None and pulse[1] == "tool.started bash"
    assert pulse[0] >= 479
    assert await runner._ask_soft_limit(d, trace, budget=14400.0) is True
    rec = await store.get(delegation_id=d.delegation_id)
    assert "Keep waiting or stop it?" in str(rec.get("question") or "")
