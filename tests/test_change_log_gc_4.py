"""Change-log Step 4.3: the log's own retention.

Under Phase B the log is the record, so it needs the reachability GC the copy
store had: rows of sessions that no longer exist are dropped, then sidecar
objects no remaining row reaches are pruned. Fails closed exactly where the
copy store's GC does -- an unloaded manager is not "nothing to protect".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sweave.projects import ProjectManager
from sweave.workspace.authority import plan_log_gc, run_log_gc
from sweave.workspace.changes import ChangeLog
from sweave.workspace.retention import RetentionUndecidable


def _git(path: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=path, check=check,
                          capture_output=True, text=True)


def _setup(tmp_path: Path) -> dict:
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "gc@example.invalid")
    _git(project, "config", "user.name", "GC Probe")
    (project / ".gitignore").write_text(".sweave/\n", encoding="utf-8")
    (project / "a.txt").write_bytes(b"a\n")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "base")
    tree = tmp_path / "wt"
    _git(project, "worktree", "add", "-q", "-b", "sweave/s/wt", str(tree))
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    live = pm.create_session("demo", session_name="live")
    pm.append_message(live.id, "user", "go", metadata={"turn_id": "t-live"})
    log = ChangeLog("demo", project, metadata_dir=pm.change_log_dir("demo"))
    return {"project": project, "tree": tree, "pm": pm, "live": live.id, "log": log}


def _capture_unique(ctx: dict, session_id: str, content: bytes) -> tuple[str, str]:
    """A capture whose tree holds a blob no other row has. Returns
    (tree_sha, blob_sha)."""
    (ctx["tree"] / "unique.txt").write_bytes(content)
    row = ctx["log"].capture(session_id=session_id, turn_id="t",
                             worktree_path=ctx["tree"], phase="after")
    blob = subprocess.run(["git", "hash-object", "--stdin"], input=content,
                          capture_output=True, check=True).stdout.decode().strip()
    return row.tree_sha, blob


def _in_sidecar(ctx: dict, sha: str) -> bool:
    store = ctx["log"].store_path
    return _git(store, "--git-dir", str(store), "cat-file", "-e", sha,
                check=False).returncode == 0


def test_gc_drops_a_deleted_sessions_rows_and_prunes_only_its_objects(tmp_path):
    ctx = _setup(tmp_path)
    live_tree, live_blob = _capture_unique(ctx, ctx["live"], b"kept by a live session\n")
    gone = "demo-20260101-000000-deadbe"  # never a session of this project
    gone_tree, gone_blob = _capture_unique(ctx, gone, b"only the deleted session had this\n")
    assert _in_sidecar(ctx, gone_blob)

    result = run_log_gc(ctx["pm"], "demo", expire="now")

    assert result["dropped_sessions"] == [gone]
    assert ctx["log"].changes(gone) == []
    assert not _in_sidecar(ctx, gone_blob)
    assert not _in_sidecar(ctx, gone_tree)
    assert _in_sidecar(ctx, live_blob) and _in_sidecar(ctx, live_tree)
    assert [r.tree_sha for r in ctx["log"].changes(ctx["live"])] == [live_tree]


def test_the_grace_period_keeps_fresh_objects(tmp_path):
    """A capture writes objects before its row; a prune in between must not
    take them. The default grace is what protects that window."""
    ctx = _setup(tmp_path)
    gone = "demo-20260101-000000-deadbe"
    _, gone_blob = _capture_unique(ctx, gone, b"fresh\n")
    run_log_gc(ctx["pm"], "demo")  # default grace
    assert _in_sidecar(ctx, gone_blob)


def test_the_dry_run_writes_nothing(tmp_path):
    ctx = _setup(tmp_path)
    gone = "demo-20260101-000000-deadbe"
    _, gone_blob = _capture_unique(ctx, gone, b"dry\n")
    plan = plan_log_gc(ctx["pm"], "demo")
    assert plan["drop_sessions"] == [gone]
    assert ctx["log"].changes(gone) and _in_sidecar(ctx, gone_blob)


def test_an_unloaded_manager_refuses(tmp_path):
    ctx = _setup(tmp_path)
    _capture_unique(ctx, ctx["live"], b"live\n")
    cold = ProjectManager(base_path=tmp_path / "state")  # load() never called
    cold._projects["demo"] = ctx["pm"].get_project("demo")
    with pytest.raises(RetentionUndecidable):
        run_log_gc(cold, "demo", expire="now")
    assert ctx["log"].changes(ctx["live"])


def test_the_sidecar_alternates_file_is_readable_by_plain_git(tmp_path):
    """Written in text mode it ended in CRLF on Windows, and git read the
    path as ``objects\r`` -- invisible to captures (they pass the path in
    the environment) and fatal to any plain git command on the sidecar."""
    ctx = _setup(tmp_path)
    store = ctx["log"].ensure_store()
    raw = (store / "objects" / "info" / "alternates").read_bytes()
    assert b"\r" not in raw
    base = _git(ctx["project"], "rev-parse", "HEAD:a.txt").stdout.strip()
    assert _in_sidecar(ctx, base)  # found through alternates, no env


def test_a_crlf_alternates_file_left_by_an_older_build_is_repaired(tmp_path):
    ctx = _setup(tmp_path)
    store = ctx["log"].ensure_store()
    alternates = store / "objects" / "info" / "alternates"
    alternates.write_bytes(alternates.read_bytes().rstrip() + b"\r\n")
    fresh = ChangeLog("demo", ctx["project"],
                      metadata_dir=ctx["pm"].change_log_dir("demo"))
    fresh.ensure_store()
    assert b"\r" not in alternates.read_bytes()


def test_the_cli_gc_dry_runs_then_applies(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import sweave.projects
    from sweave.cli.main import app

    ctx = _setup(tmp_path)
    gone = "demo-20260101-000000-deadbe"
    _capture_unique(ctx, gone, b"cli\n")
    monkeypatch.setattr(sweave.projects, "ProjectManager",
                        lambda: ProjectManager(base_path=tmp_path / "state"))
    runner = CliRunner()
    dry = runner.invoke(app, ["changes", "demo", "--gc"])
    assert dry.exit_code == 0 and gone in dry.output, dry.output
    assert ctx["log"].changes(gone)
    done = runner.invoke(app, ["changes", "demo", "--gc", "--apply"])
    assert done.exit_code == 0, done.output
    assert ctx["log"].changes(gone) == []
