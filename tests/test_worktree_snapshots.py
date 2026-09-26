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


# ---------------------------------------------------------------------------
# Bounded capture policy + ownership restore (ruling 2026-09-26)
# ---------------------------------------------------------------------------


def _repo_with_ignored_payload(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    payload = repo / "node_modules" / "pkg"
    payload.mkdir(parents=True)
    for index in range(6):
        (payload / f"f{index}.bin").write_bytes(b"x" * 4096)
    (repo / "node_modules" / "build.out").write_text("build v1\n", encoding="utf-8")
    return repo


def test_capture_excludes_over_budget_extras_and_declares_them(tmp_path: Path):
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024,
        max_extra_total_bytes=8 * 1024,
    )
    manifest = store.capture(
        session_id="session-1",
        turn_id="turn-1",
        worktree_path=repo,
        phase="before",
    )
    # The 4KB payload files are over the per-file cap; the tracked set
    # is never excluded (git carries that content anyway).
    excluded = {item["path"]: item for item in manifest["excluded_files"]}
    assert "node_modules/pkg/f0.bin" in excluded
    assert excluded["node_modules/pkg/f0.bin"]["reason"] == "over_file_cap"
    assert excluded["node_modules/pkg/f0.bin"]["bytes"] == 4096
    assert not any(path.startswith("node_modules/pkg/") for path in manifest["files"])
    assert sorted(manifest["tracked_files"]) == [".gitignore", "tracked.txt"]
    # A small ignored file still fits the budget and is captured.
    assert "node_modules/build.out" in manifest["ignored_files"]
    assert manifest["policy"]["excluded_count"] == 6
    assert manifest["policy"]["excluded_bytes"] == 6 * 4096
    # The ledger does not hold the excluded bytes.
    files_dir = store.root / manifest["snapshot_id"] / "files"
    assert not (files_dir / "node_modules" / "pkg").exists()


def test_capture_budget_exclusion_is_deterministic(tmp_path: Path):
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024 * 1024,
        max_extra_total_bytes=9 * 1024,
    )
    first = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    second = store.capture(
        session_id="s", turn_id="t2", worktree_path=repo, phase="before"
    )
    assert first["files"] == second["files"]
    assert first["excluded_files"] == second["excluded_files"]
    # build.out + f0 + f1 fit the 9KB budget; the rest do not.
    assert [i["reason"] for i in first["excluded_files"]] == ["over_budget"] * 4
    assert [i["path"] for i in first["excluded_files"]] == [
        f"node_modules/pkg/f{index}.bin" for index in (2, 3, 4, 5)
    ]


def test_restore_leaves_declared_excluded_files_alone(tmp_path: Path):
    """The ownership contract: restore deletes the turn's debris and
    restores what it captured, and never destroys what it declared it
    could not capture. A blanket `git clean -fdx` broke the last part.
    """
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024,
        max_extra_total_bytes=8 * 1024,
    )
    before = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    # The turn: an artifact appears, a captured ignored file changes, an
    # uncaptured one changes too.
    (repo / "artifact.txt").write_text("turn artifact\n", encoding="utf-8")
    (repo / "node_modules" / "build.out").write_text("build v2\n", encoding="utf-8")
    (repo / "node_modules" / "pkg" / "f0.bin").write_bytes(b"turn rewrote this\n")
    current = store.capture(
        session_id="s", turn_id="t1:undo-current", worktree_path=repo, phase="undo_current"
    )
    store.restore(before["snapshot_id"], expected_snapshot_id=current["snapshot_id"])
    # The turn's own untracked artifact is gone.
    assert not (repo / "artifact.txt").exists()
    # A captured ignored file round-trips.
    assert (repo / "node_modules" / "build.out").read_text(encoding="utf-8") == "build v1\n"
    # A file the ledger declared it could not capture is left exactly as
    # the turn left it -- neither restored nor destroyed.
    assert (repo / "node_modules" / "pkg" / "f0.bin").read_bytes() == b"turn rewrote this\n"
    assert all((repo / "node_modules" / "pkg" / f"f{i}.bin").exists() for i in range(6))


def test_restore_removes_empty_dirs_the_turn_created(tmp_path: Path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    before = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    nested = repo / "build" / "deep"
    nested.mkdir(parents=True)
    (nested / "out.txt").write_text("built\n", encoding="utf-8")
    current = store.capture(
        session_id="s", turn_id="t1:undo-current", worktree_path=repo, phase="undo_current"
    )
    store.restore(before["snapshot_id"], expected_snapshot_id=current["snapshot_id"])
    assert not (repo / "build").exists()


def test_guard_ignores_churn_in_files_the_capture_declined(tmp_path: Path):
    """An `npm install` between two turns must not refuse an undo.

    The guard's scope is what restore can TOUCH. A file the manifest
    declared it could not capture is left alone by restore (ownership),
    so a change to it cannot be discarded by a restore — and must not
    block one.
    """
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024,
        max_extra_total_bytes=8 * 1024,
    )
    manifest = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    assert manifest["excluded_files"]
    # Machine churn confined to the excluded set.
    for index in range(6):
        (repo / "node_modules" / "pkg" / f"f{index}.bin").write_bytes(b"reinstalled\n")
    (repo / "node_modules" / "pkg" / "f0.bin").unlink()
    assert store.matches(manifest["snapshot_id"])
    store.restore(
        manifest["snapshot_id"],
        expected_snapshot_id=manifest["snapshot_id"],
    )
    # Untouched, as ownership promises.
    assert (repo / "node_modules" / "pkg" / "f0.bin").exists() is False


def test_guard_still_catches_a_new_file_restore_would_delete(tmp_path: Path):
    """The narrowing must not open a hole: a file that was NOT in the
    snapshot is exactly what restore deletes as debris, so appearing one
    has to trip the guard."""
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024,
        max_extra_total_bytes=8 * 1024,
    )
    manifest = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    # A human's new source file, not an excluded artifact.
    (repo / "handwritten.py").write_text("mine\n", encoding="utf-8")
    assert not store.matches(manifest["snapshot_id"])
    with pytest.raises(SnapshotRestoreConflict):
        store.restore(
            manifest["snapshot_id"],
            expected_snapshot_id=manifest["snapshot_id"],
        )


def test_guard_still_catches_tracked_and_captured_edits(tmp_path: Path):
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024,
        max_extra_total_bytes=8 * 1024,
    )
    manifest = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    assert store.matches(manifest["snapshot_id"])
    (repo / "tracked.txt").write_text("external\n", encoding="utf-8")
    assert not store.matches(manifest["snapshot_id"])
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    # A CAPTURED ignored file is owned by restore, so it stays in scope.
    assert store.matches(manifest["snapshot_id"])
    (repo / "node_modules" / "build.out").write_text("build v2\n", encoding="utf-8")
    assert not store.matches(manifest["snapshot_id"])
