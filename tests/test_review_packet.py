"""The review packet: what a backstop reviewer is handed (v17).

Dogfood run 2 (2026-11-26): the reviewer's brief carried the
delegator's *reason* as "the task" (``manifest.intent``), no diff
address (in-place work, so ``diff_ref`` was all null and the in-tree
bundle diffed against HEAD after the specialist had committed: no diff)
and no stopping rule. It took 930 steps against the implementer's 252.

Now:

* ``Delegation.reason`` holds the delegator's reason; ``manifest`` is
  the specialist's self-report again (v16 -> v17 migration moves old
  records over);
* ``Delegation.base_commit`` records the tree's HEAD when the work
  starts (one writer: ``JobRunner._record_base_commit``), and the
  bundle diffs against it (scope ``commits`` in-tree), so committed
  work is reviewed;
* the brief (``sweave.runtime.review.build_review_brief``) carries the
  task, the implementer's report (untrusted), where the change is, and
  a bounded method that ends with the ``verdict`` call.
"""

from __future__ import annotations

import subprocess
import types
from pathlib import Path

import pytest

from sweave.platform import run_no_window
from sweave.runtime.delegation_store import Delegation
from sweave.runtime.review import REVIEW_TASK_MAX_CHARS, build_review_brief
from sweave.runtime.review_bundle import artifact_header, build_review_bundle, head_commit


def _git(cwd: Path, *args: str) -> str:
    proc = run_no_window(
        ["git", *args], cwd=str(cwd), stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, timeout=30.0,
    )
    assert proc.returncode == 0, args
    return proc.stdout


def _repo(tmp_path: Path) -> Path:
    repo = tmp_path / "proj"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@sweave.local")
    _git(repo, "config", "user.name", "sweave-test")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "seed")
    return repo


# ---- the record: reason and manifest mean one thing each -----------------


def test_a_v16_delegator_manifest_moves_to_reason():
    rec = Delegation.from_dict({
        "schema_version": 16, "agent": "backend", "task": "Build Task 3",
        "manifest": {"intent": "a specialist should own this", "source": "orchestrator_defer"},
    })
    assert rec.reason == "a specialist should own this"
    assert rec.manifest is None
    assert rec.base_commit is None


def test_a_v16_backstop_manifest_keeps_any_other_keys():
    rec = Delegation.from_dict({
        "schema_version": 16, "agent": "reviewer", "task": "review",
        "manifest": {"intent": "backstop", "source": "review_backstop", "confidence": 0.5},
    })
    assert rec.reason == "backstop"
    assert rec.manifest == {"confidence": 0.5}


def test_a_specialist_manifest_is_left_alone():
    manifest = {"intent": "adds the route", "files_touched": ["a.py"]}
    rec = Delegation.from_dict({
        "schema_version": 16, "agent": "backend", "task": "t", "manifest": dict(manifest),
    })
    assert rec.manifest == manifest
    assert rec.reason is None


def test_reason_and_base_commit_round_trip():
    rec = Delegation(agent="a", task="t", reason="why", base_commit="abc123")
    back = Delegation.from_dict(rec.to_dict())
    assert (back.reason, back.base_commit) == ("why", "abc123")


async def test_submit_records_the_reason_on_its_own_field(tmp_path: Path):
    from tests.test_children_wire_death import _make_runner

    class _Runtime:
        async def run(self, **kw):
            return "ok"

    runner, _stores = _make_runner(tmp_path, runtime=_Runtime())
    d = await runner.submit("backend", "Build it", project_name="p1", reason="big build")
    assert d.reason == "big build"
    assert d.manifest is None


# ---- the bundle: committed work is reviewed ------------------------------


def test_in_tree_work_is_diffed_against_the_base_commit(tmp_path: Path):
    repo = _repo(tmp_path)
    base = head_commit(repo)
    assert base and len(base) == 40
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "task 3: the change")
    (repo / "app.py").write_text("x = 3\n", encoding="utf-8")  # uncommitted on top
    (repo / "new.py").write_text("y = 1\n", encoding="utf-8")  # untracked

    bundle = build_review_bundle(
        delegation_id="d1", worktree_path=None, manifest_files=None,
        project_dir=repo, base_commit=base,
    )
    assert bundle["scope"] == "commits"
    assert bundle["base"] == base
    assert len(bundle["commits"]) == 1 and "task 3: the change" in bundle["commits"][0]
    assert "-x = 1" in bundle["diff"] and "+x = 3" in bundle["diff"]
    assert "new.py" in bundle["files"] and "app.py" in bundle["files"]
    header = artifact_header(
        delegation_id="d1", agent="backend", scope=bundle["scope"], base=base,
        files=bundle["files"], stats=bundle["stats"], redactions=0,
        truncated=False, commits=bundle["commits"],
    )
    assert "# commits since base (1)" in header


def test_without_a_base_commit_in_tree_work_keeps_the_old_scope(tmp_path: Path):
    repo = _repo(tmp_path)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    bundle = build_review_bundle(
        delegation_id="d1", worktree_path=None, manifest_files=None, project_dir=repo,
    )
    assert bundle["scope"] == "unscoped"
    assert bundle["commits"] == []


def test_an_unknown_base_commit_falls_back(tmp_path: Path):
    repo = _repo(tmp_path)
    bundle = build_review_bundle(
        delegation_id="d1", worktree_path=None, manifest_files=None,
        project_dir=repo, base_commit="0" * 40,
    )
    assert bundle["scope"] == "unscoped"


def test_a_worktree_is_diffed_against_its_base_commit(tmp_path: Path):
    repo = _repo(tmp_path)
    base = head_commit(repo)
    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "the work")
    bundle = build_review_bundle(
        delegation_id="d1", worktree_path=str(repo), manifest_files=None,
        base_commit=base,
    )
    assert bundle["scope"] == "worktree" and bundle["base"] == base
    assert len(bundle["commits"]) == 1 and "+x = 2" in bundle["diff"]


# ---- the one writer of base_commit ---------------------------------------


async def test_the_runner_records_the_base_commit_once(tmp_path: Path):
    from sweave.runtime.trace_log import TraceLog
    from tests.test_children_wire_death import _make_runner

    repo = _repo(tmp_path)
    runner, stores = _make_runner(tmp_path)
    store = await stores.for_project(repo)
    d = Delegation(agent="backend", task="t", project_name="p1")
    await store.add(d)
    trace = TraceLog(d.delegation_id, base_dir=tmp_path)

    first = head_commit(repo)
    await runner._record_base_commit(d, store, trace, repo)
    assert store.get(d.delegation_id).base_commit == first

    (repo / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(repo, "commit", "-am", "attempt 1")
    await runner._record_base_commit(d, store, trace, repo)  # a retry
    assert store.get(d.delegation_id).base_commit == first


async def test_no_base_commit_for_a_chat_turn_or_outside_a_repo(tmp_path: Path):
    from sweave.runtime.trace_log import TraceLog
    from tests.test_children_wire_death import _make_runner

    repo = _repo(tmp_path)
    plain = tmp_path / "plain"
    plain.mkdir()
    runner, stores = _make_runner(tmp_path)
    store = await stores.for_project(repo)
    chat = Delegation(agent="orchestrator", task="(chat)", kind="chat")
    task = Delegation(agent="backend", task="t")
    for rec in (chat, task):
        await store.add(rec)
    trace = TraceLog(task.delegation_id, base_dir=tmp_path)
    await runner._record_base_commit(chat, store, trace, repo)
    await runner._record_base_commit(task, store, trace, plain)
    assert store.get(chat.delegation_id).base_commit is None
    assert store.get(task.delegation_id).base_commit is None


# ---- the brief -----------------------------------------------------------


def _target(**kw):
    base = dict(
        task_id="8da8d6a6", task="Build Task 3 of the plan. Tests first.",
        output="Done: two commits; pytest green.", reason="a specialist should own this",
        worktree_path=None, base_commit="a" * 40,
        review_bundle={"path": ".sweave/reviews/x.diff", "scope": "commits", "truncated": False},
    )
    base.update(kw)
    return types.SimpleNamespace(**base)


def test_the_brief_carries_the_task_the_report_and_where_the_change_is():
    brief = build_review_brief(_target(), {"diff_ref": {}}, "/proj")
    assert "## The task it was given (written by the delegator)" in brief
    assert "Build Task 3 of the plan. Tests first." in brief
    assert "Why it was handed off: a specialist should own this" in brief
    assert "(untrusted: written by the implementer)" in brief
    assert "Done: two commits; pytest green." in brief
    assert "Tree: /proj" in brief
    assert f"git diff {'a' * 40}" in brief
    assert ".sweave/reviews/x.diff" in brief


def test_the_brief_has_a_checklist_an_end_and_the_verdict():
    brief = build_review_brief(_target(), {}, "/proj")
    assert "That list is your checklist" in brief
    assert "You are done when every checklist item has a finding" in brief
    assert "`verdict` tool" in brief
    assert "Commit nothing, merge nothing" in brief


def test_the_reason_is_never_presented_as_the_task():
    brief = build_review_brief(_target(task=""), {"manifest_summary": "the reason"}, "/proj")
    assert "(no task text on the record)" in brief
    assert "the reason" not in brief


def test_a_degraded_bundle_says_so():
    brief = build_review_brief(
        _target(base_commit=None, review_bundle={"path": None, "scope": "missing-worktree"}),
        {}, None,
    )
    assert "No review bundle was captured (missing-worktree)" in brief
    assert "Tree: the project root" in brief


@pytest.mark.parametrize("field", ["task", "output"])
def test_long_texts_are_cut_and_say_so(field):
    brief = build_review_brief(_target(**{field: "w " * (REVIEW_TASK_MAX_CHARS * 2)}), {}, "/p")
    assert "cut at" in brief and "the full text is on the record" in brief


def test_the_brief_says_targeted_tests_first_and_the_full_suite_once_in_parallel():
    # Run4: the reviewer ran the whole suite serially (~23 min) and hit the
    # soft limit. The brief names the order and the parallel runner.
    brief = build_review_brief(_target(), {}, "/proj")
    assert "tests that cover the change first" in brief
    assert "full suite at most once" in brief
    assert "-n auto" in brief


def test_the_seed_reviewer_prompt_says_the_same():
    from pathlib import Path

    text = (Path(__file__).resolve().parents[1] / "sweave/agents/reviewer/config.yaml").read_text(
        encoding="utf-8"
    )
    assert "tests that cover the change first" in text
    assert "full suite at most once" in text
    assert "-n auto" in text
