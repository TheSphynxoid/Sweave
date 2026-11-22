"""Change-log Step 4.1: backfill copy-store history into raw log rows.

A project with history can never pass readiness by waiting (every session with
messages stays undoable), so the handoff imports the copy store's snapshots.
The import is only sound if the imported row IS the snapshot's state, so the
gate is equality with what a raw capture of the same worktree records, plus a
real restore through the log backend.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from sweave.workspace.changes import (
    CAPTURE_MODE_RAW,
    ChangeLog,
    ChangeLogBackend,
    state_id_for,
)
from sweave.workspace.snapshots import WorktreeSnapshotStore


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    ).stdout


def _repo(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "backfill@example.invalid")
    _git(project, "config", "user.name", "Backfill Probe")
    _git(project, "config", "core.autocrlf", "true")
    (project / ".gitignore").write_text(".sweave/\nbuild/\n", encoding="utf-8")
    (project / "keep.txt").write_bytes(b"keep\n")
    (project / "gone.txt").write_bytes(b"to be deleted\n")
    (project / "staged.txt").write_bytes(b"v1\n")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "base")
    tree = tmp_path / "wt"
    _git(project, "worktree", "add", "-q", "-b", "sweave/s/wt", str(tree))
    # The states a byte-exact import has to carry:
    (tree / "mixed.txt").write_bytes(b"a\r\nb\nc\r\n")  # untracked, mixed
    (tree / "bin.dat").write_bytes(bytes(range(256)))  # untracked binary
    (tree / "gone.txt").unlink()  # tracked, deleted
    (tree / "staged.txt").write_bytes(b"v2 staged\n")
    _git(tree, "add", "staged.txt")
    (tree / "staged.txt").write_bytes(b"v3 unstaged\r\n")  # staged != worktree
    (tree / "build").mkdir()
    (tree / "build" / "out.o").write_bytes(b"ignored")  # out of scope
    return project, tree


def _log(tmp_path: Path, project: Path) -> ChangeLog:
    return ChangeLog("demo", project, metadata_dir=tmp_path / "changes")


def _snapshot(tmp_path: Path, project: Path, tree: Path, **caps) -> tuple[dict, Path]:
    store = WorktreeSnapshotStore(project, root=tmp_path / "snaps", **caps)
    manifest = store.capture(
        session_id="demo-s1", turn_id="turn-1", worktree_path=tree,
        phase="before", branch="sweave/s/wt",
    )
    return manifest, store.root / manifest["snapshot_id"]


def test_an_imported_snapshot_is_the_same_state_a_raw_capture_records(tmp_path):
    project, tree = _repo(tmp_path)
    manifest, snapshot_dir = _snapshot(tmp_path, project, tree)
    log = _log(tmp_path, project)

    row = log.import_snapshot(manifest, snapshot_dir)
    live = ChangeLog("demo", project, metadata_dir=tmp_path / "live").capture(
        session_id="demo-s1", turn_id="turn-1", worktree_path=tree, phase="before",
    )

    assert row.is_restorable and row.capture_mode == CAPTURE_MODE_RAW
    assert row.source == "copy_store"
    assert row.tree_sha == live.tree_sha  # same tree sha == same bytes
    assert row.index_tree == live.index_tree  # staged state carried
    assert (row.session_id, row.turn_id, row.phase) == ("demo-s1", "turn-1", "before")
    assert row.base_commit == manifest["head"]
    assert row.branch == "sweave/s/wt"
    # persisted, and it reads back with its provenance
    assert [r.source for r in log.changes("demo-s1")] == ["copy_store"]


def test_a_backfilled_row_restores_byte_exactly_through_the_log(tmp_path):
    project, tree = _repo(tmp_path)
    before = {p: (tree / p).read_bytes() for p in ("mixed.txt", "bin.dat", "staged.txt")}
    manifest, snapshot_dir = _snapshot(tmp_path, project, tree)
    log = _log(tmp_path, project)
    target = log.import_snapshot(manifest, snapshot_dir)

    # The turn runs: edits, a new file, and the deleted file comes back.
    (tree / "mixed.txt").write_bytes(b"rewritten\n")
    (tree / "new.txt").write_bytes(b"turn debris\n")
    (tree / "gone.txt").write_bytes(b"resurrected\n")
    after = log.capture(session_id="demo-s1", turn_id="turn-1",
                        worktree_path=tree, phase="after")

    backend = ChangeLogBackend(log)
    asyncio.run(backend.restore(state_id_for(target),
                                expected_state_id=state_id_for(after)))

    for name, data in before.items():
        assert (tree / name).read_bytes() == data, name
    assert not (tree / "new.txt").exists()
    assert not (tree / "gone.txt").exists()
    assert (tree / "build" / "out.o").read_bytes() == b"ignored"
    staged = _git(tree, "diff", "--cached", "--name-only").split()
    assert staged == ["staged.txt"]


def test_a_symlink_imports_as_a_link(tmp_path):
    project, tree = _repo(tmp_path)
    try:
        os.symlink("keep.txt", tree / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks not creatable here")
    manifest, snapshot_dir = _snapshot(tmp_path, project, tree)
    assert "link.txt" in manifest["links"]
    row = _log(tmp_path, project).import_snapshot(manifest, snapshot_dir)
    live = ChangeLog("demo", project, metadata_dir=tmp_path / "live").capture(
        session_id="demo-s1", turn_id="turn-1", worktree_path=tree, phase="before",
    )
    assert row.tree_sha == live.tree_sha


def test_a_capped_snapshot_imports_incomplete_and_readiness_names_it(tmp_path):
    project, tree = _repo(tmp_path)
    manifest, snapshot_dir = _snapshot(tmp_path, project, tree,
                                       max_extra_file_bytes=10)
    assert manifest["excluded_files"], "fixture must exclude a file"
    log = _log(tmp_path, project)

    row = log.import_snapshot(manifest, snapshot_dir)

    assert not row.complete and not row.is_restorable
    assert row.source == "copy_store"
    assert "excluded" in (row.incomplete_reason or "")
    report = log.readiness(
        live_session_ids=["demo-s1"],
        known_boundaries={"demo-s1": {("turn-1", "before", str(tree))}},
    )
    assert not report.ready


def test_reimporting_a_snapshot_writes_nothing(tmp_path):
    project, tree = _repo(tmp_path)
    manifest, snapshot_dir = _snapshot(tmp_path, project, tree)
    log = _log(tmp_path, project)
    first = log.import_snapshot(manifest, snapshot_dir)
    second = log.import_snapshot(manifest, snapshot_dir)
    assert second == first
    assert len(log.changes("demo-s1")) == 1


def test_an_imported_row_counts_toward_readiness(tmp_path):
    project, tree = _repo(tmp_path)
    manifest, snapshot_dir = _snapshot(tmp_path, project, tree)
    log = _log(tmp_path, project)
    known = {"demo-s1": {("turn-1", "before", str(tree))}}
    assert not log.readiness(live_session_ids=["demo-s1"], known_boundaries=known).ready
    log.import_snapshot(manifest, snapshot_dir)
    assert log.readiness(live_session_ids=["demo-s1"], known_boundaries=known).ready


def test_a_row_written_before_step_4_loads_with_capture_provenance():
    from sweave.workspace.changes import SessionChange

    row = SessionChange.from_dict({
        "session_id": "s", "turn_id": "t", "worktree_path": "w", "phase": "before",
        "captured_at": "2026-11-22T00:00:00",
    })
    assert row.source == "capture"
