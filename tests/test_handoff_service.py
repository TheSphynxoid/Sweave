"""Session handoff v1: HandoffService create / approve / report / abandon / seen.

Real ProjectManager, delegation stores and EscalationStore on tmp_path;
only ``start_turn`` and ``publish`` are fakes.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import yaml

from sweave.config.manager import ConfigManager
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.escalation import EscalationStore
from sweave.runtime.handoff import HandoffService


def _config(tmp_path: Path) -> ConfigManager:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "models": {
                    "registry_path": (tmp_path / "models.yaml").as_posix(),
                    "rules_path": (tmp_path / "rules.yaml").as_posix(),
                }
            }
        ),
        encoding="utf-8",
    )
    cm = ConfigManager(config_path=config_path)
    cm.load()
    return cm


class Env:
    def __init__(self, tmp_path: Path, *, fail_turn: bool = False) -> None:
        self.pm = ProjectManager(base_path=tmp_path / "home")
        self.proj_dir = tmp_path / "proj"
        self.proj_dir.mkdir()
        self.pm.create_project("p", self.proj_dir)
        self.stores = PerProjectDelegationStores()
        self.escalations = EscalationStore(base_dir=tmp_path / "esc", timeout_seconds=None)
        self.turns: list[tuple[str, str]] = []
        self.events: list[tuple[str, dict]] = []
        self.fail_turn = fail_turn

        async def start_turn(sid: str, text: str):
            self.turns.append((sid, text))
            if self.fail_turn:
                raise RuntimeError("boom")

        async def publish(event: str, data: dict) -> None:
            self.events.append((event, data))

        self.svc = HandoffService(
            project_manager=self.pm,
            delegation_stores=self.stores,
            escalation_store=self.escalations,
            config_manager=_config(tmp_path),
            start_turn=start_turn,
            publish=publish,
            traces_dir=tmp_path / "traces",
        )

    def origin(self, policy: str | None = "auto"):
        s = self.pm.create_session("p", "origin")
        s.handoff_policy = policy
        self.pm.save_session(s)
        return s

    async def record(self, delegation_id: str):
        store = await self.stores.for_project(self.proj_dir)
        return store.get(delegation_id)

    async def drain(self) -> None:
        await asyncio.gather(*list(self.svc._tasks), return_exceptions=True)


REPORT = {"status": "completed", "summary": "did it", "outcomes": ["a"]}


async def _running(env: Env, origin=None):
    origin = origin or env.origin()
    out = await env.svc.create(
        origin_session_id=origin.id, brief="do the thing", title=None, mode=None,
        initiator="human",
    )
    await env.drain()
    return origin, out


async def test_human_create_launches_target_and_links_both_ways(tmp_path):
    env = Env(tmp_path)
    origin = env.origin(policy="disabled")  # human bypasses policy
    out = await env.svc.create(
        origin_session_id=origin.id, brief="do the thing", title=None, mode=None,
        initiator="human", caller_delegation_id="turn1",
    )
    await env.drain()
    assert out.status == "queued"
    d = await env.record(out.delegation_id)
    t = env.pm.get_session(out.target_session_id)
    assert t.handoff_of == d.delegation_id
    assert t.name == "Handoff: do the thing"
    assert d.target_session_id == t.id
    assert d.status == "running" and d.kind == "handoff"
    assert d.parent_session_id == origin.id and d.parent_task_id == "turn1"
    assert d.task == "do the thing"
    assert env.turns == [(t.id, "do the thing")]


async def test_empty_brief_rejected_without_record(tmp_path):
    env = Env(tmp_path)
    origin = env.origin()
    out = await env.svc.create(
        origin_session_id=origin.id, brief="  \n", title=None, mode=None, initiator="human"
    )
    assert (out.status, out.reason) == ("rejected", "rejected: empty brief")
    assert (await env.stores.for_project(env.proj_dir)).list() == []


async def test_disabled_policy_rejects_orchestrator_but_not_human(tmp_path):
    env = Env(tmp_path)
    origin = env.origin(policy="disabled")
    out = await env.svc.create(
        origin_session_id=origin.id, brief="x", title=None, mode=None,
        initiator="orchestrator",
    )
    assert out.reason == "rejected: handoff disabled by policy"
    assert (await env.stores.for_project(env.proj_dir)).list() == []
    ok = await env.svc.create(
        origin_session_id=origin.id, brief="x", title="T", mode=None, initiator="human"
    )
    assert ok.status == "queued"
    await env.drain()


async def test_confirm_policy_files_escalation_and_leaves_record_queued(tmp_path):
    env = Env(tmp_path)
    origin = env.origin(policy="confirm")
    out = await env.svc.create(
        origin_session_id=origin.id, brief="big job", title="Big one", mode="direct",
        initiator="orchestrator", reason="too long",
    )
    assert out.status == "escalated"
    d = await env.record(out.delegation_id)
    assert d.status == "queued" and d.target_session_id is None
    esc = env.escalations._records[d.delegation_id]
    assert esc["metadata"] == {"handoff": True, "title": "Big one", "mode": "direct"}
    assert esc["options"] == ["approve", "decline"]
    assert esc["question"] == "Orchestrator wants to hand off: big job — reason: too long"
    assert env.turns == []

    approved = await env.svc.approve(d.delegation_id)
    await env.drain()
    assert approved.status == "queued" and approved.target_session_id
    d = await env.record(d.delegation_id)
    assert d.status == "running"
    t = env.pm.get_session(d.target_session_id)
    assert t.handoff_of == d.delegation_id
    assert (t.name, t.mode) == ("Big one", "direct")
    assert env.turns == [(d.target_session_id, "big job")]
    again = await env.svc.approve(d.delegation_id)
    assert again.status == "rejected"


async def test_depth_cap_rejects_third_level(tmp_path):
    env = Env(tmp_path)
    a = env.origin()
    _, o1 = await _running(env, a)
    b = env.pm.get_session(o1.target_session_id)
    b.handoff_policy = "auto"
    env.pm.save_session(b)
    _, o2 = await _running(env, b)
    assert o2.status == "queued"
    c = env.pm.get_session(o2.target_session_id)
    out = await env.svc.create(
        origin_session_id=c.id, brief="deeper", title=None, mode=None, initiator="human"
    )
    assert out.reason == "rejected: handoff depth limit"


async def test_failed_first_turn_keeps_handoff_running(tmp_path, caplog):
    env = Env(tmp_path, fail_turn=True)
    _, out = await _running(env)
    d = await env.record(out.delegation_id)
    assert d.status == "running" and d.report is None
    assert any(r.exc_info for r in caplog.records)


async def test_report_moves_to_review_and_notifies_origin(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    res = await env.svc.report(
        delegation_id=out.delegation_id, fields=dict(REPORT), reported_by="orchestrator"
    )
    assert res.status == "reported"
    d = await env.record(out.delegation_id)
    assert d.status == "review"
    assert d.report.summary == "did it" and d.report.reported_by == "orchestrator"
    assert d.report.cost == {"tokens": 0, "price": None}
    last = env.pm.get_session(origin.id).messages[-1]
    assert last.role == "system" and last.content == "did it"
    assert last.metadata == {"handoff_report": d.delegation_id}
    assert ("handoff.reported", {"session_id": origin.id, "delegation_id": d.delegation_id}) in (
        env.events
    )
    assert len(env.turns) == 1  # no auto-wake


async def test_second_report_rejected(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    await env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                         reported_by="human")
    res = await env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                               reported_by="human")
    assert res.reason == "rejected: already reported"


async def test_report_over_2000_chars_rejected_and_record_unchanged(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    res = await env.svc.report(
        delegation_id=out.delegation_id,
        fields={"status": "completed", "summary": "x" * 2001},
        reported_by="orchestrator",
    )
    assert res.status == "rejected" and res.reason.startswith("rejected: summary")
    d = await env.record(out.delegation_id)
    assert d.status == "running" and d.report is None


async def test_report_when_origin_deleted_rejected(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    env.pm.delete_session(origin.id)
    res = await env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                               reported_by="human")
    assert res.reason == "rejected: origin session no longer exists"
    assert (await env.record(out.delegation_id)).status == "running"


async def test_report_for_session_looks_up_handoff_of(tmp_path):
    env = Env(tmp_path)
    _, out = await _running(env)
    res = await env.svc.report_for_session(
        target_session_id=out.target_session_id, fields=dict(REPORT), reported_by="human"
    )
    assert res.status == "reported"
    none = await env.svc.report_for_session(
        target_session_id="nope", fields=dict(REPORT), reported_by="human"
    )
    assert none.status == "rejected"


async def test_abandon_writes_abandoned_report(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    await env.svc.abandon(out.delegation_id, "cancelled")
    d = await env.record(out.delegation_id)
    assert d.status == "failed"
    assert (d.report.status, d.report.summary, d.report.reported_by) == (
        "abandoned", "cancelled", "human"
    )
    assert env.pm.get_session(origin.id).messages[-1].metadata == {
        "handoff_report": d.delegation_id
    }


async def test_unseen_and_mark_seen(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    assert env.svc.unseen_reports(origin.id) == []
    await env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                         reported_by="human")
    got = env.svc.unseen_reports(origin.id)
    assert [d.delegation_id for d in got] == [out.delegation_id]
    await env.svc.mark_seen([out.delegation_id])
    assert env.svc.unseen_reports(origin.id) == []
    assert (await env.record(out.delegation_id)).report_seen_at is not None


async def test_owed_report_origin_only_while_report_back_would_succeed(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    tid = out.target_session_id
    assert (await env.svc.owed_report_origin(tid)).id == origin.id
    # An ordinary session owes nothing, and neither does the origin.
    assert await env.svc.owed_report_origin(origin.id) is None
    await env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                         reported_by="orchestrator")
    assert await env.svc.owed_report_origin(tid) is None


async def test_nothing_owed_after_cancel_or_when_origin_is_gone(tmp_path):
    env = Env(tmp_path)
    _, cancelled = await _running(env)
    await env.svc.abandon(cancelled.delegation_id, "cancelled")
    assert await env.svc.owed_report_origin(cancelled.target_session_id) is None

    origin, orphaned = await _running(env)
    env.pm.delete_session(origin.id)
    assert await env.svc.owed_report_origin(orphaned.target_session_id) is None


async def test_report_cost_rolls_up_target_chat_turns(tmp_path):
    import json

    from sweave.runtime.delegation_store import Delegation

    env = Env(tmp_path)
    _, out = await _running(env)
    store = await env.stores.for_project(env.proj_dir)
    turn = Delegation(
        agent="orchestrator", kind="chat", status="done", model="x/y",
        parent_session_id=out.target_session_id,
    )
    await store.add(turn)
    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / f"{turn.delegation_id}.jsonl").write_text(
        json.dumps({"event": "tokens_used", "input": 100, "output": 20}) + "\n",
        encoding="utf-8",
    )
    await env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                         reported_by="human")
    d = await env.record(out.delegation_id)
    assert d.report.cost["tokens"] == 120
    assert d.report.cost["price"] is None  # no rates for x/y: never invented


async def test_report_cost_counts_the_turn_that_filed_it(tmp_path):
    """report_back runs inside a turn whose tokens land only as it ends."""
    import json

    from sweave.runtime.delegation_store import Delegation

    env = Env(tmp_path)
    origin, out = await _running(env)
    store = await env.stores.for_project(env.proj_dir)
    turn = Delegation(
        agent="orchestrator", kind="chat", status="running", model="x/y",
        parent_session_id=out.target_session_id,
    )
    await store.add(turn)
    await env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                         reported_by="orchestrator")
    assert (await env.record(out.delegation_id)).report.cost["tokens"] == 0
    summary_before = (await env.record(out.delegation_id)).report.summary

    traces = tmp_path / "traces"
    traces.mkdir()
    (traces / f"{turn.delegation_id}.jsonl").write_text(
        json.dumps({"event": "tokens_used", "input": 100, "output": 20}) + "\n",
        encoding="utf-8",
    )
    await store.update(turn.delegation_id, status="done")
    env.events.clear()
    await env.svc.refresh_report_cost(out.target_session_id)

    d = await env.record(out.delegation_id)
    assert d.report.cost["tokens"] == 120
    assert d.report.summary == summary_before and d.status == "review"
    assert env.events == [
        ("handoff.reported", {"session_id": origin.id, "delegation_id": out.delegation_id})
    ]
    # Nothing new to count: no write, no event, and the origin gets no second note.
    env.events.clear()
    messages = len(env.pm.get_session(origin.id).messages)
    await env.svc.refresh_report_cost(out.target_session_id)
    assert env.events == []
    assert len(env.pm.get_session(origin.id).messages) == messages


async def test_refresh_report_cost_ignores_sessions_with_no_report(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    await env.svc.refresh_report_cost(out.target_session_id)  # owed, not filed
    await env.svc.refresh_report_cost(origin.id)  # not a handed-off session
    await env.svc.refresh_report_cost("nope")
    assert (await env.record(out.delegation_id)).report is None


async def _hold_lock_then(env: Env, coros):
    """Run *coros* concurrently while another writer holds the store lock."""
    store = await env.stores.for_project(env.proj_dir)
    async with store._lock:
        tasks = [asyncio.ensure_future(c) for c in coros]
        await asyncio.sleep(0.05)  # every contender is parked at/before the lock
    return await asyncio.gather(*tasks)


async def test_concurrent_reports_accept_exactly_one(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    results = await _hold_lock_then(env, [
        env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                       reported_by="human")
        for _ in range(2)
    ])
    assert sorted(r.status for r in results) == ["rejected", "reported"]
    assert [r.reason for r in results if r.status == "rejected"] == [
        "rejected: already reported"
    ]
    systems = [m for m in env.pm.get_session(origin.id).messages if m.role == "system"]
    assert len(systems) == 1
    assert [e for e, _ in env.events].count("handoff.reported") == 1


async def test_report_racing_abandon_has_one_winner(tmp_path):
    env = Env(tmp_path)
    origin, out = await _running(env)
    await _hold_lock_then(env, [
        env.svc.report(delegation_id=out.delegation_id, fields=dict(REPORT),
                       reported_by="human"),
        env.svc.abandon(out.delegation_id, "cancelled"),
    ])
    d = await env.record(out.delegation_id)
    systems = [m for m in env.pm.get_session(origin.id).messages if m.role == "system"]
    assert len(systems) == 1
    assert [e for e, _ in env.events].count("handoff.reported") == 1
    assert d.report is not None and systems[0].content == d.report.summary


async def test_concurrent_approvals_launch_once(tmp_path):
    env = Env(tmp_path)
    origin = env.origin(policy="confirm")
    out = await env.svc.create(
        origin_session_id=origin.id, brief="job", title=None, mode=None,
        initiator="orchestrator",
    )
    a, b = await asyncio.gather(
        env.svc.approve(out.delegation_id), env.svc.approve(out.delegation_id)
    )
    await env.drain()
    assert sorted([a.status, b.status]) == ["queued", "rejected"]
    assert len(env.turns) == 1
    assert len([s for s in env.pm.list_sessions("p") if s.handoff_of]) == 1
