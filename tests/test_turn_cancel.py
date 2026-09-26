"""User-stop (Stop button) tests: whole-subtree cancel.

Covers the 2026-09-14 incident (a wedged orchestrator turn with no
stop path — the only exit was killing the server, which lost the
turn): the running turn, its live children, and their engine
sessions are all stopped, and the partial reply persists as a
``cancelled`` bubble instead of a hole in the thread.

* idle cancel raises ``ValueError`` (the router maps it to 404);
* a running chat turn cancels end-to-end: subtree records land
  failed with the canonical cancel error, the bubble carries the
  streamed partial + ``cancelled`` metadata, the orchestrator
  binding rotates, pending escalations resolve as skipped, and the
  engine abort is attempted for live ``eng_*`` sessions;
* ``JobRunner.cancel_subtree``: unknown/terminal roots are no-ops,
  live parent+children cancel, ``review`` children are untouched;
* harness abort vocabulary: default ``False``, non-engine ids never
  touch the wire.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from sweave.runtime.delegation_store import (
    CANCELLED_BY_USER_ERROR,
    Delegation,
    PerProjectDelegationStores,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _project_manager(tmp_path: Path):
    from sweave.projects import ProjectManager

    pm = ProjectManager(base_path=tmp_path / "sweave-home")
    pm.create_project("demo", path=tmp_path)
    return pm


def _stub_runtime():
    """SpecialistRuntime double: streams one partial, then hangs."""

    class _StubRuntime:
        async def run(self, **kwargs):
            on_chunk = kwargs.get("on_chunk")
            if on_chunk is not None:
                on_chunk("partial reply so far")
                await asyncio.sleep(0.4)
            await asyncio.Event().wait()
            return "never"

    return _StubRuntime()


def _stub_job_runner(stores, project_dir: Path):
    from sweave.runtime.job_runner import JobRunner

    return JobRunner(
        delegate_tool=None,  # type: ignore[arg-type]
        delegation_stores=stores,
        project_dir_resolver=lambda name: project_dir,
        traces_dir=project_dir / "traces",
        turn_timeout=10.0,
    )


def _stub_escalation_store(calls: list):
    class _StubEscalations:
        async def skip(self, *, delegation_id: str):
            calls.append(delegation_id)
            return {"delegation_id": delegation_id, "status": "skipped"}

    return _StubEscalations()


def _chat_loop(pm, stores, runtime, project_dir: Path, **kw):
    from sweave.chat.loop import ChatLoop

    return ChatLoop(
        project_manager=pm,
        specialist_runtime=runtime,
        specialist_factory=lambda name, project=None: None,
        project_dir_resolver=lambda name: project_dir,
        delegation_stores=stores,
        event_bus=None,
        turn_timeout=60.0,
        **kw,
    )


async def _wait_for_chat_delegation(store, timeout: float = 10.0):
    start = asyncio.get_running_loop().time()
    while True:
        for rec in store.list():
            if rec.kind == "chat" and rec.status == "running":
                return rec
        assert asyncio.get_running_loop().time() - start < timeout, "chat delegation never appeared"
        await asyncio.sleep(0.05)


# ---------------------------------------------------------------------------
# Idle cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_idle_raises_value_error(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    chat = _chat_loop(pm, stores, _stub_runtime(), tmp_path)
    session = pm.create_session("demo", session_name="s1")
    with pytest.raises(ValueError, match="No active turn"):
        await chat.cancel_turn(session_id=session.id)


# ---------------------------------------------------------------------------
# Full running-turn cancel
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_running_turn_stops_subtree_and_keeps_partial(tmp_path: Path, monkeypatch):
    from sweave.engine.protocol import ENGINE_HARNESS_NAME
    from sweave.harness.base import harness_registry

    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _stub_job_runner(stores, tmp_path)
    skips: list = []
    chat = _chat_loop(
        pm, stores, _stub_runtime(), tmp_path,
        job_runner=runner,
        escalation_store=_stub_escalation_store(skips),
    )
    session = pm.create_session("demo", session_name="s1")
    session.orchestrator_session_id = "eng_old_binding"
    pm.save_session(session)

    aborted: list = []

    class _FakeEngineHarness:
        name = ENGINE_HARNESS_NAME

        async def abort_turn(self, session_id: str) -> bool:
            aborted.append(session_id)
            return True

    monkeypatch.setitem(
        harness_registry._harnesses, ENGINE_HARNESS_NAME, _FakeEngineHarness()
    )

    turn_task = asyncio.create_task(
        chat.run_turn(session_id=session.id, user_content="is that true?")
    )
    chat_rec = await _wait_for_chat_delegation(store)
    await store.update(chat_rec.delegation_id, engine_session_id="eng_parent_1")
    # Wait for the stub's partial to reach the live snapshot (what a
    # user stopping mid-stream would see).
    start = asyncio.get_running_loop().time()
    while True:
        snap = chat.active_turn_snapshot(session.id)
        if snap is not None and snap.get("stream_text"):
            break
        assert asyncio.get_running_loop().time() - start < 10.0, "partial never streamed"
        await asyncio.sleep(0.05)
    # One live blocking child with its own engine session + driving task.
    child = Delegation(
        agent="coder", task="read the files", project_name="demo",
        parent_task_id=chat_rec.delegation_id, status="running",
        blocking=True, engine_session_id="eng_child_1",
    )
    await store.add(child)
    child_task = asyncio.create_task(asyncio.sleep(60.0))
    runner._tasks[child.delegation_id] = child_task

    bubble = await chat.cancel_turn(session_id=session.id)
    with pytest.raises(asyncio.CancelledError):
        await turn_task

    # The stopped bubble: partial kept, flagged, final.
    assert bubble["metadata"]["delegation_id"] == chat_rec.delegation_id
    assert bubble["metadata"]["cancelled"] is True
    assert bubble["metadata"]["turn_final"] is True
    assert "partial reply so far" in bubble["content"]
    assert "stopped by user" in bubble["content"]

    # Thread shows user + stopped assistant (no hole).
    session = pm.get_session(session.id)
    assert session is not None
    roles = [m.role for m in session.messages]
    assert roles == ["user", "assistant"]
    assert session.messages[1].metadata.get("cancelled") is True

    # Records: parent + child failed with the canonical error.
    parent_rec = store.get(chat_rec.delegation_id)
    assert parent_rec is not None and parent_rec.status == "failed"
    assert parent_rec.error == CANCELLED_BY_USER_ERROR
    assert "partial reply so far" in (parent_rec.output or "")
    child_rec = store.get(child.delegation_id)
    assert child_rec is not None and child_rec.status == "failed"
    assert child_rec.error == CANCELLED_BY_USER_ERROR

    # Child task actually stopped.
    assert child_task.done()

    # Binding KEPT (no-rotation invariant): the kill above owns
    # stopping the work; the next turn continues the same session.
    assert pm.get_session(session.id) is not None
    assert pm.get_session(session.id).orchestrator_session_id == "eng_old_binding"  # type: ignore[union-attr]

    # Pending questions resolved as skipped (parent + child).
    assert chat_rec.delegation_id in skips
    assert child.delegation_id in skips

    # Engine abort attempted for both live sessions.
    assert "eng_parent_1" in aborted
    assert "eng_child_1" in aborted

    # Turn registry fully released (a fresh turn may start).
    assert chat.active_turn_snapshot(session.id) is None
    assert session.id not in chat._turn_tasks


# ---------------------------------------------------------------------------
# JobRunner.cancel_subtree
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancel_subtree_unknown_and_terminal_are_noops(tmp_path: Path):
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _stub_job_runner(stores, tmp_path)
    assert await runner.cancel_subtree("nope") == []
    done = Delegation(agent="a", task="t", project_name="demo", status="done")
    await store.add(done)
    assert await runner.cancel_subtree(done.delegation_id) == []


@pytest.mark.asyncio
async def test_cancel_subtree_stops_live_leaves_review(tmp_path: Path):
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runner = _stub_job_runner(stores, tmp_path)

    parent = Delegation(agent="orchestrator", task="q", project_name="demo", status="running")
    await store.add(parent)
    live_child = Delegation(
        agent="coder", task="work", project_name="demo",
        parent_task_id=parent.delegation_id, status="running",
    )
    await store.add(live_child)
    queued_child = Delegation(
        agent="planner", task="plan", project_name="demo",
        parent_task_id=parent.delegation_id, status="queued",
    )
    await store.add(queued_child)
    review_child = Delegation(
        agent="reviewer", task="look", project_name="demo",
        parent_task_id=parent.delegation_id, status="review",
    )
    await store.add(review_child)

    live_task = asyncio.create_task(asyncio.sleep(60.0))
    runner._tasks[live_child.delegation_id] = live_task

    cancelled = await runner.cancel_subtree(parent.delegation_id)
    assert cancelled[0] == parent.delegation_id
    assert set(cancelled) == {
        parent.delegation_id, live_child.delegation_id, queued_child.delegation_id
    }
    for did in cancelled:
        rec = store.get(did)
        assert rec is not None and rec.status == "failed"
        assert rec.error == CANCELLED_BY_USER_ERROR
    # Review is promotion state, not in-flight work: untouched.
    review_rec = store.get(review_child.delegation_id)
    assert review_rec is not None and review_rec.status == "review"
    assert live_task.done()


# ---------------------------------------------------------------------------
# Harness abort vocabulary
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_harness_abort_default_is_false():
    from sweave.harness.base import AgentProcess, AgentSpec, Harness  # noqa: F401

    class _Bare(Harness):
        name = "bare"

        async def spawn(self, spec):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        async def attach(self, session_id, spec):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        def get_default_tools(self):  # type: ignore[no-untyped-def]
            return []

        async def health_check(self) -> bool:
            return True

    assert await _Bare().abort_turn("eng_whatever") is False


@pytest.mark.asyncio
async def test_abort_engine_session_ignores_non_engine_ids():
    from sweave.harness.engine import abort_engine_session

    assert await abort_engine_session(None) is False
    assert await abort_engine_session("") is False
    assert await abort_engine_session("ses_abc123") is False


@pytest.mark.asyncio
async def test_abort_engine_session_routes_to_harness(monkeypatch):
    from sweave.engine.protocol import ENGINE_HARNESS_NAME
    from sweave.harness.base import harness_registry
    from sweave.harness.engine import abort_engine_session

    seen: list = []

    class _FakeEngineHarness:
        name = ENGINE_HARNESS_NAME

        async def abort_turn(self, session_id: str) -> bool:
            seen.append(session_id)
            return True

    monkeypatch.setitem(
        harness_registry._harnesses, ENGINE_HARNESS_NAME, _FakeEngineHarness()
    )
    assert await abort_engine_session("eng_live_1") is True
    assert seen == ["eng_live_1"]


# ---------------------------------------------------------------------------
# API surface
# ---------------------------------------------------------------------------


def test_api_cancel_idle_turn_is_404(monkeypatch, tmp_path):
    """POST .../turn/cancel with no live turn answers 404 (lifespan app)."""
    from pathlib import Path as PathCls

    from fastapi.testclient import TestClient

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    from sweave.web import state as state_mod

    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_agents(cls, config_manager):  # type: ignore[no-untyped-def]
        state = original_build.__func__(cls, config_manager)  # type: ignore[attr-defined]
        state.dynamic_agents_path = tmp_path / "agents.yaml"
        from sweave.tools import DelegationResult

        class _StubDelegateTool:
            async def execute(self, agent, task, model=None, task_id=None):
                return DelegationResult(
                    success=False, agent=agent, task_id=task_id or "stub",
                    output="", error="stubbed in test",
                )

        state.delegate_tool = _StubDelegateTool()
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_agents)
    from sweave.web.server import app

    with TestClient(app) as c:
        r = c.post("/api/sessions/NOPE/turn/cancel", json={})
        assert r.status_code == 404


# ---------------------------------------------------------------------------
# Stop-race fixes (incident 2026-09-17)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_abort_failure_under_cancel_routes_to_stopped_bubble(tmp_path: Path):
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    ref: dict = {}

    class _AbortRaceRuntime:
        async def run(self, **kwargs):
            ref["chat"]._cancel_requested.add(
                kwargs["delegation"].delegation_id
            )
            return "[chat error: engine_failed_before_work: provider_error: user-abort]"

    chat = _chat_loop(pm, stores, _AbortRaceRuntime(), tmp_path)
    ref["chat"] = chat
    session = pm.create_session("demo", session_name="s-race")

    bubble = await chat.run_turn(session_id=session.id, user_content="go?")

    assert bubble["metadata"]["cancelled"] is True
    assert bubble["metadata"]["turn_final"] is True
    assert "stopped by user" in bubble["content"]
    assert "user-abort" not in bubble["content"]
    session = pm.get_session(session.id)
    assert session is not None
    assert [m.role for m in session.messages] == ["user", "assistant"]
    recs = [r for r in store.list() if r.kind == "chat"]
    assert len(recs) == 1 and recs[0].status == "failed"
    assert recs[0].error == CANCELLED_BY_USER_ERROR


@pytest.mark.asyncio
async def test_cancel_returns_settled_bubble_instead_of_500(tmp_path: Path):
    """The turn settled between the active check and the handshake:
    cancel returns its bubble (no RuntimeError)."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    chat = _chat_loop(pm, stores, _stub_runtime(), tmp_path)
    session = pm.create_session("demo", session_name="s-settled")
    session.add_message(role="user", content="q")

    did = "chat-settled-1"
    session.add_message(
        role="assistant",
        content="already replied",
        agent="orchestrator",
        metadata={"delegation_id": did, "turn_final": True},
    )
    pm.save_messages(session)
    await store.add(
        Delegation(
            agent="orchestrator", task="q", project_name="demo",
            status="failed", error="boom",
        )
    )
    rec = next(r for r in store.list() if r.status == "failed")
    did = rec.delegation_id
    # Re-point the bubble at the real delegation id.
    session.messages[-1].metadata["delegation_id"] = did
    pm.save_messages(session)

    async def _done():
        return None

    task = asyncio.ensure_future(_done())
    await task
    chat._turn_tasks[session.id] = task
    chat._register_active_turn(session.id, did)

    bubble = await chat.cancel_turn(session_id=session.id)
    assert bubble["content"] == "already replied"


@pytest.mark.asyncio
async def test_cancel_with_no_bubble_still_raises(tmp_path: Path):
    """The loud path is preserved when nothing was persisted."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    chat = _chat_loop(pm, stores, _stub_runtime(), tmp_path)
    session = pm.create_session("demo", session_name="s-empty")
    session.add_message(role="user", content="q")
    pm.save_messages(session)
    await store.add(
        Delegation(
            agent="orchestrator", task="q", project_name="demo",
            status="failed", error="boom",
        )
    )
    rec = next(r for r in store.list() if r.status == "failed")

    async def _done():
        return None

    task = asyncio.ensure_future(_done())
    await task
    chat._turn_tasks[session.id] = task
    chat._register_active_turn(session.id, rec.delegation_id)

    with pytest.raises(RuntimeError, match="stopped bubble was not persisted"):
        await chat.cancel_turn(session_id=session.id)
    # A Stop that never completed must not leave its flag behind: the
    # turn keeps running and has to report its own failures honestly.
    assert rec.delegation_id not in chat._cancel_requested


# ---------------------------------------------------------------------------
# Stop vs the subtree's own engine abort (incident 2026-09-25)
# ---------------------------------------------------------------------------


class _AbortingRuntime:
    """A turn whose provider call dies when the abort is delivered.

    Models the live sidecar: the abort is delivered first (so ``/run``
    unwinds with ``provider_error: user-abort``), and only THEN does
    the abort POST answer non-200 because the turn is no longer live
    -- the ``abort_failed:sidecar_rejected`` the harness reports.
    """

    def __init__(self) -> None:
        self.live = asyncio.Event()

    async def run(self, **kwargs):
        on_chunk = kwargs.get("on_chunk")
        if on_chunk is not None:
            on_chunk("thinking out loud")
        # Park until the abort lands, exactly like a provider call in
        # flight when the user hits Stop.
        await self.live.wait()
        return (
            "[chat error: engine_failed_before_work: "
            "provider_error: user-abort]"
        )

    async def abort_live_turn(self, **kwargs):
        self.live.set()
        return "abort_failed:sidecar_rejected"


class _RootAbortingJobRunner:
    """Stands in for the JobRunner's engine abort of the ROOT record.

    ``JobRunner.cancel_subtree`` aborts the engine session of every
    record in the subtree -- including the root chat turn. That abort
    is what actually ends a live provider call, and it happens before
    ChatLoop reaches its own ``_kill_parent_turn``.
    """

    def __init__(self, runtime: _AbortingRuntime) -> None:
        self.runtime = runtime
        self.turn_task: asyncio.Task | None = None

    async def cancel_subtree(self, root_delegation_id: str) -> list[str]:
        await self.runtime.abort_live_turn()
        # The live abort is a real round trip to the sidecar, so the
        # provider call dies and the turn body runs to completion
        # WHILE this await is still open.
        if self.turn_task is not None:
            try:
                await asyncio.wait_for(
                    asyncio.gather(self.turn_task, return_exceptions=True),
                    timeout=5.0,
                )
            except asyncio.TimeoutError:
                pass
        return []


@pytest.mark.asyncio
async def test_stop_routed_by_subtree_abort_persists_cancelled_bubble(tmp_path: Path):
    """A Stop must win even when the subtree abort kills the turn first.

    Live gate 2026-09-25 (``chat-ab256c21e97b``): the Stop landed
    inside the first seconds of provider work and persisted
    ``[chat error: engine_failed_before_work: provider_error:
    user-abort]`` instead of the stopped bubble. Every routing gate
    missed because the cancel flag was set after the subtree abort had
    already killed the turn -- no data loss and no hole in the thread,
    but the wrong bubble.
    """
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    runtime = _AbortingRuntime()
    runner = _RootAbortingJobRunner(runtime)
    chat = _chat_loop(pm, stores, runtime, tmp_path, job_runner=runner)
    session = pm.create_session("demo", session_name="s-abort-race")

    turn = asyncio.ensure_future(
        chat.run_turn(session_id=session.id, user_content="count to 200")
    )
    runner.turn_task = turn
    for _ in range(200):
        if chat._turn_tasks.get(session.id) is not None:
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)

    bubble = await chat.cancel_turn(session_id=session.id)
    await asyncio.gather(turn, return_exceptions=True)

    assert bubble["metadata"].get("cancelled") is True, bubble["content"]
    assert "stopped by user" in bubble["content"]
    assert "user-abort" not in bubble["content"]
    session = pm.get_session(session.id)
    assert [m.role for m in session.messages] == ["user", "assistant"]
    recs = [r for r in store.list() if r.kind == "chat"]
    assert len(recs) == 1 and recs[0].status == "failed"
    assert recs[0].error == CANCELLED_BY_USER_ERROR
    # Single writer: the flag is consumed exactly once.
    assert chat._cancel_requested == set()


# ---------------------------------------------------------------------------
# Session state machine (Step 1): a Stop is a mutating command
# ---------------------------------------------------------------------------


async def _seeded_settled_turn(pm, chat, session_name: str):
    """A turn that already persisted its bubble, still registered live.

    The 2026-09-17 settle race seam: the turn task is done, the active
    turn is registered, and the latest assistant message belongs to it
    (so the cancel handshake returns that bubble).
    """
    project = pm.get_project("demo")
    assert project is not None
    store = await chat.delegation_stores.for_project(project.path)
    session = pm.create_session("demo", session_name=session_name)
    session.add_message(role="user", content="q")
    await store.add(
        Delegation(
            agent="orchestrator", task="q", project_name="demo",
            status="failed", error="boom",
        )
    )
    rec = next(r for r in store.list() if r.status == "failed")
    session.add_message(
        role="assistant",
        content="already replied",
        agent="orchestrator",
        metadata={"delegation_id": rec.delegation_id, "turn_final": True},
    )
    pm.save_messages(session)

    async def _done():
        return None

    task = asyncio.ensure_future(_done())
    await task
    chat._turn_tasks[session.id] = task
    chat._register_active_turn(session.id, rec.delegation_id)
    return session


@pytest.mark.asyncio
async def test_cancel_is_idempotent_by_operation_id(tmp_path: Path):
    """A double tap replays the recorded bubble: one revision bump, no
    second kill, and the same stopped bubble back to the client."""
    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    chat = _chat_loop(pm, stores, _stub_runtime(), tmp_path)
    session = await _seeded_settled_turn(pm, chat, "s-dup")

    first = await chat.cancel_turn(
        session_id=session.id, operation_id="cancel-1", expected_revision=0,
    )
    assert first["content"] == "already replied"
    meta = pm.get_session(session.id)
    assert meta.revision == 1
    assert meta.operation_receipts["cancel-1"]["status"] == "completed"
    assert meta.operation_receipts["cancel-1"]["result_id"] == first["id"]

    # Same operation id again (double tap / retried POST): the receipt
    # replays the recorded bubble instead of killing twice.
    second = await chat.cancel_turn(
        session_id=session.id, operation_id="cancel-1", expected_revision=0,
    )
    assert second == first
    assert pm.get_session(session.id).revision == 1


@pytest.mark.asyncio
async def test_cancel_rejects_a_stale_revision_then_retries_without_one(
    tmp_path: Path, monkeypatch
):
    """A stale Stop is a conflict that changes nothing; the same
    operation then succeeds without a revision (the UI's bounded
    refetch-retry, which is safe because a Stop destroys no state)."""
    from sweave.engine.protocol import ENGINE_HARNESS_NAME
    from sweave.harness.base import harness_registry
    from sweave.projects import SessionRevisionConflict

    class _FakeEngineHarness:
        name = ENGINE_HARNESS_NAME

        async def abort_turn(self, session_id: str) -> bool:
            return True

    monkeypatch.setitem(
        harness_registry._harnesses, ENGINE_HARNESS_NAME, _FakeEngineHarness()
    )

    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    store = await stores.for_project(tmp_path)
    chat = _chat_loop(pm, stores, _stub_runtime(), tmp_path)
    session = pm.create_session("demo", session_name="s-stale")

    turn_task = asyncio.create_task(
        chat.run_turn(session_id=session.id, user_content="keep going")
    )
    chat_rec = await _wait_for_chat_delegation(store)
    start = asyncio.get_running_loop().time()
    while True:
        snap = chat.active_turn_snapshot(session.id)
        if snap is not None and snap.get("stream_text"):
            break
        assert asyncio.get_running_loop().time() - start < 10.0, "turn never started"
        await asyncio.sleep(0.05)

    before = pm.get_session(session.id).revision
    with pytest.raises(SessionRevisionConflict):
        await chat.cancel_turn(
            session_id=session.id,
            operation_id="cancel-1",
            expected_revision=before + 5,
        )
    # The conflict is inert: no bump, no receipt, the turn still lives.
    assert pm.get_session(session.id).revision == before
    assert "cancel-1" not in pm.get_session(session.id).operation_receipts
    assert chat.active_turn_snapshot(session.id) is not None
    assert store.get(chat_rec.delegation_id).status == "running"

    bubble = await chat.cancel_turn(
        session_id=session.id, operation_id="cancel-1",
    )
    with pytest.raises(asyncio.CancelledError):
        await turn_task
    assert bubble["metadata"]["cancelled"] is True
    assert pm.get_session(session.id).revision == before + 1


@pytest.mark.asyncio
async def test_cancel_receipt_survives_a_reload(tmp_path: Path):
    """The recorded Stop is durable: a duplicate after a restart still
    replays the bubble instead of killing again."""
    from sweave.projects import ProjectManager

    pm = _project_manager(tmp_path)
    stores = PerProjectDelegationStores()
    chat = _chat_loop(pm, stores, _stub_runtime(), tmp_path)
    session = await _seeded_settled_turn(pm, chat, "s-restart")

    first = await chat.cancel_turn(
        session_id=session.id, operation_id="cancel-restart",
    )
    reloaded = ProjectManager(base_path=tmp_path / "sweave-home")
    reloaded.load()
    receipt = reloaded.get_session_meta(session.id).operation_receipts["cancel-restart"]
    assert receipt["status"] == "completed"
    assert receipt["result_id"] == first["id"]

    replay = await chat.cancel_turn(
        session_id=session.id, operation_id="cancel-restart",
    )
    assert replay == first
    assert pm.get_session(session.id).revision == 1


# ---------------------------------------------------------------------------
# API surface: the cancel route carries the operation protocol
# ---------------------------------------------------------------------------


def test_cancel_route_forwards_operation_and_maps_revision_conflict():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from fastapi import HTTPException

    from sweave.projects import SessionRevisionConflict
    from sweave.web.routers.projects import CancelTurnRequest, api_cancel_session_turn

    bubble = {"id": "a1", "content": "stopped"}
    loop = SimpleNamespace(cancel_turn=AsyncMock(return_value=bubble))
    state = SimpleNamespace(chat_loop=loop)

    result = asyncio.run(
        api_cancel_session_turn(
            "s1",
            CancelTurnRequest(operation_id="cancel-1", expected_revision=3),
            state,
        )
    )
    assert result == {"success": True, "assistant": bubble}
    loop.cancel_turn.assert_awaited_once_with(
        session_id="s1", operation_id="cancel-1", expected_revision=3,
    )

    # Legacy client: no body at all still works (both fields optional).
    loop.cancel_turn.reset_mock()
    asyncio.run(api_cancel_session_turn("s1", None, state))
    loop.cancel_turn.assert_awaited_once_with(session_id="s1")

    # A stale revision answers 409 with a machine-readable shape the UI
    # keys its bounded retry on (revision_conflict, not turn_active).
    loop.cancel_turn.side_effect = SessionRevisionConflict(3, 5)
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            api_cancel_session_turn(
                "s1", CancelTurnRequest(operation_id="cancel-2"), state,
            )
        )
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["error"] == "revision_conflict"
    assert excinfo.value.detail["expected"] == 3
    assert excinfo.value.detail["current"] == 5

