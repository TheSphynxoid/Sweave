"""Change-log Step 4.2: the operator flip (SESSION_CHANGE_LOG_PLAN.md Step 4).

The phase switch has one writer (``ChangeLog.set_phase``) and one gate
(``readiness``); this is the first caller outside tests. Everything here is a
refusal or a precondition: the flip is the one place where a wrong "yes" loses
undo points, so every way it could guess has to say no instead.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sweave.projects import ProjectManager
from sweave.workspace.authority import (
    FlipRefused,
    flip,
    plan_flip,
    readiness_inputs,
    unflip,
)
from sweave.workspace.changes import PHASE_A, PHASE_B, ChangeLog
from sweave.workspace.retention import RetentionUndecidable
from sweave.workspace.snapshots import WorktreeSnapshotStore


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    ).stdout


def _setup(tmp_path: Path) -> dict:
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "flip@example.invalid")
    _git(project, "config", "user.name", "Flip Probe")
    (project / ".gitignore").write_text(".sweave/\n", encoding="utf-8")
    (project / "a.txt").write_bytes(b"a\r\n")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "base")
    tree = tmp_path / "wt"
    _git(project, "worktree", "add", "-q", "-b", "sweave/s/wt", str(tree))

    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    pm.append_message(session.id, "user", "go", metadata={"turn_id": "turn-1"})
    return {"project": project, "tree": tree, "pm": pm, "sid": session.id}


def _pre_3b_history(ctx: dict, **caps) -> dict:
    """A copy-store snapshot and NO log row: the state every project that ran
    before 3b is in."""
    store = WorktreeSnapshotStore(ctx["project"], **caps)
    return store.capture(session_id=ctx["sid"], turn_id="turn-1",
                         worktree_path=ctx["tree"], phase="before",
                         branch="sweave/s/wt")


def _log(ctx: dict) -> ChangeLog:
    return ChangeLog("demo", ctx["project"],
                     metadata_dir=ctx["pm"].change_log_dir("demo"))


def test_readiness_inputs_enumerate_live_sessions_and_copy_store_boundaries(tmp_path):
    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    live, known = readiness_inputs(ctx["pm"], "demo")
    assert live == [ctx["sid"]]
    assert {(t, p) for t, p, _ in known[ctx["sid"]]} == {("turn-1", "before")}


def test_an_unreadable_manifest_refuses_rather_than_enumerating_less(tmp_path):
    ctx = _setup(tmp_path)
    manifest = _pre_3b_history(ctx)
    path = ctx["project"] / ".sweave" / "snapshots" / manifest["snapshot_id"] / "manifest.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(FlipRefused, match="manifest"):
        readiness_inputs(ctx["pm"], "demo")


def test_an_unloaded_manager_refuses(tmp_path):
    ctx = _setup(tmp_path)
    cold = ProjectManager(base_path=tmp_path / "state")  # load() never called
    cold._projects["demo"] = ctx["pm"].get_project("demo")
    with pytest.raises(RetentionUndecidable):
        readiness_inputs(cold, "demo")


def test_a_project_with_pre_3b_history_flips_only_through_backfill(tmp_path):
    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    log = _log(ctx)
    plan = plan_flip(ctx["pm"], "demo")
    assert plan.blockers == []
    assert len(plan.to_import) == 1 and plan.unimportable == []

    flip(ctx["pm"], "demo")

    assert log.phase() == PHASE_B
    assert [r.source for r in log.changes(ctx["sid"])] == ["copy_store"]


def test_a_capped_snapshot_blocks_the_flip_and_leaves_phase_a(tmp_path):
    ctx = _setup(tmp_path)
    (ctx["tree"] / "big.bin").write_bytes(b"x" * 64)
    _pre_3b_history(ctx, max_extra_file_bytes=10)
    plan = plan_flip(ctx["pm"], "demo")
    assert plan.unimportable and plan.blockers
    with pytest.raises(FlipRefused):
        flip(ctx["pm"], "demo")
    assert _log(ctx).phase() == PHASE_A


def test_a_path_shared_by_two_projects_refuses(tmp_path):
    ctx = _setup(tmp_path)
    ctx["pm"].create_project("twin", path=ctx["project"])
    plan = plan_flip(ctx["pm"], "demo")
    assert any("twin" in b for b in plan.blockers)
    with pytest.raises(FlipRefused, match="twin"):
        flip(ctx["pm"], "demo")
    assert _log(ctx).phase() == PHASE_A


def test_an_undo_in_flight_refuses_the_flip(tmp_path):
    """A staged undo pins copy-store ids (snap_...) the log cannot resolve."""
    ctx = _setup(tmp_path)
    session = ctx["pm"].get_session(ctx["sid"])
    session.undo_state = {"phase": "staged", "turn_ids": ["turn-1"],
                          "worktrees": [{"before": "snap_x", "after": "snap_y"}]}
    ctx["pm"].save_session(session)
    with pytest.raises(FlipRefused, match="undo"):
        flip(ctx["pm"], "demo")
    assert _log(ctx).phase() == PHASE_A


def test_unflip_names_the_turns_it_would_lose_and_needs_the_flag(tmp_path):
    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    flip(ctx["pm"], "demo")
    # A Phase B turn: the log has it, the copy store never saw it.
    ctx["pm"].append_message(ctx["sid"], "user", "again",
                             metadata={"turn_id": "turn-2"})
    _log(ctx).capture(session_id=ctx["sid"], turn_id="turn-2",
                      worktree_path=ctx["tree"], phase="before")

    with pytest.raises(FlipRefused, match="turn-2"):
        unflip(ctx["pm"], "demo", accept_loss=False)
    assert _log(ctx).phase() == PHASE_B

    lost = unflip(ctx["pm"], "demo", accept_loss=True)
    assert lost == [f"{ctx['sid']}:turn-2"]
    assert _log(ctx).phase() == PHASE_A


def test_unflip_with_nothing_to_lose_needs_no_flag(tmp_path):
    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    flip(ctx["pm"], "demo")
    assert unflip(ctx["pm"], "demo", accept_loss=False) == []
    assert _log(ctx).phase() == PHASE_A


def test_the_cli_dry_runs_by_default_then_flips(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import sweave.projects
    from sweave.cli.main import app

    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    monkeypatch.setattr(sweave.projects, "ProjectManager",
                        lambda: ProjectManager(base_path=tmp_path / "state"))
    runner = CliRunner()

    dry = runner.invoke(app, ["changes", "demo"])
    assert dry.exit_code == 0, dry.output
    assert "1 to backfill" in dry.output and "dry run" in dry.output
    assert _log(ctx).phase() == PHASE_A

    done = runner.invoke(app, ["changes", "demo", "--flip"])
    assert done.exit_code == 0, done.output
    assert _log(ctx).phase() == PHASE_B

    ctx["pm"].create_project("twin", path=ctx["project"])
    refused = runner.invoke(app, ["changes", "demo", "--unflip"])
    assert refused.exit_code == 1 and "twin" in refused.output


def test_a_chat_only_session_does_not_block_the_flip(tmp_path):
    """A session that never touched a worktree has no boundary anywhere: the
    copy store knows none, so the log has nothing to cover and undo touches
    no tree under either store. Found by the 4.4 dry run against real
    projects, where every chat-only session would have blocked."""
    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    chat = ctx["pm"].create_session("demo", session_name="chat-only")
    ctx["pm"].append_message(chat.id, "user", "just talk",
                             metadata={"turn_id": "turn-chat"})
    plan = plan_flip(ctx["pm"], "demo")
    assert plan.blockers == [], plan.blockers
    flip(ctx["pm"], "demo")
    assert _log(ctx).phase() == PHASE_B


def test_the_dry_run_reports_readiness_as_the_flip_would_find_it(tmp_path):
    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    # A live session that has a boundary in the log's terms but no row and
    # no snapshot to import: readiness must say so before --flip does.
    _log(ctx).record_incomplete(session_id=ctx["sid"], turn_id="turn-1",
                                worktree_path=ctx["tree"], phase="after",
                                reason="probe")
    plan = plan_flip(ctx["pm"], "demo")
    assert plan.ready is True  # the incomplete row is not a known boundary
    WorktreeSnapshotStore(ctx["project"]).capture(
        session_id=ctx["sid"], turn_id="turn-1", worktree_path=ctx["tree"],
        phase="after", branch="sweave/s/wt", )
    (ctx["tree"] / "big.bin").write_bytes(b"x" * 64)
    WorktreeSnapshotStore(ctx["project"], max_extra_file_bytes=10).capture(
        session_id=ctx["sid"], turn_id="turn-1:undo-current",
        worktree_path=ctx["tree"], phase="undo_current", branch="sweave/s/wt")
    plan = plan_flip(ctx["pm"], "demo")
    assert plan.ready is False
    assert "not ready" in plan.summary()


def test_a_redo_capture_is_not_an_undo_point_the_flip_back_loses(tmp_path):
    """Found by the 4.4 live run: a Phase B undo of a PRE-flip turn writes a
    ``<turn>:undo-current`` row, and flip-back counted it as lost -- the
    operator would have been told to accept a loss that is not one. With no
    undo in flight (a blocker), nothing can still need a redo capture."""
    ctx = _setup(tmp_path)
    _pre_3b_history(ctx)
    flip(ctx["pm"], "demo")
    _log(ctx).capture(session_id=ctx["sid"], turn_id="turn-1:undo-current",
                      worktree_path=ctx["tree"], phase="undo_current")
    assert unflip(ctx["pm"], "demo", accept_loss=False) == []
    assert _log(ctx).phase() == PHASE_A
