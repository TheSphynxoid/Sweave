"""A3b — any trip asks keep/stop and resumes the same session.

HARNESS_HARDENING_PLAN ruling 4 (user-locked 2026-11-23): "Any trip
resumes the same session." A health trip (no_progress, failure_volume,
empty_step) or a wire death that pulsed files the keep/stop question
(the supervisor's pulsed gate); keep re-runs on the same tree with the
session resumed. Two things used to make such a trip fail with nobody
asked:

- a pending NOTICE for the orchestrator held the delegation's one
  escalation slot (the A4 dogfood reviewer, 2026-11-23: the ceiling
  half of this was fixed in ``ce40462``; the pulsed gate kept the bug);
- an ANSWERED earlier soft question (e.g. the soft-limit "keep") read
  as "already asked", so any later trip failed fast.

Owner: ``JobRunner._pulsed_rerun_gate`` / ``_ask_pulsed_rerun`` (the
slot rule is ``escalation.is_pending_notice``, one place).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_supervisor_step2 import (
    _esc_store,
    _ok,
    _runner,
    _ScriptedRuntime,
    _trace_events,
)

TRIP = (
    "[chat error: no_progress: no progress after 5 quick tool iterations "
    "(every executed call failed)]"
)


async def _trip_with_pulse(kwargs):
    kwargs["trace"].append("tool.completed", {"tool": "bash"})
    return TRIP


async def _wait_for_keep_stop(store, delegation_id: str, timeout: float = 15.0):
    import asyncio

    async def _poll():
        while True:
            rec = await store.get(delegation_id=delegation_id)
            if (
                rec is not None
                and rec.get("status") == "pending"
                and (rec.get("metadata") or {}).get("pulsed_dead_rerun")
            ):
                return rec
            await asyncio.sleep(0.1)

    return await asyncio.wait_for(_poll(), timeout)


@pytest.mark.asyncio
async def test_pending_notice_does_not_block_the_trip_ask(tmp_path: Path):
    store = _esc_store(tmp_path)

    async def _notice_then_trip(kwargs):
        await store.create(
            delegation_id=kwargs["delegation"].delegation_id,
            question="FYI: the harness drops loop_repeat events",
            kind="escalation",
            audience="orchestrator",
        )
        return await _trip_with_pulse(kwargs)

    runtime = _ScriptedRuntime([_notice_then_trip, _ok], esc_store=store)
    runner = _runner(tmp_path, runtime)
    d = await runner.submit(agent="reviewer", task="t", project_name="p1")

    asked = await _wait_for_keep_stop(store, d.delegation_id)
    # The notice rides the human ask instead of vanishing.
    assert asked.get("superseded_notice", {}).get("question", "").startswith("FYI")
    await store.answer(delegation_id=d.delegation_id, response="Keep waiting")
    terminal = await runner.wait(d.delegation_id, timeout=30)
    assert terminal is not None and terminal.status == "review"
    assert len(runtime.calls) == 2
    names = [e.get("event") for e in _trace_events(tmp_path, d.delegation_id)]
    assert "turn_soft_keep_rerun" in names


@pytest.mark.asyncio
async def test_answered_earlier_question_does_not_block_the_trip_ask(tmp_path: Path):
    store = _esc_store(tmp_path)

    async def _answered_soft_limit_then_trip(kwargs):
        did = kwargs["delegation"].delegation_id
        await store.create(
            delegation_id=did,
            question="running long, keep waiting?",
            options=["Keep waiting", "Stop it"],
            metadata={"soft_limit": True},
        )
        await store.answer(delegation_id=did, response="Keep waiting")
        return await _trip_with_pulse(kwargs)

    runtime = _ScriptedRuntime([_answered_soft_limit_then_trip, _ok], esc_store=store)
    runner = _runner(tmp_path, runtime)
    d = await runner.submit(agent="backend", task="t", project_name="p1")

    await _wait_for_keep_stop(store, d.delegation_id)
    await store.answer(delegation_id=d.delegation_id, response="Keep waiting")
    terminal = await runner.wait(d.delegation_id, timeout=30)
    assert terminal is not None and terminal.status == "review"
    assert terminal.output == "recovered output"
    assert len(runtime.calls) == 2
