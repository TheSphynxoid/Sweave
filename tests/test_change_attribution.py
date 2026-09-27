"""Attribution + reconciliation (Step 2 of SESSION_CHANGE_LOG_PLAN.md).

The distinction under test is the one the plan is built on, so the tests are
arranged around it rather than around the code:

* **Attribution is a belief.** What the tool stream claims it touched.
* **The tree diff is the authority.** What actually changed.

Step 0 measured the gap that makes this necessary -- of 4 changed paths the
tool stream named 2, missing everything ``bash`` touched. Several tests here
pin that gap as a KNOWN, VISIBLE quantity (``unattributed``, ``pathless_writes``)
rather than pretending it away, because an attribution that claimed full
coverage would be the more dangerous artifact.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from sweave.chat.attribution import (
    NON_ATTRIBUTING_TOOLS,
    PATH_BEARING_WRITE_TOOLS,
    WRITE_TOOLS,
    TurnAttributor,
)
from sweave.chat.tools import tool_event
from sweave.workspace.changes import ChangeLog


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    )
    return result.stdout


def _make_repo(root: Path, files: int = 6) -> Path:
    repo = root / "repo"
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "attrib@example.invalid")
    _git(repo, "config", "user.name", "Attrib Probe")
    for i in range(files):
        (repo / f"f{i}.txt").write_text(f"base {i}\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def _make_log(repo: Path, root: Path) -> ChangeLog:
    return ChangeLog("proj", repo, metadata_dir=root / "meta" / "changes")


# -- attribution: which tools attribute ------------------------------------


def test_write_and_edit_attribute_their_path(tmp_path: Path):
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "write", {
        "status": "completed", "input": {"filePath": str(repo / "f0.txt")}}))
    a.observe(tool_event("c2", "edit", {
        "status": "completed", "input": {"filePath": str(repo / "f1.txt")}}))

    result = a.result()
    assert result.paths == {"f0.txt", "f1.txt"}
    assert result.unresolved == 0
    assert result.by_tool == {"write": {"f0.txt"}, "edit": {"f1.txt"}}


def test_read_only_tools_never_attribute(tmp_path: Path):
    """A path a tool READ is not a path it changed.

    Counting these would inflate the set with paths that appear in the diff
    for unrelated reasons, which makes attributed-vs-actual useless.
    """
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    for tool in sorted(NON_ATTRIBUTING_TOOLS):
        a.observe(tool_event("c", tool, {
            "status": "completed",
            "input": {"filePath": str(repo / "f0.txt"), "path": str(repo)},
        }))
    assert a.result().paths == set()
    assert a.result().pathless_writes == 0


def test_relative_paths_resolve_against_the_worktree(tmp_path: Path):
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "write", {
        "status": "completed", "input": {"filePath": "sub/dir/new.py"}}))
    assert a.result().paths == {"sub/dir/new.py"}


def test_a_path_outside_the_worktree_is_counted_not_kept(tmp_path: Path):
    """Ruling 3e: unresolvable paths are counted, never recorded.

    Keeping the raw string is how a ledger ends up naming something that is
    not there -- and a path set with a phantom in it is worse than a smaller
    honest one, because it cannot be trusted for the permission comparison.
    """
    repo = _make_repo(tmp_path)
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("x\n", encoding="utf-8")
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "write", {
        "status": "completed", "input": {"filePath": str(outside)}}))

    result = a.result()
    assert result.paths == set()
    assert result.unresolved == 1


def test_bash_is_the_measured_blind_spot_and_says_so(tmp_path: Path):
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "bash", {
        "status": "completed", "input": {"command": "echo hi > made.txt"}}))

    result = a.result()
    assert result.paths == set()
    assert result.pathless_writes == 1, (
        "a pathless write must be visible, not silent -- this is the gap "
        "reconciliation exists to cover"
    )


def test_bash_can_write_but_never_names_a_path(tmp_path: Path):
    """"Can write" and "says what it wrote" are different facts."""
    assert "bash" in WRITE_TOOLS, (
        "bash must reach the pathless counter, or the blind spot is invisible"
    )
    assert "bash" not in PATH_BEARING_WRITE_TOOLS
    assert "bash" not in NON_ATTRIBUTING_TOOLS


def test_a_pending_event_does_not_attribute(tmp_path: Path):
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "write", {
        "status": "pending", "input": {"filePath": str(repo / "f0.txt")}}))
    assert a.result().paths == set()


def test_an_errored_write_still_attributes(tmp_path: Path):
    """It ran, and it may have written before failing.

    Excluding errored writes would silently drop real changes from the
    record; the reconciliation diff is what catches an over-claim, not a
    guess about which errors wrote.
    """
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "write", {
        "status": "error", "error": "denied",
        "input": {"filePath": str(repo / "f0.txt")}}))
    assert a.result().paths == {"f0.txt"}


def test_both_wire_shapes_are_understood(tmp_path: Path):
    """opencode nests under `state`; the engine flattens.

    If only one is handled, attribution silently reads an empty input on one
    harness and appears to work on the other -- which is exactly the failure
    the reconciliation authority is there to catch, and it should not be the
    thing that catches it.
    """
    repo = _make_repo(tmp_path)
    flat = TurnAttributor(repo)
    flat.observe({"callID": "c1", "tool": "write", "status": "completed",
                  "input": {"filePath": str(repo / "f0.txt")}})
    nested = TurnAttributor(repo)
    nested.observe({"callID": "c1", "tool": "write",
                    "state": {"status": "completed",
                              "input": {"filePath": str(repo / "f0.txt")}}})
    assert flat.result().paths == nested.result().paths == {"f0.txt"}


def test_a_garbage_event_never_raises(tmp_path: Path):
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    for junk in (None, 42, "nope", [], {"tool": None}, {"input": "notadict"},
                 {"tool": "write", "input": {"filePath": 7}}):
        a.observe(junk)
    assert a.result().paths == set()


def test_repeated_writes_to_one_path_appear_once(tmp_path: Path):
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    for i in range(5):
        a.observe(tool_event(f"c{i}", "edit", {
            "status": "completed",
            "input": {"filePath": str(repo / "f0.txt")}}))
    assert a.result().paths == {"f0.txt"}


def test_as_record_fields_matches_the_record_shape(tmp_path: Path):
    repo = _make_repo(tmp_path)
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "write", {
        "status": "completed", "input": {"filePath": str(repo / "f0.txt")}}))
    a.observe(tool_event("c2", "write", {
        "status": "completed", "input": {"filePath": str(tmp_path / "no.txt")}}))
    fields = a.result().as_record_fields()
    assert set(fields) == {"attributed_paths", "attributed_unresolved"}
    assert fields["attributed_paths"] == ["f0.txt"]
    assert fields["attributed_unresolved"] == 1


# -- reconciliation: the authority -----------------------------------------


def test_reconciliation_reports_added_modified_and_deleted(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    (repo / "f1.txt").write_text("edited\n", encoding="utf-8")
    (repo / "f2.txt").unlink()
    (repo / "brand_new.txt").write_text("added\n", encoding="utf-8")
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="after")

    rec = log.reconcile_turn("s1", "t1")
    assert rec.complete is True
    assert rec.changed_paths == ["brand_new.txt", "f1.txt", "f2.txt"]
    assert rec.added == ["brand_new.txt"]
    assert rec.deleted == ["f2.txt"]
    assert rec.modified == ["f1.txt"]


def test_reconciliation_sees_what_attribution_missed(tmp_path: Path):
    """THE POINT of Step 2, as a test.

    A bash-written file changes the tree and is absent from the tool stream.
    Reconciliation must name it, and the gap must be visible as
    ``unattributed`` rather than quietly reconciled away.
    """
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")

    # The agent edits one file with `write` and creates another via bash.
    a = TurnAttributor(repo)
    (repo / "f0.txt").write_text("via write\n", encoding="utf-8")
    a.observe(tool_event("c1", "write", {
        "status": "completed", "input": {"filePath": str(repo / "f0.txt")}}))
    (repo / "via_bash.txt").write_text("made by a shell\n", encoding="utf-8")

    log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                phase="after", attribution=a.result())

    rec = log.reconcile_turn("s1", "t1")
    assert rec.attributed_paths == ["f0.txt"]
    assert rec.changed_paths == ["f0.txt", "via_bash.txt"]
    assert rec.unattributed == ["via_bash.txt"]
    assert rec.phantom == []


def test_reconciliation_flags_a_phantom_attribution(tmp_path: Path):
    """Claimed but unchanged -- a failed write or a no-op edit."""
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "edit", {
        "status": "error", "error": "no match",
        "input": {"filePath": str(repo / "f0.txt")}}))
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                phase="after", attribution=a.result())

    rec = log.reconcile_turn("s1", "t1")
    assert rec.changed_paths == []
    assert rec.attributed_paths == ["f0.txt"]
    assert rec.phantom == ["f0.txt"]


def test_reconciliation_of_a_rename_names_both_paths(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    (repo / "f3.txt").rename(repo / "renamed.txt")
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="after")

    rec = log.reconcile_turn("s1", "t1")
    assert set(rec.changed_paths) == {"f3.txt", "renamed.txt"}
    assert rec.changed_status["renamed.txt"].startswith("R")


def test_reconciliation_is_not_complete_against_an_incomplete_boundary(
    tmp_path: Path,
):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    log.record_incomplete(session_id="s1", turn_id="t1", worktree_path=repo,
                          phase="after", reason="capture failed")

    rec = log.reconcile_turn("s1", "t1")
    assert rec.complete is False
    assert rec.changed_paths == []
    assert "capture failed" in (rec.incomplete_reason or "")


def test_reconciliation_of_a_missing_boundary_is_not_a_half_answer(
    tmp_path: Path,
):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")

    rec = log.reconcile_turn("s1", "t1")
    assert rec.complete is False
    assert rec.changed_paths == []
    assert "after" in (rec.incomplete_reason or "")


def test_reconciliation_refuses_across_two_worktrees(tmp_path: Path):
    """A turn that moved worktrees has no single diff, and must not fake one."""
    repo = _make_repo(tmp_path)
    linked = tmp_path / "wt"
    _git(repo, "worktree", "add", "-q", "-b", "task", str(linked), "HEAD")
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    log.capture(session_id="s1", turn_id="t1", worktree_path=linked,
                phase="after")

    rec = log.reconcile_turn("s1", "t1")
    assert rec.complete is False
    assert "different worktrees" in (rec.incomplete_reason or "")


def test_reconciliation_ignores_a_rename_away_into_an_ignored_name(
    tmp_path: Path,
):
    """Ruling 3d's second declared limit, as behaviour rather than prose."""
    repo = _make_repo(tmp_path)
    (repo / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "ignore logs")
    log = _make_log(repo, tmp_path)
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="before")
    (repo / "f0.txt").rename(repo / "f0.log")
    log.capture(session_id="s1", turn_id="t1", worktree_path=repo, phase="after")

    rec = log.reconcile_turn("s1", "t1")
    # The old path is gone; the new one is out of scope, so undo cannot
    # restore it. Declared, not accidental.
    assert "f0.txt" in rec.deleted
    assert "f0.log" not in rec.changed_paths


def test_attribution_is_stored_on_the_after_record_only(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    a = TurnAttributor(repo)
    a.observe(tool_event("c1", "write", {
        "status": "completed", "input": {"filePath": str(repo / "f0.txt")}}))
    before = log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                         phase="before", attribution=a.result())
    after = log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                        phase="after", attribution=a.result())

    # `before` describes the state the turn started from: nothing to attribute.
    assert before.attributed_paths == []
    assert after.attributed_paths == ["f0.txt"]
    # And it survives the round trip through the log file.
    assert log.state_after("s1", "t1").attributed_paths == ["f0.txt"]


def test_a_capture_with_no_attribution_stores_an_empty_set(tmp_path: Path):
    repo = _make_repo(tmp_path)
    log = _make_log(repo, tmp_path)
    after = log.capture(session_id="s1", turn_id="t1", worktree_path=repo,
                        phase="after")
    assert after.attributed_paths == []
    assert after.attributed_unresolved == 0
