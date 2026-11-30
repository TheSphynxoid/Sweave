"""Staged-rollback apply cursor: crash-resumable multi-worktree undo
(SESSION_LIFECYCLE_PLAN Step 4, rulings 20-23).

A staged rollback touches N worktrees plus the conversation tail, so it
is a transaction with a write-ahead log: the plan is durable BEFORE the
first mutation, a cursor advances after each worktree, and a resume
finishes what a dead process started. Without it a crash mid-apply left
trees half-rolled-back with nothing on disk saying a rollback was in
flight, and the operation receipt stuck at "accepted" -- which a client
retry read as a turn that was still running.

These tests drive real git worktrees and a real ``ProjectManager`` (the
ledger's own suite owns capture/restore mechanics; this file owns the
transaction):

* a crash between two worktrees leaves ``applying`` + a cursor at 1, and
  a FRESH ChatLoop finishes the transaction;
* replay is idempotent -- a second resume mutates nothing;
* a worktree that drifted during the crash window is refused, the edit
  survives, and the transaction stays ``applying`` (never repaired);
* a client's retry of the same ``operation_id`` gets the finished
  transaction instead of a phantom live turn;
* the boot sweep finishes a transaction nobody retried;
* a crash during the commit-on-next-message replays the engine cut (a
  pointer set, so idempotent) and clears the staged state;
* the recovery/conflict events land in the session's own trace file.

Every test runs over BOTH worktree backends (change-log 3b.3): the copy store
and the change log, selected by the project's phase switch
(``tests/undo_backends.py``).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from sweave.chat.loop import (
    ChatLoop,
    StaleOperationError,
    TurnActiveError,
    UndoConflict,
)
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.specialist_store import Specialist
from sweave.runtime.trace_log import read_trace
from sweave.workspace.changes import ChangeLogBackend
from sweave.workspace.snapshots import WorktreeSnapshotStore
from tests.undo_backends import (
    BACKENDS,
    DualCapture,
    forbid_copy_store,
    select_backend,
)

# Which backend this test runs on; set by the autouse fixture below so the
# shared fixture builder needs no extra argument.
_BACKEND = {"kind": "snapshot"}


@pytest.fixture(params=BACKENDS, autouse=True)
def backend(request: Any, monkeypatch: Any) -> str:
    _BACKEND["kind"] = request.param
    if request.param == "log":
        forbid_copy_store(monkeypatch)
    yield request.param
    _BACKEND["kind"] = "snapshot"


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    )
    return result.stdout


class _Runtime:
    """A Direct-mode runtime stub that edits + commits in its worktree."""

    def __init__(self) -> None:
        self.calls = 0
        self.rewrites: list[dict[str, Any]] = []
        self.revert_result = "reverted"

    async def run(self, **kwargs: Any) -> str:
        self.calls += 1
        worktree = Path(kwargs["worktree_path"])
        (worktree / "state.txt").write_text(
            f"changed-{self.calls}\n", encoding="utf-8"
        )
        _git(worktree, "add", "state.txt")
        _git(worktree, "commit", "-m", f"turn-{self.calls}")
        return "ok"

    async def rewrite_history_before(self, **kwargs: Any) -> str:
        self.rewrites.append(kwargs)
        return self.revert_result


class _ExplodingStore:
    """Mixin: the Nth worktree apply dies the way a killed process would.

    The failure is raised from whichever apply the pair needs (a restore
    or a removal) AFTER the earlier pairs have really been applied, so
    the on-disk state is exactly what a crash between the apply and the
    cursor write leaves behind.
    """

    fail_on: int = 0
    seen: int = 0

    def _maybe_die(self: Any) -> None:
        _ExplodingStore.seen += 1
        if _ExplodingStore.fail_on and _ExplodingStore.seen == _ExplodingStore.fail_on:
            raise KeyboardInterrupt("process died mid-apply")

    def arestore(store: Any, *args: Any, **kwargs: Any) -> Any:
        _ExplodingStore._maybe_die(None)
        return _real_arestore(store, *args, **kwargs)

    def aremove(store: Any, *args: Any, **kwargs: Any) -> Any:
        _ExplodingStore._maybe_die(None)
        return _real_aremove(store, *args, **kwargs)

    def log_restore(backend: Any, *args: Any, **kwargs: Any) -> Any:
        _ExplodingStore._maybe_die(None)
        return _real_log_restore(backend, *args, **kwargs)

    def log_remove(backend: Any, *args: Any, **kwargs: Any) -> Any:
        _ExplodingStore._maybe_die(None)
        return _real_log_remove(backend, *args, **kwargs)


_real_arestore = WorktreeSnapshotStore.arestore
_real_aremove = WorktreeSnapshotStore.aremove
_real_log_restore = ChangeLogBackend.restore
_real_log_remove = ChangeLogBackend.remove


def _crash_on_apply(monkeypatch: Any, nth: int) -> None:
    _ExplodingStore.fail_on = nth
    _ExplodingStore.seen = 0
    monkeypatch.setattr(WorktreeSnapshotStore, "arestore", _ExplodingStore.arestore)
    monkeypatch.setattr(WorktreeSnapshotStore, "aremove", _ExplodingStore.aremove)
    monkeypatch.setattr(ChangeLogBackend, "restore", _ExplodingStore.log_restore)
    monkeypatch.setattr(ChangeLogBackend, "remove", _ExplodingStore.log_remove)


def _heal_apply(monkeypatch: Any) -> None:
    _ExplodingStore.fail_on = 0
    monkeypatch.setattr(WorktreeSnapshotStore, "arestore", _real_arestore)
    monkeypatch.setattr(WorktreeSnapshotStore, "aremove", _real_aremove)
    monkeypatch.setattr(ChangeLogBackend, "restore", _real_log_restore)
    monkeypatch.setattr(ChangeLogBackend, "remove", _real_log_remove)


def _make_chat(pm: ProjectManager, project: Path, runtime: Any) -> ChatLoop:
    return ChatLoop(
        project_manager=pm,
        specialist_runtime=runtime,
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator",
            scope="project",
            is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=5,
    )


async def _one_turn_with_a_child(tmp_path: Path) -> dict[str, Any]:
    """A Direct turn plus a child worktree the turn created and retired.

    The child is REMOVED after its turn, so undoing the range has to
    remove-and-rewind it: that pair's apply is two effects, not one, and
    a resume that only checks "is the checkout gone" silently drops the
    branch rewind.
    """
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init")
    _git(project, "config", "user.email", "cursor@example.invalid")
    _git(project, "config", "user.name", "Cursor Probe")
    (project / ".gitignore").write_text(".sweave/\n", encoding="utf-8")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-m", "base")
    base = _git(project, "rev-parse", "HEAD").strip()

    direct = tmp_path / "direct"
    child = tmp_path / "child"
    _git(project, "worktree", "add", "-b", "sweave/direct/s", str(direct))
    _git(project, "worktree", "add", "-b", "sweave/child/c", str(child))

    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    select_backend(_BACKEND["kind"], pm, "demo")
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s"
    pm.save_session(session)

    runtime = _Runtime()
    chat = _make_chat(pm, project, runtime)
    await chat.run_turn(
        session_id=session.id,
        user_content="first",
        mode="direct",
        operation_id="send-1",
        expected_revision=0,
    )
    turn_id = pm.get_session(session.id).messages[0].metadata["turn_id"]

    # The child pair, as a delegation would have written it: created in
    # the turn, worked, then retired after settle.
    store = DualCapture(project, pm, "demo")
    store.capture(
        session_id=session.id,
        turn_id=turn_id,
        worktree_path=child,
        phase="before",
        branch="sweave/child/c",
        created=True,
    )
    (child / "state.txt").write_text("child\n", encoding="utf-8")
    _git(child, "add", "state.txt")
    _git(child, "commit", "-m", "child")
    store.capture(
        session_id=session.id,
        turn_id=turn_id,
        worktree_path=child,
        phase="after",
        branch="sweave/child/c",
    )
    _git(project, "worktree", "remove", "--force", str(child))
    return {
        "pm": pm,
        "project": project,
        "direct": direct,
        "child": child,
        "base": base,
        "runtime": runtime,
        "session_id": session.id,
        "target_id": pm.get_session(session.id).messages[0].id,
    }


async def _crashed_undo(
    ctx: dict[str, Any], monkeypatch: Any, operation_id: str, *, nth: int = 2
):
    """Drive an undo that dies on the Nth worktree apply."""
    pm = ctx["pm"]
    _crash_on_apply(monkeypatch, nth)
    chat = _make_chat(pm, ctx["project"], ctx["runtime"])
    with pytest.raises(KeyboardInterrupt):
        await chat.undo_turn(
            session_id=ctx["session_id"],
            message_id=ctx["target_id"],
            operation_id=operation_id,
            expected_revision=pm.get_session(ctx["session_id"]).revision,
        )
    _heal_apply(monkeypatch)
    return chat


@pytest.mark.asyncio
async def test_crash_mid_apply_resumes_forward_from_the_cursor(tmp_path, monkeypatch):
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    direct, child, base = ctx["direct"], ctx["child"], ctx["base"]
    await _crashed_undo(ctx, monkeypatch, "undo-crash")

    # The transaction is durable and says exactly how far it got: the
    # first worktree restored, the second not, nothing staged.
    crashed = pm.get_session(ctx["session_id"])
    state = crashed.undo_state
    assert state["status"] == "applying"
    assert state["direction"] == "undo"
    assert state["cursor"] == 1
    assert state["worktrees"][0]["worktree_path"] == str(direct)
    assert (direct / "state.txt").read_text(encoding="utf-8") == "base\n"
    # The pair the crash never reached has had no effect: the retired
    # checkout is still retired and its branch is still on the turn's
    # commit, not the pre-turn one.
    assert not child.exists()
    assert _git(project, "rev-parse", "refs/heads/sweave/child/c").strip() != base
    # The conversation is untouched: nothing is hidden until the whole
    # transaction has landed.
    assert all(not m.metadata.get("undo_hidden") for m in crashed.messages)
    # The receipt is left in flight, which is what used to read as a
    # phantom running turn.
    assert crashed.operation_receipts["undo-crash"]["status"] == "accepted"

    # A fresh process finishes it.
    fresh = _make_chat(pm, project, ctx["runtime"])
    assert await fresh._resume_session_undo(ctx["session_id"]) == {
        "status": "staged",
        "resumed": True,
        "applied": 1,
    }

    done = pm.get_session(ctx["session_id"])
    assert done.undo_state["status"] == "staged"
    assert done.undo_state["cursor"] == 2
    assert (direct / "state.txt").read_text(encoding="utf-8") == "base\n"
    assert not child.exists()
    # The removal's SECOND effect is not skipped by the resume just
    # because the checkout is already gone.
    assert _git(project, "rev-parse", "refs/heads/sweave/child/c").strip() == base
    assert [
        m for m in done.to_dict()["messages"] if m["role"] == "user"
    ] == []


@pytest.mark.asyncio
async def test_resume_is_idempotent_and_redo_still_replays(tmp_path, monkeypatch):
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    direct, child = ctx["direct"], ctx["child"]
    await _crashed_undo(ctx, monkeypatch, "undo-crash")

    fresh = _make_chat(pm, project, ctx["runtime"])
    await fresh._resume_session_undo(ctx["session_id"])
    # Replaying the recovery changes nothing: every pair is already at
    # its target, so no worktree is touched a second time.
    assert await fresh._resume_session_undo(ctx["session_id"]) is None

    staged = pm.get_session(ctx["session_id"])
    redone = await fresh.redo_turn(
        session_id=ctx["session_id"],
        operation_id="redo-after-recovery",
        expected_revision=staged.revision,
    )
    assert redone["undo_state"] is None
    assert (direct / "state.txt").read_text(encoding="utf-8") == "changed-1\n"
    assert (child / "state.txt").read_text(encoding="utf-8") == "child\n"
    assert any(m.id == ctx["target_id"] for m in pm.get_session(ctx["session_id"]).messages)


@pytest.mark.asyncio
async def test_drift_during_the_crash_window_is_refused_not_repaired(
    tmp_path, monkeypatch
):
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    direct = ctx["direct"]
    # Die on the FIRST apply, so the worktree the resume reaches is one
    # the transaction has not touched yet.
    await _crashed_undo(ctx, monkeypatch, "undo-crash", nth=1)

    # The human edited that worktree in the crash window.
    (direct / "human.txt").write_text("mine\n", encoding="utf-8")
    fresh = _make_chat(pm, project, ctx["runtime"])
    with pytest.raises(UndoConflict):
        await fresh._resume_session_undo(ctx["session_id"])

    wedged = pm.get_session(ctx["session_id"])
    assert wedged.undo_state["status"] == "applying"
    # The edit is never discarded: a guard can refuse, never repair.
    assert (direct / "human.txt").read_text(encoding="utf-8") == "mine\n"
    assert (direct / "state.txt").read_text(encoding="utf-8") == "changed-1\n"
    assert all(not m.metadata.get("undo_hidden") for m in wedged.messages)
    # Skip the first-append build_stamp event (v19) — this test pins
    # the undo recovery events landing in the session's own trace file.
    events = [
        e["event"]
        for e in read_trace(f"undo-{ctx['session_id']}")
        if e["event"] != "build_stamp"
    ]
    assert events == ["undo_recovery_started", "undo_recovery_blocked"]


@pytest.mark.asyncio
async def test_client_retry_of_the_same_operation_id_finishes_the_undo(
    tmp_path, monkeypatch
):
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, _project = ctx["pm"], ctx["project"]
    direct, child = ctx["direct"], ctx["child"]
    chat = await _crashed_undo(ctx, monkeypatch, "undo-retry")

    # Same operation id: the retry finishes the transaction instead of
    # colliding with the receipt its own crash left behind.
    result = await chat.undo_turn(
        session_id=ctx["session_id"],
        message_id=ctx["target_id"],
        operation_id="undo-retry",
        expected_revision=pm.get_session(ctx["session_id"]).revision,
    )
    assert result["resumed"] is True
    assert result["undo_state"]["status"] == "staged"
    assert (direct / "state.txt").read_text(encoding="utf-8") == "base\n"
    assert not child.exists()
    # The receipt is settled by the recovery, so the operation is no
    # longer in flight: a retry cannot collect a phantom live turn.
    assert pm.get_session(ctx["session_id"]).operation_receipts["undo-retry"][
        "status"
    ] == "completed"


@pytest.mark.asyncio
async def test_boot_sweep_finishes_an_unretried_rollback(tmp_path, monkeypatch):
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    child = ctx["child"]
    await _crashed_undo(ctx, monkeypatch, "undo-crash")

    fresh = _make_chat(pm, project, ctx["runtime"])
    assert await fresh.resume_undo_transactions() == {
        "resumed": [ctx["session_id"]],
        "blocked": [],
    }
    assert pm.get_session(ctx["session_id"]).undo_state["status"] == "staged"
    assert not child.exists()
    # A second boot sweep has nothing to do.
    assert await fresh.resume_undo_transactions() == {"resumed": [], "blocked": []}


@pytest.mark.asyncio
async def test_crash_mid_redo_resumes_the_redo(tmp_path, monkeypatch):
    """A redo that died mid-apply replays forward as a REDO."""
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    direct, child = ctx["direct"], ctx["child"]
    chat = _make_chat(pm, project, ctx["runtime"])
    await chat.undo_turn(
        session_id=ctx["session_id"],
        message_id=ctx["target_id"],
        operation_id="undo-1",
        expected_revision=pm.get_session(ctx["session_id"]).revision,
    )
    assert pm.get_session(ctx["session_id"]).undo_state["status"] == "staged"

    _crash_on_apply(monkeypatch, 1)
    with pytest.raises(KeyboardInterrupt):
        await chat.redo_turn(
            session_id=ctx["session_id"],
            operation_id="redo-1",
            expected_revision=pm.get_session(ctx["session_id"]).revision,
        )
    _heal_apply(monkeypatch)
    wedged = pm.get_session(ctx["session_id"])
    assert wedged.undo_state["status"] == "applying"
    assert wedged.undo_state["direction"] == "redo"
    assert wedged.undo_state["cursor"] == 0
    # The staged state is still there to be finished: the tail stays
    # hidden until the redo has fully landed.
    assert all(m.metadata.get("undo_hidden") for m in wedged.messages[-1:])

    fresh = _make_chat(pm, project, ctx["runtime"])
    assert await fresh._resume_session_undo(ctx["session_id"]) == {
        "status": "cleared",
        "resumed": True,
        "applied": 2,
    }
    assert pm.get_session(ctx["session_id"]).undo_state is None
    assert (direct / "state.txt").read_text(encoding="utf-8") == "changed-1\n"
    assert (child / "state.txt").read_text(encoding="utf-8") == "child\n"


@pytest.mark.asyncio
async def test_cursor_survives_a_process_restart(tmp_path, monkeypatch):
    """The gate is durability, so read the transaction back off disk."""
    ctx = await _one_turn_with_a_child(tmp_path)
    state_dir = tmp_path / "state"
    await _crashed_undo(ctx, monkeypatch, "undo-crash")

    # A new process: a new manager reading the same base path, and a new
    # loop. Nothing of the crashed process survives in memory.
    reloaded = ProjectManager(base_path=state_dir)
    reloaded.load()
    booted = _make_chat(reloaded, ctx["project"], ctx["runtime"])
    assert await booted.resume_undo_transactions() == {
        "resumed": [ctx["session_id"]],
        "blocked": [],
    }

    session = reloaded.get_session(ctx["session_id"])
    assert session.undo_state["status"] == "staged"
    assert (ctx["direct"] / "state.txt").read_text(encoding="utf-8") == "base\n"
    assert not ctx["child"].exists()
    assert _git(ctx["project"], "rev-parse", "refs/heads/sweave/child/c").strip() == ctx[
        "base"
    ]


@pytest.mark.asyncio
async def test_commit_crash_replays_the_engine_cut_and_clears(tmp_path):
    """A commit that died after the engine cut still finishes the clear."""
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    session = pm.get_session(ctx["session_id"])
    session.orchestrator_session_id = "engine-1"
    session.undo_state = {
        "status": "committing",
        "direction": "undo",
        "operation_id": "undo-1",
        "engine_message_id": "engine-msg-1",
        "worktrees": [],
        "cursor": 0,
    }
    pm.save_session(session)

    fresh = _make_chat(pm, project, ctx["runtime"])
    assert await fresh._resume_session_undo(ctx["session_id"]) == {
        "status": "cleared",
        "resumed": True,
        "applied": 0,
    }
    assert pm.get_session(ctx["session_id"]).undo_state is None
    # The cut is replayed with the same pointer, not skipped: it is a
    # set, so a second call reaches the same history.
    assert ctx["runtime"].rewrites == [
        {
            "specialist_name": "orchestrator",
            "worktree_path": project,
            "session_id": "engine-1",
            "before_ids": ["engine-msg-1"],
        }
    ]


@pytest.mark.asyncio
async def test_failed_engine_cut_leaves_the_rollback_staged(tmp_path):
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    session = pm.get_session(ctx["session_id"])
    session.orchestrator_session_id = "engine-1"
    session.undo_state = {
        "status": "staged",
        "direction": "undo",
        "operation_id": "undo-1",
        "engine_message_id": "engine-msg-1",
        "target_index": 0,
        "hidden_message_ids": [],
        "worktrees": [],
    }
    pm.save_session(session)
    ctx["runtime"].revert_result = "no_such_message"

    fresh = _make_chat(pm, project, ctx["runtime"])
    with pytest.raises(UndoConflict):
        await fresh._commit_staged_undo(ctx["session_id"])
    # Still staged: the next message retries the same cut.
    after = pm.get_session(ctx["session_id"])
    assert after.undo_state["status"] == "staged"

    ctx["runtime"].revert_result = "reverted"
    await fresh._commit_staged_undo(ctx["session_id"])
    assert pm.get_session(ctx["session_id"]).undo_state is None
    assert len(ctx["runtime"].rewrites) == 2


@pytest.mark.asyncio
async def test_undo_during_a_live_turn_is_refused(tmp_path):
    """Ruling 12: a live turn rejects the undo, it does not queue it."""
    import asyncio

    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    started = asyncio.Event()
    release = asyncio.Event()

    class _Blocking(_Runtime):
        async def run(self, **kwargs: Any) -> str:
            started.set()
            await release.wait()
            return await super().run(**kwargs)

    chat = _make_chat(pm, project, _Blocking())
    turn = asyncio.create_task(
        chat.run_turn(
            session_id=ctx["session_id"],
            user_content="second",
            mode="direct",
            operation_id="send-2",
            expected_revision=pm.get_session(ctx["session_id"]).revision,
        )
    )
    await started.wait()
    with pytest.raises(TurnActiveError):
        await chat.undo_turn(
            session_id=ctx["session_id"],
            message_id=ctx["target_id"],
            operation_id="undo-during-turn",
        )
    assert pm.get_session(ctx["session_id"]).undo_state is None
    release.set()
    await turn


@pytest.mark.asyncio
async def test_stale_receipt_without_a_live_turn_is_not_a_phantom_turn(tmp_path):
    """A receipt left in flight by a dead process names the remedy."""
    ctx = await _one_turn_with_a_child(tmp_path)
    pm, project = ctx["pm"], ctx["project"]
    session = pm.get_session(ctx["session_id"])
    pm.begin_session_operation(
        session.id, "send-died", expected_revision=session.revision, kind="chat.send"
    )
    chat = _make_chat(pm, project, ctx["runtime"])
    with pytest.raises(StaleOperationError) as excinfo:
        await chat.run_turn(
            session_id=session.id,
            user_content="never ran",
            mode="direct",
            operation_id="send-died",
        )
    assert "new operation_id" in str(excinfo.value)
    # No fabricated snapshot: there is no turn to reconnect to.
    assert not hasattr(excinfo.value, "snapshot")
