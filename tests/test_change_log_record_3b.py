"""Change-log Step 3b.1: what a row records (SESSION_CHANGE_LOG_PLAN.md).

Three things the 3b audit found the Step 1 record could not do, plus the
ruling-7 capture mode:

* **Raw capture** (ruling 7): a CRLF file and an LF file with the same text
  must record DIFFERENT blobs, or no restore can put the right bytes back.
* **The real index** (ruling 6): ``index_tree`` records what was staged, so
  an undo can put staged-vs-unstaged back.
* **Child worktrees** reach the log, and readiness / boundary tell two
  worktrees of one turn apart instead of passing on the chat tree's rows.

Real git, no mocks, for the reason the Step 1 suite gives: every claim here is
about git's behaviour.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sweave.workspace.changes import (
    CAPTURE_MODE_RAW,
    ChangeLog,
    ChangeLogError,
)


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    ).stdout


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "record@example.invalid")
    _git(repo, "config", "user.name", "Record Probe")
    _git(repo, "config", "core.autocrlf", "true")
    (repo / "seed.txt").write_bytes(b"seed\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _log(repo: Path, root: Path) -> ChangeLog:
    return ChangeLog("proj", repo, metadata_dir=root / "meta" / "changes")


def _tree_blobs(log: ChangeLog, tree: str) -> dict[str, str]:
    env_out = subprocess.run(
        ["git", "--git-dir", str(log.store_path), "ls-tree", "-r", "-z", tree],
        check=True, capture_output=True,
        env={**__import__("os").environ,
             "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(log._project_objects_dir())},
    ).stdout
    out: dict[str, str] = {}
    for entry in env_out.split(b"\0"):
        if not entry:
            continue
        meta, path = entry.split(b"\t", 1)
        out[path.decode("utf-8")] = meta.split()[2].decode()
    return out


# -- raw capture (ruling 7) -------------------------------------------------


def test_crlf_and_lf_files_with_the_same_text_record_different_blobs(tmp_path):
    """Under autocrlf=true a normalized capture gives both the SAME blob, and
    then no restore can tell which bytes were on disk."""
    repo = _make_repo(tmp_path)
    (repo / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    (repo / "lf.txt").write_bytes(b"a\nb\n")
    log = _log(repo, tmp_path)
    change = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="before")
    blobs = _tree_blobs(log, change.tree_sha)
    assert blobs["crlf.txt"] != blobs["lf.txt"]
    assert change.capture_mode == CAPTURE_MODE_RAW


def test_a_repo_info_attributes_file_records_an_incomplete_boundary(tmp_path):
    """The raw flags cannot switch off $GIT_COMMON_DIR/info/attributes, so a
    row captured under one could restore wrong bytes: fail closed instead."""
    repo = _make_repo(tmp_path)
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "attributes").write_text("*.txt text\n", encoding="utf-8")
    log = _log(repo, tmp_path)
    change = log.capture_or_incomplete(session_id="s1", turn_id="t1",
                                       worktree_path=repo, phase="before")
    assert change.complete is False
    assert "info/attributes" in (change.incomplete_reason or "")


def test_a_raw_capture_does_not_reuse_a_normalized_shadow_index(tmp_path):
    """The shadow index is keyed by capture mode: a normalized index's stat
    cache would keep serving the normalized blob for an unchanged file."""
    repo = _make_repo(tmp_path).resolve()
    git_dir = str(repo / ".git")
    assert ChangeLog._shadow_key(repo, git_dir, mode=CAPTURE_MODE_RAW) != (
        ChangeLog._shadow_key(repo, git_dir, mode="")
    )


# -- the real index (ruling 6) ----------------------------------------------


def test_index_tree_records_what_was_staged(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "seed.txt").write_bytes(b"staged\n")
    _git(repo, "add", "seed.txt")
    (repo / "seed.txt").write_bytes(b"staged then edited\n")
    log = _log(repo, tmp_path)
    change = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="before")
    assert change.index_tree
    staged = _tree_blobs(log, change.index_tree)["seed.txt"]
    on_disk = _tree_blobs(log, change.tree_sha)["seed.txt"]
    assert staged == _git(repo, "rev-parse", ":seed.txt").strip()
    assert staged != on_disk


def test_recording_the_index_does_not_touch_the_real_index(tmp_path):
    """write-tree rewrites the index it reads (cache-tree), so it must read a
    copy: a capture never writes into the user's .git."""
    repo = _make_repo(tmp_path)
    index = repo / ".git" / "index"
    before = index.read_bytes()
    _log(repo, tmp_path).capture(session_id="s1", turn_id="t1",
                                 worktree_path=repo, phase="before")
    assert index.read_bytes() == before


def test_created_rides_on_the_row(tmp_path):
    repo = _make_repo(tmp_path)
    log = _log(repo, tmp_path)
    change = log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                         phase="before", created=True)
    assert change.created is True
    assert log.changes("s1")[0].created is True


# -- per-worktree boundary and readiness ------------------------------------


def _two_worktrees(tmp_path: Path) -> tuple[Path, Path, ChangeLog]:
    repo = _make_repo(tmp_path)
    child = tmp_path / "child"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(child), "HEAD")
    return repo, child, _log(repo, tmp_path)


def test_boundary_refuses_to_guess_between_two_worktrees(tmp_path):
    repo, child, log = _two_worktrees(tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    log.capture(session_id="s1", turn_id="t1", worktree_path=child, phase="before")
    with pytest.raises(ChangeLogError, match="worktree"):
        log.boundary("s1", "t1", "before")
    picked = log.boundary("s1", "t1", "before", worktree_path=child)
    assert picked is not None
    assert Path(picked.worktree_path) == child.resolve()


def test_readiness_is_not_ready_when_only_a_child_is_missing(tmp_path):
    """The audit's finding 2: keyed on (turn, phase), the chat tree's rows
    satisfied every pair, so a session missing its children read as ready."""
    repo, child, log = _two_worktrees(tmp_path)
    for phase in ("before", "after"):
        log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase=phase)
    known = {
        "s1": {
            ("t1", "before", str(repo)), ("t1", "after", str(repo)),
            ("t1", "before", str(child)), ("t1", "after", str(child)),
        }
    }
    report = log.readiness(live_session_ids=["s1"], known_boundaries=known)
    assert report.ready is False
    assert any(str(child.resolve()) in b or str(child) in b
               for b in report.boundaries_missing_from_log)

    for phase in ("before", "after"):
        log.capture(session_id="s1", turn_id="t1", worktree_path=child, phase=phase)
    assert log.readiness(live_session_ids=["s1"], known_boundaries=known).ready


def test_a_row_written_before_raw_capture_does_not_count(tmp_path):
    """Ruling 7: a normalized row cannot be restored byte-exactly, so it is
    not coverage. Nothing read it in Phase A, so nothing is lost."""
    repo = _make_repo(tmp_path)
    log = _log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    path = log.log_dir / "s1.jsonl"
    row = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    row.pop("capture_mode", None)
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    report = log.readiness(
        live_session_ids=["s1"],
        known_boundaries={"s1": {("t1", "before", str(repo))}},
    )
    assert report.ready is False


def test_reconcile_across_capture_modes_is_incomplete(tmp_path):
    repo = _make_repo(tmp_path)
    log = _log(repo, tmp_path)
    before = log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                         phase="before")
    after = log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                        phase="after")
    before.capture_mode = ""
    rec = log.reconcile(before, after)
    assert rec.complete is False
    assert "mode" in (rec.incomplete_reason or "")


# -- child delegations write the log ----------------------------------------


@pytest.mark.asyncio
async def test_a_child_delegation_writes_before_and_after_rows(tmp_path):
    """The audit's finding 1: _capture_task_snapshot wrote the copy store
    only, so a log-backed undo could not roll a child back at all."""
    from sweave.runtime.delegation_store import Delegation, PerProjectDelegationStores
    from sweave.runtime.job_runner import JobRunner

    repo = _make_repo(tmp_path)
    child = tmp_path / "child"
    _git(repo, "worktree", "add", "-q", "-b", "sweave/c/backend", str(child), "HEAD")
    meta = tmp_path / "meta"
    runner = JobRunner(
        delegate_tool=MagicMock(),
        delegation_stores=PerProjectDelegationStores(),
        project_dir_resolver=lambda name: repo,
        change_log_dir_resolver=lambda name: meta / name / "changes",
    )
    delegation = Delegation(
        agent="backend",
        kind="task",
        parent_session_id="proj-s1",
        project_name="proj",
        worktree_path=str(child),
        branch="sweave/c/backend",
        chain_root_id="chat-turn-1",
    )
    trace = MagicMock()
    assert await runner._capture_task_snapshot(delegation, trace, "before", created=True)
    (child / "work.txt").write_bytes(b"done\n")
    assert await runner._capture_task_snapshot(delegation, trace, "after")

    log = ChangeLog("proj", repo, metadata_dir=meta / "proj" / "changes")
    rows = log.changes("proj-s1")
    assert [(r.turn_id, r.phase, r.created) for r in rows] == [
        ("chat-turn-1", "before", True),
        ("chat-turn-1", "after", False),
    ]
    assert all(Path(r.worktree_path) == child.resolve() for r in rows)
    assert all(r.complete and r.capture_mode == CAPTURE_MODE_RAW for r in rows)
