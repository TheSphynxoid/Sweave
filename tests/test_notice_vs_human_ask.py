"""A pending notice never blocks a human ask (A4 dogfood run, 2026-11-23).

The escalation store keeps ONE record per delegation. A specialist's
``escalate`` notice (kind ``escalation``, audience ``orchestrator``)
is read by the orchestrator at synthesis; it asks the human nothing.
In the A4 run the reviewer filed a "review nearly complete" notice,
then hit the 300-step ceiling: the ceiling flow saw a pending record,
bypassed, and the reviewer died without the keep/stop question and
without a verdict.

Rule: a pending NOTICE does not own the slot against a human ask; the
human ask replaces it and carries the notice along
(``superseded_notice``) so synthesis still shows it to the
orchestrator.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.test_ceiling_soft_cap import CEILING_SENTINEL, _ok, _runner_parts


async def _notice(store, did: str, text: str = "review nearly complete") -> None:
    await store.create(
        delegation_id=did,
        question=text,
        kind="escalation",
        audience="orchestrator",
    )


@pytest.mark.asyncio
async def test_store_carries_a_pending_notice_into_the_replacing_record(tmp_path: Path):
    from sweave.runtime.escalation import EscalationStore

    store = EscalationStore(base_dir=tmp_path)
    await _notice(store, "d1", "found a harness gap")
    rec = await store.create(
        delegation_id="d1", question="Keep or stop?", options=["Keep waiting", "Stop it"]
    )
    carried = rec.get("superseded_notice")
    assert carried is not None and carried["question"] == "found a harness gap"
    assert carried["created_at"]


@pytest.mark.asyncio
async def test_store_does_not_carry_a_human_question(tmp_path: Path):
    from sweave.runtime.escalation import EscalationStore

    store = EscalationStore(base_dir=tmp_path)
    await store.create(delegation_id="d1", question="Which DB?", options=["a", "b"])
    rec = await store.create(delegation_id="d1", question="Keep or stop?")
    assert rec.get("superseded_notice") is None


@pytest.mark.asyncio
async def test_ceiling_asks_over_a_pending_notice(tmp_path: Path):
    import asyncio

    notice_ready = asyncio.Event()

    async def _ceiling_after_notice(kwargs):
        await asyncio.wait_for(notice_ready.wait(), timeout=15)
        return CEILING_SENTINEL

    _ScriptedRuntime, _esc_store, _runner, _trace_events, _wait_for_question = (
        _runner_parts(tmp_path)
    )
    store = _esc_store(tmp_path)
    runtime = _ScriptedRuntime([_ceiling_after_notice, _ok], esc_store=store)
    runner = _runner(tmp_path, runtime)
    d = await runner.submit(agent="reviewer", task="t", project_name="p1")

    await _notice(store, d.delegation_id)
    notice_ready.set()
    async def _ceiling_question():
        while True:
            rec = await store.get(delegation_id=d.delegation_id)
            if rec and rec.get("status") == "pending" and (rec.get("metadata") or {}).get("ceiling"):
                return rec
            await asyncio.sleep(0.1)

    asked = await asyncio.wait_for(_ceiling_question(), 15)
    assert (asked.get("superseded_notice") or {}).get("question") == "review nearly complete"
    await store.answer(delegation_id=d.delegation_id, response="Keep going")
    terminal = await runner.wait(d.delegation_id, timeout=30)
    assert terminal is not None and terminal.status == "review"
    assert len(runtime.calls) == 2


def test_synthesis_lines_show_a_superseded_notice():
    from sweave.chat.loop import child_escalation_lines

    lines = child_escalation_lines(
        "reviewer",
        {
            "kind": "question",
            "status": "answered",
            "question": "Keep or stop?",
            "response": "Keep going",
            "superseded_notice": {"question": "found a harness gap", "created_at": "x"},
        },
    )
    joined = "\n".join(lines)
    assert "[child-authored] Q: Keep or stop?" in joined
    assert "[human-supplied] A: Keep going" in joined
    assert "notice" in joined and "[child-authored] found a harness gap" in joined
