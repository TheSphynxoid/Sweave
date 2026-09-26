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
# Scope: gitignored is out of scope; caps apply to in-scope untracked
# (user ruling 2026-09-26). Restore is the inverse, by ownership.
# ---------------------------------------------------------------------------


def _repo(tmp_path: Path, gitignore: str = "") -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "snapshot@example.invalid")
    _git(repo, "config", "user.name", "Snapshot Probe")
    (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "base")
    return repo


def _repo_with_ignored_payload(tmp_path: Path) -> Path:
    """An ignored tree, plus one SMALL ignored file (npm's in-tree
    lockfile shape) -- the churn that must never block an undo."""
    repo = _repo(tmp_path, gitignore="node_modules/\n")
    payload = repo / "node_modules" / "pkg"
    payload.mkdir(parents=True)
    for index in range(6):
        (payload / f"f{index}.bin").write_bytes(b"x" * 4096)
    (repo / "node_modules" / "build.out").write_text("build v1\n", encoding="utf-8")
    (repo / "node_modules" / ".package-lock.json").write_text("{}\n", encoding="utf-8")
    return repo


def _repo_with_untracked_payload(tmp_path: Path) -> Path:
    """Untracked and NOT ignored: in scope, so the caps apply to it."""
    repo = _repo(tmp_path, gitignore="")
    payload = repo / "generated"
    payload.mkdir()
    for index in range(6):
        (payload / f"f{index}.bin").write_bytes(b"x" * 4096)
    (repo / "notes.md").write_text("turn note\n", encoding="utf-8")
    return repo


def test_gitignored_entries_are_out_of_scope_entirely(tmp_path: Path):
    """One rule, stated once: the ledger covers what git tracks plus
    what git does not ignore. No partial admission of an ignored tree."""
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    manifest = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    # Nothing from the ignored tree was copied -- not even the 10-byte
    # file, which under a per-file budget would have qualified.
    assert not any("node_modules" in path for path in manifest["files"])
    assert manifest["untracked_files"] == []
    assert manifest["excluded_files"] == []
    assert manifest["out_of_scope"]["reason"] == "gitignored"
    assert manifest["out_of_scope"]["count"] == 8
    assert manifest["out_of_scope"]["bytes"] > 0
    files_dir = store.root / manifest["snapshot_id"] / "files"
    assert not (files_dir / "node_modules").exists()


def test_restore_never_touches_a_gitignored_path(tmp_path: Path):
    """Ignored state is not a target of ours in either direction: undo
    does not revert a change to it, and undo does not destroy it.

    The declared gap, stated here rather than discovered later: undo
    does not BRING BACK an ignored file the turn deleted. It was never
    copied, so there is nothing to restore -- which is the accepted
    trade for gitignored being out of scope.
    """
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    before = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    # The turn rewrites the build output and deletes one artifact.
    (repo / "node_modules" / "build.out").write_text("build v2\n", encoding="utf-8")
    (repo / "node_modules" / ".package-lock.json").write_text('{"v":2}\n', encoding="utf-8")
    (repo / "node_modules" / "pkg" / "f0.bin").unlink()
    current = store.capture(
        session_id="s", turn_id="t1:undo-current", worktree_path=repo, phase="undo_current"
    )
    store.restore(before["snapshot_id"], expected_snapshot_id=current["snapshot_id"])
    # Not reverted: the turn's version stands.
    assert (repo / "node_modules" / "build.out").read_text(encoding="utf-8") == "build v2\n"
    # Not destroyed: the surviving artifacts are all still there.
    assert (repo / "node_modules" / ".package-lock.json").exists()
    assert all(
        (repo / "node_modules" / "pkg" / f"f{i}.bin").exists() for i in (1, 2, 3, 4, 5)
    )
    # Declared gap: not brought back, because it was never captured.
    assert not (repo / "node_modules" / "pkg" / "f0.bin").exists()


def test_install_churn_does_not_block_an_undo(tmp_path: Path):
    """The false positive that motivated scoping the guard: an install
    between two turns rewrites artifacts, including SMALL ones like
    npm's in-tree lockfile, and must not refuse the undo."""
    repo = _repo_with_ignored_payload(tmp_path)
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    manifest = store.capture(
        session_id="s", turn_id="t1", worktree_path=repo, phase="before"
    )
    for index in range(6):
        (repo / "node_modules" / "pkg" / f"f{index}.bin").write_bytes(b"reinstalled\n")
    (repo / "node_modules" / ".package-lock.json").write_text(
        '{"lockfileVersion":3}\n', encoding="utf-8"
    )
    (repo / "node_modules" / "pkg" / "f0.bin").unlink()
    assert store.matches(manifest["snapshot_id"])
    store.restore(
        manifest["snapshot_id"], expected_snapshot_id=manifest["snapshot_id"]
    )


def test_capture_excludes_over_cap_untracked_and_declares_them(tmp_path: Path):
    repo = _repo_with_untracked_payload(tmp_path)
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
    excluded = {item["path"]: item for item in manifest["excluded_files"]}
    assert "generated/f0.bin" in excluded
    assert excluded["generated/f0.bin"]["reason"] == "over_file_cap"
    assert excluded["generated/f0.bin"]["bytes"] == 4096
    assert not any(path.startswith("generated/") for path in manifest["files"])
    assert sorted(manifest["tracked_files"]) == [".gitignore", "tracked.txt"]
    # A small in-scope file still fits and is captured.
    assert "notes.md" in manifest["untracked_files"]
    assert manifest["policy"]["excluded_count"] == 6
    files_dir = store.root / manifest["snapshot_id"] / "files"
    assert not (files_dir / "generated").exists()


def test_capture_budget_exclusion_is_deterministic(tmp_path: Path):
    repo = _repo_with_untracked_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024 * 1024,
        max_extra_total_bytes=9 * 1024,
    )
    first = store.capture(session_id="s", turn_id="t1", worktree_path=repo, phase="before")
    second = store.capture(session_id="s", turn_id="t2", worktree_path=repo, phase="before")
    assert first["files"] == second["files"]
    assert first["excluded_files"] == second["excluded_files"]
    # notes.md + f0 + f1 fit the 9KB budget; the rest do not.
    assert [i["path"] for i in first["excluded_files"]] == [
        f"generated/f{index}.bin" for index in (2, 3, 4, 5)
    ]
    assert {i["reason"] for i in first["excluded_files"]} == {"over_budget"}


def test_default_caps_are_high_enough_for_ordinary_work(tmp_path: Path):
    """A budget tight enough to bite on normal work is a budget that
    silently eats undo points; the caps are a last-resort valve."""
    from sweave.workspace.snapshots import (
        DEFAULT_LEDGER_BYTE_BUDGET,
        DEFAULT_MAX_EXTRA_FILE_BYTES,
        DEFAULT_MAX_EXTRA_TOTAL_BYTES,
    )

    assert DEFAULT_MAX_EXTRA_FILE_BYTES >= 64 * 1024 * 1024
    assert DEFAULT_MAX_EXTRA_TOTAL_BYTES >= 1024 * 1024 * 1024
    assert DEFAULT_LEDGER_BYTE_BUDGET >= 4 * 1024 * 1024 * 1024


def test_restore_leaves_declared_excluded_files_alone(tmp_path: Path):
    repo = _repo_with_untracked_payload(tmp_path)
    store = WorktreeSnapshotStore(
        repo,
        root=tmp_path / "snapshots",
        protect_main=False,
        max_extra_file_bytes=1024,
        max_extra_total_bytes=8 * 1024,
    )
    before = store.capture(session_id="s", turn_id="t1", worktree_path=repo, phase="before")
    (repo / "artifact.txt").write_text("turn artifact\n", encoding="utf-8")
    (repo / "notes.md").write_text("turn note v2\n", encoding="utf-8")
    (repo / "generated" / "f0.bin").write_bytes(b"turn rewrote this\n")
    current = store.capture(
        session_id="s", turn_id="t1:undo-current", worktree_path=repo, phase="undo_current"
    )
    store.restore(before["snapshot_id"], expected_snapshot_id=current["snapshot_id"])
    # The turn's own untracked artifact is gone.
    assert not (repo / "artifact.txt").exists()
    # A captured in-scope file round-trips.
    assert (repo / "notes.md").read_text(encoding="utf-8") == "turn note\n"
    # A file the ledger declared it could not capture is left as the turn
    # left it -- neither restored nor destroyed.
    assert (repo / "generated" / "f0.bin").read_bytes() == b"turn rewrote this\n"
    assert all((repo / "generated" / f"f{i}.bin").exists() for i in range(6))


def test_restore_removes_empty_dirs_the_turn_created(tmp_path: Path):
    repo = _repo(tmp_path)
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    before = store.capture(session_id="s", turn_id="t1", worktree_path=repo, phase="before")
    nested = repo / "build" / "deep"
    nested.mkdir(parents=True)
    (nested / "out.txt").write_text("built\n", encoding="utf-8")
    current = store.capture(
        session_id="s", turn_id="t1:undo-current", worktree_path=repo, phase="undo_current"
    )
    store.restore(before["snapshot_id"], expected_snapshot_id=current["snapshot_id"])
    assert not (repo / "build").exists()


def test_guard_still_catches_a_new_file_restore_would_delete(tmp_path: Path):
    """The narrowing must not open a hole: a file that was NOT in the
    snapshot is what restore deletes as debris, so appearing one has to
    trip the guard."""
    repo = _repo_with_untracked_payload(tmp_path)
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    manifest = store.capture(session_id="s", turn_id="t1", worktree_path=repo, phase="before")
    (repo / "handwritten.py").write_text("mine\n", encoding="utf-8")
    assert not store.matches(manifest["snapshot_id"])
    with pytest.raises(SnapshotRestoreConflict):
        store.restore(manifest["snapshot_id"], expected_snapshot_id=manifest["snapshot_id"])


def test_guard_still_catches_tracked_and_captured_edits(tmp_path: Path):
    repo = _repo_with_untracked_payload(tmp_path)
    store = WorktreeSnapshotStore(repo, root=tmp_path / "snapshots", protect_main=False)
    manifest = store.capture(session_id="s", turn_id="t1", worktree_path=repo, phase="before")
    assert store.matches(manifest["snapshot_id"])
    (repo / "tracked.txt").write_text("external\n", encoding="utf-8")
    assert not store.matches(manifest["snapshot_id"])
    (repo / "tracked.txt").write_text("base\n", encoding="utf-8")
    assert store.matches(manifest["snapshot_id"])
    # A CAPTURED in-scope file is owned by restore, so it stays in scope.
    (repo / "notes.md").write_text("edited by a human\n", encoding="utf-8")
    assert not store.matches(manifest["snapshot_id"])
