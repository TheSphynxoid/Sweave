from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from sweave.workspace.snapshots import SnapshotRestoreConflict, WorktreeSnapshotStore


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


def test_snapshot_restores_exact_worktree_state(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    (repo / "deleted.txt").write_text("delete me\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()

    (repo / "tracked.txt").write_text("staged\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    (repo / "tracked.txt").write_text("unstaged\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
    (repo / "ignored.txt").write_text("ignored\n", encoding="utf-8")
    (repo / "deleted.txt").unlink()

    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
    )
    before = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=repo,
        phase="before",
    )

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "later")
    (repo / "tracked.txt").write_text("later work\n", encoding="utf-8")
    (repo / "untracked.txt").write_text("changed\n", encoding="utf-8")
    after = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=repo,
        phase="after",
    )

    store.restore(before["snapshot_id"], expected_snapshot_id=after["snapshot_id"])

    assert _git(repo, "rev-parse", "HEAD").strip() == base
    assert (repo / "tracked.txt").read_text(encoding="utf-8") == "unstaged\n"
    assert _git(repo, "show", ":tracked.txt").strip() == "staged"
    assert (repo / "untracked.txt").read_text(encoding="utf-8") == "new\n"
    assert (repo / "ignored.txt").read_text(encoding="utf-8") == "ignored\n"
    assert not (repo / "deleted.txt").exists()


def test_restore_rejects_external_changes(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "base")
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    snapshot = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=repo,
        phase="before",
    )
    (repo / "tracked.txt").write_text("external\n", encoding="utf-8")
    with pytest.raises(SnapshotRestoreConflict):
        store.restore(snapshot["snapshot_id"], expected_snapshot_id=snapshot["snapshot_id"])


def test_main_checkout_is_protected(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "base")
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots")
    snapshot = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=repo,
        phase="before",
    )
    with pytest.raises(SnapshotRestoreConflict):
        store.restore(snapshot["snapshot_id"], expected_snapshot_id=snapshot["snapshot_id"])


def test_restore_recreates_removed_linked_worktree(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "base")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-b", "child", str(linked))
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots")
    before = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=linked,
        phase="before",
    )
    (linked / "tracked.txt").write_text("child work\n", encoding="utf-8")
    after = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=linked,
        phase="after",
    )
    _git(repo, "worktree", "remove", "--force", str(linked))
    store.restore(
        before["snapshot_id"],
        expected_snapshot_id=after["snapshot_id"],
        allow_missing=True,
    )
    assert linked.is_dir()
    assert (linked / "tracked.txt").read_text(encoding="utf-8") == "base\n"


def test_capture_excludes_its_own_snapshot_root(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "tracked.txt")
    _git(repo, "commit", "-m", "base")
    store = WorktreeSnapshotStore(repo, protect_main=False)
    first = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=repo,
        phase="before",
    )
    second = store.capture(
        session_id="session-1",
        turn_id="turn-2",
        worktree_path=repo,
        phase="before",
    )
    assert not any(path.startswith(".sweave/") for path in first["files"])
    assert first["fingerprint"] == second["fingerprint"]
