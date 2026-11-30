"""Review backstop: uncovered review-requests get reviewer coverage.

Incident 2026-09-17 (session Sweave-20260916-215042-3dba3a): the
orchestrator verbalized reviewer need in synthesis ("both need
reviewer pass") and the turn closed with zero reviewer
delegations — intent with no execution. When a turn ends, every
direct child still in ``review`` with a review_request but no
reviewer coverage gets a reviewer delegation parented to ITSELF
(the review target, per the synthesis contract), validated
through the same chain rules as an MCP defer.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from sweave.runtime.delegation_store import (
    Delegation,
    PerProjectDelegationStores,
)


def _project_manager(tmp_path: Path):
    from sweave.projects import ProjectManager

    pm = ProjectManager(base_path=tmp_path / "sweave-home")
    pm.create_project("demo", path=tmp_path)
    return pm


class _StubRunner:
    """JobRunner double: validates nothing itself, records submits."""

    def __init__(self, store, manager=None) -> None:
        self._store = store
        self.delegation_manager = manager
        self.submits: list[dict[str, Any]] = []

    async def submit(self, **kwargs):
        self.submits.append(kwargs)
        d = Delegation(
            agent=kwargs["agent"],
            task=kwargs["task"],
            parent_task_id=kwargs.get("parent_task_id"),
            project_name=kwargs.get("project_name"),
            status="queued",
        )
        await self._store.add(d)
        return d

    async def cancel_subtree(self, *args, **kwargs):
        return []


def _stub_runtime():
    class _StubRuntime:
        async def run(self, **kwargs):
            await asyncio.Event().wait()
            return "never"

    return _StubRuntime()


def _chat_loop(pm, stores, runner, project_dir: Path, **kw):
    from sweave.chat.loop import ChatLoop

    return ChatLoop(
        project_manager=pm,
        specialist_runtime=_stub_runtime(),
        specialist_factory=lambda name, project=None: None,
        project_dir_resolver=lambda name: project_dir,
        delegation_stores=stores,
        event_bus=None,
        turn_timeout=60.0,
        job_runner=runner,
        **kw,
    )


def _manager(**kw):
    from sweave.runtime.delegation_manager import DelegationManager

    return DelegationManager(max_depth=kw.get("max_depth", 2),
                             chain_budget=kw.get("chain_budget", 200_000))


def _review_request() -> dict:
    return {
        "reviewer_hint": "reviewer",
        "diff_ref": {"branch": "sweave/x/backend", "worktree_path": "/tmp/wt",
                     "pr_url": None},
        "manifest_summary": "implement the thing",
        "confidence": 0.8,
    }


async def _seed_turn(store, pm, session_id: str = "s1"):
    session = pm.create_session("demo", session_name=session_id)
    chat = Delegation(agent="orchestrator", task="q", project_name="demo",
                      kind="chat", status="running")
    await store.add(chat)
    impl = Delegation(agent="backend", task="build it", project_name="demo",
                      parent_task_id=chat.delegation_id, status="review",
                      depth=1, chain_root_id=chat.delegation_id)
    impl.review_request = _review_request()
    await store.add(impl)
    return session, chat, impl


@pytest.mark.asyncio
async def test_backstop_spawns_reviewer_parented_to_target(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_turn(store, pm)

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert len(runner.submits) == 1
    sub = runner.submits[0]
    assert sub["agent"] == "reviewer"
    assert sub["parent_task_id"] == impl.delegation_id
    assert sub["project_name"] == "demo"
    assert sub["reason"].startswith("review backstop for")
    assert "sweave/x/backend" in sub["task"]
    # Persisted where cancel will find it (the incident's lesson).
    rec = store.get(sub["parent_task_id"])
    assert rec is not None
    kids = [r for r in store.list()
            if r.parent_task_id == impl.delegation_id]
    assert len(kids) == 1 and kids[0].agent == "reviewer"


@pytest.mark.asyncio
async def test_backstop_skips_covered_targets(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_turn(store, pm)
    # A live reviewer child already covers the target.
    cover = Delegation(agent="reviewer-specialist", task="review it",
                       project_name="demo", parent_task_id=impl.delegation_id,
                       status="review", depth=2,
                       chain_root_id=chat_rec.delegation_id)
    await store.add(cover)

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert runner.submits == []


@pytest.mark.asyncio
async def test_backstop_skips_judged_targets(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_turn(store, pm)
    impl.verdict = {"decision": "approve", "reviewer": "human"}
    await store.update(impl.delegation_id, verdict=impl.verdict)

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert runner.submits == []


@pytest.mark.asyncio
async def test_backstop_respawns_after_failed_reviewer(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_turn(store, pm)
    dead = Delegation(agent="reviewer", task="review it",
                      project_name="demo", parent_task_id=impl.delegation_id,
                      status="failed", depth=2,
                      chain_root_id=chat_rec.delegation_id)
    await store.add(dead)

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert len(runner.submits) == 1


@pytest.mark.asyncio
async def test_backstop_respects_chain_rules(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    # max_depth=0: any reviewer child exceeds it.
    runner = _StubRunner(store, _manager(max_depth=0))
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_turn(store, pm)

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert runner.submits == []


@pytest.mark.asyncio
async def test_backstop_ignores_non_review_children(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session = pm.create_session("demo", session_name="s1")
    chat_rec = Delegation(agent="orchestrator", task="q",
                          project_name="demo", kind="chat", status="running")
    await store.add(chat_rec)
    # Done child with a stale request, failed child, request-less child.
    for status, req in (("done", _review_request()), ("failed", _review_request()),
                        ("review", None)):
        d = Delegation(agent="backend", task="t", project_name="demo",
                       parent_task_id=chat_rec.delegation_id, status=status,
                       depth=1, chain_root_id=chat_rec.delegation_id)
        if req is not None:
            d.review_request = req
        await store.add(d)

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert runner.submits == []


@pytest.mark.asyncio
async def test_backstop_without_runner_is_silent(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    chat = _chat_loop(pm, stores, None, tmp_path)
    session = pm.create_session("demo", session_name="s1")
    # Must never raise (the turn already finalized).
    await chat._backstop_uncovered_reviews(session.id, "chat-missing")


@pytest.mark.asyncio
async def test_backstop_skips_a_record_with_review_choice_false(tmp_path: Path):
    """v20 (2026-12-01 ruling): an explicit ``review: false`` on the
    submit suppresses the AUTOMATIC reviewer only. The record still
    sits in ``review`` with its review_request (the human needs the
    diff material and promotes by hand), but it is NOT uncovered — no
    reviewer spawns, nothing is claimed, and the skip decision is
    traceable (``review_skipped`` with the reason, at the enforcement
    site)."""
    from sweave.runtime.trace_log import read_trace

    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_turn(store, pm)
    await store.update(
        impl.delegation_id,
        review_choice=False,
        review_choice_reason="cosmetic; the human reviews it inline",
    )

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert runner.submits == []
    assert chat._review_backstop_claims == set()
    skipped = [
        e for e in read_trace(chat_rec.delegation_id)
        if e.get("event") == "review_skipped"
    ]
    assert len(skipped) == 1
    assert skipped[0]["target"] == impl.delegation_id
    assert "cosmetic" in skipped[0]["reason"]


@pytest.mark.asyncio
async def test_child_with_review_choice_false_gets_no_late_reviewer(tmp_path: Path):
    """The same suppression on the late path (the child settles after
    its turn already ended): review_entered routes through the SAME
    guard in _backstop_review_target, so one choice covers both
    triggers."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    _session, _chat_rec, impl = await _seed_ended_turn(store, pm)
    await store.update(
        impl.delegation_id,
        review_choice=False,
        review_choice_reason="human will review it herself",
    )

    await chat.review_entered(impl, store)

    assert runner.submits == []
    assert chat._review_backstop_claims == set()


@pytest.mark.asyncio
async def test_review_choice_true_still_gets_a_reviewer(tmp_path: Path):
    """None and True both mean 'a reviewer may start' — an explicit ask
    changes nothing about the backstop."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_turn(store, pm)
    await store.update(
        impl.delegation_id,
        review_choice=True,
        review_choice_reason="security-sensitive area",
    )

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert len(runner.submits) == 1
    assert runner.submits[0]["agent"] == "reviewer"


@pytest.mark.asyncio
async def test_backstop_skips_a_stopped_turn(tmp_path: Path):
    """B2 dogfood run 2026-11-23: a Stop that raced the turn's own
    failure routed through the Stop-race gate, which RETURNS the
    stopped bubble, so the turn reached the normal-completion
    backstop and spawned a reviewer 196 ms after the stop. That
    reviewer belonged to no live turn: nothing could cancel it, and
    it later held the shared reviewer conversation so the next
    turn's reviewer died on engine turn_active. A stopped turn
    spawns nothing."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, _impl = await _seed_turn(store, pm)
    # What every Stop path records before the turn task returns.
    chat._cancel_results[chat_rec.delegation_id] = {"id": "stopped"}

    await chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id)

    assert runner.submits == []


class _DeferringRuntime:
    """Stub runtime simulating an orchestrator turn that defers work.

    Seeds a review-status child (with review_request) parented to
    the turn's own delegation, then returns text — the synthesis
    path a real dispatch-then-synthesize turn takes.
    """

    def __init__(self, store) -> None:
        self._store = store

    async def run(self, **kwargs):
        delegation = kwargs["delegation"]
        impl = Delegation(
            agent="backend", task="build it", project_name="demo",
            parent_task_id=delegation.delegation_id, status="review",
            depth=1, chain_root_id=delegation.delegation_id,
        )
        impl.review_request = _review_request()
        await self._store.add(impl)
        return "done, two slices in review"


@pytest.mark.asyncio
async def test_completed_turn_triggers_backstop_end_to_end(tmp_path: Path):
    """The owner-runner wiring: a normally completing turn runs the
    backstop before returning, so reviewer coverage exists without
    any model follow-up."""
    from sweave.chat.loop import ChatLoop

    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=_DeferringRuntime(store),
        specialist_factory=lambda name, project=None: None,
        project_dir_resolver=lambda name: tmp_path,
        delegation_stores=stores,
        event_bus=None,
        turn_timeout=30.0,
        job_runner=runner,
    )
    session = pm.create_session("demo", session_name="s-e2e")
    result = await asyncio.wait_for(
        chat.run_turn(session_id=session.id, user_content="go?"),
        timeout=60,
    )
    assert "two slices" in result["content"]
    assert len(runner.submits) == 1
    sub = runner.submits[0]
    assert sub["agent"] == "reviewer"
    impl = next(r for r in store.list()
                if r.agent == "backend" and r.status == "review")
    assert sub["parent_task_id"] == impl.delegation_id


# -- Children that settle after their turn ended (slash-commands run 1) --
#
# Run 1 (2026-11-24): the orchestrator dispatched and ended its turn
# while the children ran. The turn-end backstop found nothing in
# ``review`` yet and nothing looked again when the children settled, so
# no reviewer ran. JobRunner now calls ChatLoop.review_entered on every
# entry into ``review``.


async def _seed_ended_turn(store, pm, turn_status: str = "done"):
    session, chat_rec, impl = await _seed_turn(store, pm)
    await store.update(chat_rec.delegation_id, status=turn_status,
                       parent_session_id=session.id)
    return session, chat_rec, impl


@pytest.mark.asyncio
async def test_child_settling_after_its_turn_ended_gets_a_reviewer(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, _chat_rec, impl = await _seed_ended_turn(store, pm)

    await chat.review_entered(impl, store)

    assert len(runner.submits) == 1
    sub = runner.submits[0]
    assert sub["agent"] == "reviewer"
    assert sub["parent_task_id"] == impl.delegation_id
    assert sub["parent_session_id"] == session.id
    assert sub["reason"].startswith("review backstop for")


@pytest.mark.asyncio
async def test_child_settling_while_its_turn_runs_waits_for_the_turn_end(tmp_path: Path):
    """A live turn keeps its chance to dispatch a reviewer itself; the
    turn-end backstop covers what it does not."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    _session, _chat_rec, impl = await _seed_turn(store, pm)  # turn running

    await chat.review_entered(impl, store)

    assert runner.submits == []


@pytest.mark.asyncio
async def test_child_of_a_failed_turn_gets_no_late_reviewer(tmp_path: Path):
    """The turn-end rule: a turn that failed or was stopped spawns
    nothing, late or not."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    _session, _chat_rec, impl = await _seed_ended_turn(store, pm, "failed")

    await chat.review_entered(impl, store)

    assert runner.submits == []


@pytest.mark.asyncio
async def test_grandchild_entering_review_is_out_of_scope(tmp_path: Path):
    """Only direct children of a chat turn are backstopped (as at turn
    end); a reviewer's own review entry never spawns a reviewer."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _StubRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    _session, _chat_rec, impl = await _seed_ended_turn(store, pm)
    nested = Delegation(agent="backend", task="sub-part", project_name="demo",
                        parent_task_id=impl.delegation_id, status="review",
                        depth=2, chain_root_id=impl.chain_root_id)
    nested.review_request = _review_request()
    await store.add(nested)

    await chat.review_entered(nested, store)

    assert runner.submits == []


class _SlowRunner(_StubRunner):
    """Yields inside submit, so two triggers can overlap."""

    async def submit(self, **kwargs):
        await asyncio.sleep(0.05)
        return await super().submit(**kwargs)


@pytest.mark.asyncio
async def test_turn_end_and_child_settle_together_spawn_one_reviewer(tmp_path: Path):
    """The turn finishes while its child settles: both triggers see the
    same uncovered child. The claim makes it one reviewer, not two."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _SlowRunner(store, _manager())
    chat = _chat_loop(pm, stores, runner, tmp_path)
    session, chat_rec, impl = await _seed_ended_turn(store, pm)

    await asyncio.gather(
        chat._backstop_uncovered_reviews(session.id, chat_rec.delegation_id),
        chat.review_entered(impl, store),
    )

    assert len(runner.submits) == 1
    assert chat._review_backstop_claims == set()


@pytest.mark.asyncio
async def test_runner_calls_the_hook_on_review_entry_only(tmp_path: Path):
    """JobRunner._transition fires ``review_entered`` for ``review`` and
    for nothing else; a raising hook never fails the transition."""
    from types import SimpleNamespace

    from sweave.runtime.job_runner import JobRunner
    from sweave.runtime.trace_log import TraceLog

    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = JobRunner(
        delegate_tool=SimpleNamespace(),  # type: ignore[arg-type]
        delegation_stores=stores,
        specialist_runtime=None,
        turn_timeout=1.0,
    )
    seen: list[tuple[str, Any]] = []

    async def hook(delegation, hook_store):
        seen.append((delegation.delegation_id, hook_store))
        raise RuntimeError("a broken hook")

    runner.review_entered = hook
    d = Delegation(agent="backend", task="t", project_name="demo", status="running")
    await store.add(d)
    trace = TraceLog(d.delegation_id, base_dir=tmp_path / "traces")

    await runner._transition(d, store, trace, "running")
    assert seen == []
    await runner._transition(d, store, trace, "review")
    assert seen == [(d.delegation_id, store)]
    assert store.get(d.delegation_id).status == "review"
