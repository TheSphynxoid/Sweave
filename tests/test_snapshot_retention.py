"""Snapshot retention: reachability, GC floors, and the loud refusal.

The contract under test (ruling 2026-09-26): undo may target any user
message, so GC may only remove snapshots outside the reachable set and
outside the keep-count/age floors, and a full ledger stops a Direct
turn loudly instead of letting it run without an undo point.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sweave.workspace.retention import (
    RetentionUndecidable,
    reachable_snapshot_ids,
    reachable_turn_ids,
    run_project_gc,
)
from sweave.workspace.snapshots import (
    DEFAULT_LEDGER_BYTE_BUDGET,
    SnapshotBudgetExceeded,
    WorktreeSnapshotStore,
)


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "base")
    return repo


def _capture(
    store: WorktreeSnapshotStore, repo: Path, turn_id: str, phase: str = "before"
) -> str:
    manifest = store.capture(
        session_id="s1", turn_id=turn_id, worktree_path=repo, phase=phase
    )
    return str(manifest["snapshot_id"])


def _project_manager(tmp_path: Path):
    from sweave.projects import ProjectManager

    pm = ProjectManager(base_path=tmp_path / "sweave-home")
    pm.create_project("demo", path=tmp_path)
    return pm


def _session_with_turns(pm, turns: list[tuple[str, bool]]) -> object:
    session = pm.create_session("demo", session_name="s-retention")
    for index, (turn_id, hidden) in enumerate(turns):
        metadata = {"turn_id": turn_id, "mode": "direct"}
        if hidden:
            metadata["undo_hidden"] = True
        session.add_message(role="user", content=f"q{index}", metadata=metadata)
    pm.save_messages(session)
    return session


# ---------------------------------------------------------------------------
# Reachability
# ---------------------------------------------------------------------------


def test_every_active_turn_is_reachable_not_just_the_newest(tmp_path: Path):
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    ids = {
        turn: _capture(store, repo, turn)
        for turn in ("t1", "t2", "t3")
    }
    session = _session_with_turns(pm, [("t1", False), ("t2", False), ("t3", False)])
    sessions = [pm.get_session(session.id)]
    assert reachable_turn_ids(sessions) == {"t1", "t2", "t3"}
    assert reachable_snapshot_ids(sessions, store) == set(ids.values())


def test_undo_hidden_and_superseded_turns_are_not_user_reachable(tmp_path: Path):
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    _capture(store, repo, "t1")
    _capture(store, repo, "t2")
    session = _session_with_turns(pm, [("t1", False), ("t2", True)])
    sessions = [pm.get_session(session.id)]
    assert reachable_turn_ids(sessions) == {"t1"}


def test_staged_undo_pins_its_redo_and_current_snapshots(tmp_path: Path):
    """Redo replays from the `undo_current` capture, so a staged
    rollback must protect ids that no message row names."""
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    orphan = _capture(store, repo, "gone-turn", "undo_current")
    session = _session_with_turns(pm, [("t1", True)])
    session.undo_state = {
        "status": "staged",
        "turn_ids": ["t1"],
        "worktrees": [
            {"worktree_path": str(repo), "before": "snap_x", "after": "snap_y",
             "redo": orphan, "current": orphan}
        ],
    }
    pm.save_session(session)
    sessions = [pm.get_session(session.id)]
    assert orphan in reachable_snapshot_ids(sessions, store)


def test_unreadable_transcript_refuses_to_collect(tmp_path: Path):
    """Fail closed: an unreadable thread is not 'nothing to protect'.

    The guard lives in the reachability walk, so it is exercised through
    the plan entry point rather than by calling the helper directly.
    """
    from sweave.workspace.retention import plan_project_gc

    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    _capture(store, repo, "t1")
    session = _session_with_turns(pm, [("t1", False)])

    class _Shell:
        id = session.id
        messages: list = []
        message_count = 5
        undo_state = None

    pm.get_session = lambda _id: _Shell()  # type: ignore[assignment]
    with pytest.raises(RetentionUndecidable):
        plan_project_gc(pm, repo, "demo", keep_newest=0, min_age_s=0)
    # Nothing was collected on the way out.
    assert store.usage()["snapshots"] == 1


def test_unloaded_manager_refuses_to_collect(tmp_path: Path):
    """`ProjectManager()` does not load on construction. An unloaded
    manager reports zero sessions, which would read as 'nothing to
    protect' and let GC delete live undo points."""
    from sweave.workspace.retention import plan_project_gc

    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    _capture(store, repo, "t1")
    session = _session_with_turns(pm, [("t1", False)])

    class _Unloaded:
        projects_dir = pm.projects_dir

        def list_sessions(self, _name=None):
            return []

        def get_session(self, _id):
            return None

    with pytest.raises(RetentionUndecidable):
        plan_project_gc(_Unloaded(), repo, "demo", keep_newest=0, min_age_s=0)
    assert store.usage()["snapshots"] == 1
    assert session.id


# ---------------------------------------------------------------------------
# GC
# ---------------------------------------------------------------------------


def test_gc_keeps_reachable_snapshots_and_removes_orphans(tmp_path: Path):
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    kept = {_capture(store, repo, f"t{index}") for index in range(3)}
    orphans = {_capture(store, repo, f"x{index}") for index in range(3)}
    _session_with_turns(pm, [("t0", False), ("t1", False), ("t2", False)])

    result = run_project_gc(pm, repo, "demo", keep_newest=0, min_age_s=0)
    assert set(result["removed"]) == orphans
    assert not (kept & set(result["removed"]))
    for snapshot_id in kept:
        assert (store.root / snapshot_id).is_dir()
    for snapshot_id in orphans:
        assert not (store.root / snapshot_id).exists()


def test_gc_stops_once_the_ledger_fits_the_budget(tmp_path: Path):
    """A byte budget is a target, not a licence: the walk stops as soon
    as the ledger fits, so a routine GC frees only what it must."""
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    for index in range(6):
        _capture(store, repo, f"x{index}")
    everything = store.usage()["bytes"]
    # A budget the ledger already satisfies collects nothing at all.
    assert run_project_gc(
        pm, repo, "demo", keep_newest=0, min_age_s=0, byte_budget=everything + 1
    )["removed"] == []
    # A budget it cannot satisfy collects until it fits, and stops early
    # rather than emptying the ledger.
    result = run_project_gc(
        pm, repo, "demo", keep_newest=0, min_age_s=0, byte_budget=everything // 2
    )
    assert 0 < len(result["removed"]) < 6
    assert store.usage()["bytes"] <= everything // 2


def test_gc_respects_the_keep_count_floor(tmp_path: Path):
    """Defence in depth: the newest N are never collectable, so a
    reachability bug cannot empty the ledger in one run."""
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    for index in range(4):
        _capture(store, repo, f"x{index}")
    # keep_newest=2 protects the two newest; the two oldest are eligible.
    result = run_project_gc(pm, repo, "demo", keep_newest=2, min_age_s=0)
    assert len(result["removed"]) == 2
    assert store.usage()["snapshots"] == 2
    # A floor that covers the whole ledger collects nothing.
    for index in range(4):
        _capture(store, repo, f"y{index}")
    assert run_project_gc(pm, repo, "demo", keep_newest=6, min_age_s=0)["removed"] == []


def test_gc_respects_the_age_floor(tmp_path: Path):
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    for index in range(3):
        _capture(store, repo, f"x{index}")
    result = run_project_gc(pm, repo, "demo", keep_newest=0, min_age_s=3600)
    assert result["removed"] == []


def test_gc_plan_is_a_dry_run(tmp_path: Path):
    pm = _project_manager(tmp_path)
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    for index in range(3):
        _capture(store, repo, f"x{index}")
    from sweave.workspace.retention import plan_project_gc

    plan = plan_project_gc(pm, repo, "demo", keep_newest=0, min_age_s=0)
    assert len(plan["remove"]) == 3
    assert plan["bytes_freed"] > 0
    assert plan["usage"]["snapshots"] == 3
    # Nothing was deleted by planning.
    assert store.usage()["snapshots"] == 3


# ---------------------------------------------------------------------------
# The loud refusal
# ---------------------------------------------------------------------------


def test_enforce_budget_passes_under_the_limit(tmp_path: Path):
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    _capture(store, repo, "t1")
    store.enforce_budget(byte_budget=10**12)


def test_enforce_budget_refuses_over_the_limit(tmp_path: Path):
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    _capture(store, repo, "t1")
    with pytest.raises(SnapshotBudgetExceeded) as excinfo:
        store.enforce_budget(byte_budget=1)
    assert "budget" in str(excinfo.value)
    # The message must name the remedy, not just the number.
    assert "GC" in str(excinfo.value)


def test_enforce_budget_can_be_disabled(tmp_path: Path):
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, protect_main=False)
    _capture(store, repo, "t1")
    store.enforce_budget(byte_budget=0)


def test_default_budget_is_bounded():
    """Bounded, but high on purpose: a ceiling tight enough to bite on
    ordinary work is a ceiling that silently eats undo points."""
    assert 0 < DEFAULT_LEDGER_BYTE_BUDGET <= 64 * 1024 * 1024 * 1024
