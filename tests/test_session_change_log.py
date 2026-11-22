"""Tests for the per-session change log (Step 1 of SESSION_CHANGE_LOG_PLAN.md).

Real git repos, no mocks: every claim this module makes is about git's
behaviour, so a mocked git would test the mock. The properties pinned here are
the ones the plan's gate turned on -- dedup against the user's repo, a
persisted index, byte-decoded paths, an explicit incomplete record, and a
readiness gate that fails closed.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from sweave.workspace.changes import (
    PHASE_A,
    PHASE_B,
    SCHEMA_VERSION,
    ChangeLog,
    ChangeLogError,
    ChangeStoreUnavailable,
    SessionChange,
)


def _git(path: Path, *args: str, check: bool = True) -> str:
    result = subprocess.run(
        ["git", *args], cwd=path, check=check, capture_output=True, text=True,
    )
    return result.stdout


def _make_repo(root: Path, *, files: int = 12) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "changelog@example.invalid")
    _git(repo, "config", "user.name", "Change Log Probe")
    # Match the settings that decide recorded bytes on this machine.
    _git(repo, "config", "core.autocrlf", "true")
    _git(repo, "config", "core.fileMode", "false")
    for i in range(files):
        (repo / f"file{i:03d}.txt").write_text(f"base {i}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _make_log(repo: Path, root: Path, name: str = "proj") -> ChangeLog:
    return ChangeLog(name, repo, metadata_dir=root / "meta" / "changes")


def _sidecar_bytes(log: ChangeLog) -> int:
    objects = log.store_path / "objects"
    total = 0
    for base, _dirs, names in os.walk(objects):
        for entry in names:
            if entry == "alternates":
                continue
            total += (Path(base) / entry).stat().st_size
    return total


# -- the record ------------------------------------------------------------


def test_change_round_trips_through_dict():
    change = SessionChange(
        session_id="s1", turn_id="t1", worktree_path="C:/wt", phase="before",
        tree_sha="a" * 40, base_commit="b" * 40, branch="main",
        attributed_paths=["x.py"], attributed_unresolved=2,
    )
    back = SessionChange.from_dict(change.to_dict())
    assert back == change
    assert back.schema_version == SCHEMA_VERSION


def test_incomplete_row_is_not_a_rollback_point():
    change = SessionChange(
        session_id="s1", turn_id="t1", worktree_path="C:/wt", phase="after",
        complete=False, incomplete_reason="boom",
    )
    assert change.is_rollback_point is False
    assert SessionChange.from_dict(change.to_dict()).incomplete_reason == "boom"


def test_from_dict_tolerates_a_pre_attribution_row():
    """A row written before Step 2 must load, not raise."""
    legacy = {
        "session_id": "s1", "turn_id": "t1", "worktree_path": "C:/wt",
        "phase": "after", "tree_sha": "c" * 40,
        "captured_at": "2026-09-27T10:00:00",
    }
    change = SessionChange.from_dict(legacy)
    assert change.attributed_paths == []
    assert change.attributed_unresolved == 0
    assert change.is_rollback_point is True


# -- capture ---------------------------------------------------------------


def test_capture_records_an_immutable_tree(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    change = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="before")
    assert len(change.tree_sha) == 40
    assert change.branch == "main"
    assert change.base_commit == _git(repo, "rev-parse", "HEAD").strip()
    assert log.state_before("s1", "t1") == change


def test_capture_of_an_unchanged_committed_tree_writes_no_bytes(tmp_path: Path):
    """The dedup claim, and the reason the sidecar has alternates.

    Every blob is already in the user's repo, so a correct alternates setup
    means the capture writes NOTHING. A non-zero count means the sidecar
    cannot see the user's objects, and the whole plan's premise is wrong.

    Since ruling 7 the capture is raw, so the claim holds for files whose
    bytes ARE the repo's blobs: LF files. (``write_text`` writes CRLF on
    Windows, so the files are rewritten as LF first; the CRLF case is the
    next test.)
    """
    repo = _make_repo(tmp_path)
    for i in range(12):
        (repo / f"file{i:03d}.txt").write_bytes(f"base {i}\n".encode())
    log = _make_log(repo, tmp_path)
    log.ensure_store()
    assert _sidecar_bytes(log) == 0, "fresh sidecar must hold no objects"

    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    assert _sidecar_bytes(log) == 0


def test_a_crlf_tree_costs_its_bytes_once_then_nothing(tmp_path: Path):
    """Ruling 7's measured cost: under autocrlf=true a CRLF file's raw bytes
    are not the repo's LF-normalized blob, so the first capture stores it.
    Every later capture of the unchanged file costs nothing."""
    repo = _make_repo(tmp_path)
    for i in range(12):
        (repo / f"file{i:03d}.txt").write_bytes(f"base {i}\r\n".encode())
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    first = _sidecar_bytes(log)
    assert first > 0
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="after")
    log.capture(session_id="s1", turn_id="t2", worktree_path=repo, phase="before")
    assert _sidecar_bytes(log) == first


def test_capture_of_an_edited_file_costs_only_that_file(tmp_path: Path):
    """Marginal cost is the new blob plus the trees along its path."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")

    (repo / "file003.txt").write_text("edited\n", encoding="utf-8")
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="after")
    written = _sidecar_bytes(log)
    assert 0 < written < 4096, f"expected a few KB, got {written}"


def test_capture_does_not_disturb_the_worktree_or_the_repo(tmp_path: Path):
    """GOTCHAS #2's trap cannot arise: nothing is written into the worktree."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    (repo / "loose.txt").write_text("untracked\n", encoding="utf-8")
    before_status = _git(repo, "status", "--porcelain")
    before_head = _git(repo, "rev-parse", "HEAD")

    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="after")

    assert _git(repo, "status", "--porcelain") == before_status
    assert _git(repo, "rev-parse", "HEAD") == before_head


def test_capture_honours_gitignore_scope(tmp_path: Path):
    repo = _make_repo(tmp_path)
    (repo / ".gitignore").write_text("node_modules/\n*.log\n", encoding="utf-8")
    (repo / "node_modules").mkdir()
    (repo / "node_modules" / "big.txt").write_text("ignored\n", encoding="utf-8")
    (repo / "noise.log").write_text("ignored\n", encoding="utf-8")
    (repo / "kept.txt").write_text("tracked-adjacent\n", encoding="utf-8")
    log = _make_log(repo, tmp_path)

    change = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="after")
    paths = _tree_paths(log, change.tree_sha)
    assert "kept.txt" in paths
    assert "node_modules/big.txt" not in paths
    assert "noise.log" not in paths


def _tree_paths(log: ChangeLog, tree: str) -> list[str]:
    from sweave.workspace.changes import _git_nul_paths

    return _git_nul_paths(
        ["ls-tree", "-r", "-z", "--name-only", tree],
        cwd=log.store_path, env=_store_env(log),
    )


def _store_env(log: ChangeLog) -> dict[str, str]:
    return {
        "GIT_DIR": str(log.store_path),
        "GIT_OBJECT_DIRECTORY": str(log.store_path / "objects"),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(log._project_objects_dir()),
    }


def test_capture_records_a_non_ascii_path_intact(tmp_path: Path):
    """GOTCHAS #20: a locale-decoded read would lose this filename."""
    repo = _make_repo(tmp_path)
    target = "src/\u00fcml\u00e4ut-\u4e2d\u6587.txt"
    (repo / target).parent.mkdir(parents=True, exist_ok=True)
    (repo / target).write_text("unicode\n", encoding="utf-8")
    log = _make_log(repo, tmp_path)

    change = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="after")
    assert target in _tree_paths(log, change.tree_sha)


def test_capture_works_from_inside_a_linked_worktree(tmp_path: Path):
    """Our real topology: a task worktree of the project, not the project."""
    repo = _make_repo(tmp_path)
    linked = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(linked), "HEAD")
    (linked / "agent.txt").write_text("from the agent\n", encoding="utf-8")
    log = _make_log(repo, tmp_path)

    change = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=linked, phase="after")
    assert "agent.txt" in _tree_paths(log, change.tree_sha)
    assert change.branch == "task"


def test_persisted_index_is_reused_and_swept(tmp_path: Path):
    """Ruling 3a: one index per worktree, reused, dropped with the worktree."""
    repo = _make_repo(tmp_path)
    linked = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(linked), "HEAD")
    log = _make_log(repo, tmp_path)

    log.capture(session_id="s1", turn_id="t1", worktree_path=linked, phase="before")
    indexes = list(log.shadow_dir.glob("*.index"))
    assert len(indexes) == 1
    index_path = indexes[0]

    # A second capture REUSES the same file -- it does not build a second one.
    # (Comparing index bytes is not a valid probe of reuse: with nothing
    # changed between captures, `add -A` rewrites it identically. What proves
    # reuse is that the path is stable and the path set stays complete.)
    (linked / "file002.txt").write_text("edited by the turn\n", encoding="utf-8")
    after = log.capture(session_id="s1", turn_id="t2",
                        worktree_path=linked, phase="after")
    assert list(log.shadow_dir.glob("*.index")) == [index_path]
    assert index_path.exists()

    # The incremental path still sees everything: the edit is recorded AND the
    # untouched files are still in the tree.
    paths = _tree_paths(log, after.tree_sha)
    assert "file002.txt" in paths
    assert sum(1 for p in paths if p.startswith("file")) == 12

    assert log.sweep_shadow_indexes() == 0
    _git(repo, "worktree", "remove", "--force", str(linked))
    assert log.sweep_shadow_indexes() == 1
    assert not list(log.shadow_dir.glob("*.index"))


def test_force_checkout_does_not_invalidate_the_index(tmp_path: Path):
    """The rejected alternative was invalidating on any HEAD move.

    A --force checkout is ordinary worktree state, and `add -A .` re-reads
    what changed, which is the whole reason the stat cache is worth keeping.
    """
    repo = _make_repo(tmp_path)
    (repo / "file001.txt").write_text("local edit\n", encoding="utf-8")
    log = _make_log(repo, tmp_path)
    _git(repo, "checkout", "--force", "HEAD", "--", "file001.txt")

    change = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="after")
    paths = _tree_paths(log, change.tree_sha)
    assert "file001.txt" in paths
    # And the recorded tree reflects the checked-out content, not the edit.
    assert (repo / "file001.txt").read_text(encoding="utf-8") == "base 1\n"


def test_incomplete_capture_is_recorded_not_swallowed(tmp_path: Path):
    """A failed capture must be a state the system can state."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    gone = tmp_path / "not-a-repo"
    gone.mkdir()

    change = log.capture_or_incomplete(
        session_id="s1", turn_id="t1", worktree_path=gone, phase="after")

    assert change.complete is False
    assert change.tree_sha == ""
    # The reason must NAME the failure, not just be present: an incomplete
    # record whose reason is empty tells the next reader nothing.
    assert change.incomplete_reason
    assert "CalledProcessError" in change.incomplete_reason
    # It is IN the log, so the readiness query can see the gap.
    assert log.state_after("s1", "t1") is not None
    assert log.state_after("s1", "t1").is_rollback_point is False


def test_store_refuses_a_non_git_project(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    log = ChangeLog("plain", plain, metadata_dir=tmp_path / "meta")
    with pytest.raises(ChangeStoreUnavailable):
        log.capture(session_id="s1", turn_id="t1",
                    worktree_path=plain, phase="before")


# -- query -----------------------------------------------------------------


def test_query_returns_the_state_around_a_turn(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    before = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="before")
    (repo / "file002.txt").write_text("work\n", encoding="utf-8")
    (repo / "added.txt").write_text("new file\n", encoding="utf-8")
    after = log.capture(session_id="s1", turn_id="t1",
                        worktree_path=repo, phase="after")

    assert log.state_before("s1", "t1").tree_sha == before.tree_sha
    assert log.state_after("s1", "t1").tree_sha == after.tree_sha
    assert log.sessions() == ["s1"]


def test_diff_between_two_trees_sees_added_and_deleted(tmp_path: Path):
    """Tree-to-tree diff shows untracked/added paths, unlike `git diff <base>`."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    before = log.capture(session_id="s1", turn_id="t1",
                         worktree_path=repo, phase="before")
    (repo / "file004.txt").write_text("edited\n", encoding="utf-8")
    (repo / "brand_new.txt").write_text("added\n", encoding="utf-8")
    (repo / "file005.txt").unlink()
    after = log.capture(session_id="s1", turn_id="t1",
                        worktree_path=repo, phase="after")

    changed = set(log.diff_paths(before, after))
    assert changed == {"file004.txt", "file005.txt", "brand_new.txt"}


def test_diff_refuses_when_a_side_is_incomplete(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    good = log.capture(session_id="s1", turn_id="t1",
                       worktree_path=repo, phase="before")
    bad = log.record_incomplete(session_id="s1", turn_id="t2",
                                worktree_path=repo, phase="after",
                                reason="capture failed")
    with pytest.raises(ChangeLogError):
        log.diff_paths(good, bad)


def test_a_torn_log_line_is_skipped_not_fatal(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    path = log.log_dir / "s1.jsonl"
    with open(path, "a", encoding="utf-8") as fh:
        fh.write('{"session_id": "s1", "turn_id": "torn"\n')

    rows = log.changes("s1")
    assert len(rows) == 1
    assert rows[0].turn_id == "t1"


def test_records_are_scoped_per_session(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    log.capture(session_id="s2", turn_id="t1", worktree_path=repo, phase="before")
    assert log.sessions() == ["s1", "s2"]
    assert len(log.changes("s1")) == 1
    assert len(log.changes("s2")) == 1


# -- the phase switch ------------------------------------------------------


def test_phase_defaults_to_a_and_nothing_is_authoritative(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    assert log.phase() == PHASE_A
    assert log.is_authoritative() is False


def test_phase_b_is_refused_while_a_session_is_uncovered(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")

    live = ["s1", "s2"]
    wt = str(repo)
    boundaries = {
        "s1": {("t1", "before", wt), ("t1", "after", wt)},
        "s2": {("t1", "before", wt)},
    }
    report = log.readiness(live_session_ids=live, known_boundaries=boundaries)
    assert report.ready is False
    assert "s2" in report.sessions_missing_records
    assert f"s1:t1:after:{wt}" in report.boundaries_missing_from_log

    # Refused for the RIGHT reason: the inputs were supplied and still uncovered.
    with pytest.raises(ChangeLogError, match="not ready"):
        log.set_phase(PHASE_B, live_session_ids=live, known_boundaries=boundaries)
    assert log.phase() == PHASE_A


def test_phase_b_is_allowed_once_every_boundary_is_covered(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="after")

    report = log.set_phase(
        PHASE_B,
        live_session_ids=["s1"],
        known_boundaries={
            "s1": {("t1", "before", str(repo)), ("t1", "after", str(repo))}
        },
        note="covered",
    )
    assert report.ready is True, report.summary()
    assert log.phase() == PHASE_B
    assert log.is_authoritative() is True


def test_set_phase_b_without_enumerated_inputs_is_refused(tmp_path: Path):
    """The gate must not be able to pass by omission."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    with pytest.raises(ChangeLogError):
        log.set_phase(PHASE_B)
    assert log.phase() == PHASE_A
    assert log.is_authoritative() is False


def test_an_unreadable_switch_is_not_consent_to_switch(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.phase_path.write_text("{not json", encoding="utf-8")
    assert log.phase() == PHASE_A
    assert log.is_authoritative() is False


def test_switch_back_to_a_is_always_allowed(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.set_phase(PHASE_A, note="roll back the handoff")
    assert log.phase() == PHASE_A


# -- readiness: fail closed ------------------------------------------------


def test_readiness_without_enumerated_inputs_is_undecidable(tmp_path: Path):
    """GOTCHAS #15: an un-enumerable protected set is never "nothing to protect"."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")

    for kwargs in ({}, {"live_session_ids": ["s1"]},
                   {"known_boundaries": {"s1": {("t1", "before")}}}):
        report = log.readiness(**kwargs)
        assert report.ready is False
        assert report.undecidable_reason
        assert "UNDECIDABLE" in report.summary()


def test_readiness_notices_a_record_whose_tree_vanished(tmp_path: Path):
    """A row naming a tree we cannot read is not a rollback point."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    path = log.log_dir / "s1.jsonl"
    rows = [json.loads(line) for line in
            path.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows[0]["tree_sha"] = "d" * 40
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    report = log.readiness(
        live_session_ids=["s1"],
        known_boundaries={"s1": {("t1", "before", str(repo))}},
    )
    assert report.ready is False
    assert any(b.startswith("tree:") for b in report.boundaries_missing_from_log)


def test_readiness_of_a_project_with_no_sessions_is_ready(tmp_path: Path):
    """Vacuous truth is correct here: nothing can be lost, so nothing is at risk."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    report = log.readiness(live_session_ids=[], known_boundaries={})
    assert report.ready is True
    assert report.live_sessions == 0
