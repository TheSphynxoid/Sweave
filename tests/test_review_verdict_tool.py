"""A reviewer files its verdict, and the orchestrator hears about it.

Slash-commands run 2 finding 1 (2026-11-26): the backstop reviewer found
a blocking bug and had no tool to file its verdict. The M2.2 verdict
route (with fix rounds) existed, but no agent could reach it, so the
reviewer escalated to an orchestrator whose turn had ended and nobody
read it. Now:

* the ``verdict`` tool (engine + MCP) posts ``/api/mcp/verdict``; the
  judged record is the caller's own parent
  (``sweave.runtime.review.review_target_of``), never named by the
  caller;
* a verdict filed after the turn ended rides the session's next
  orchestrator turn ("Review verdicts since your last turn"), once.
"""

from __future__ import annotations

import tempfile
import types
from pathlib import Path

import pytest

from sweave.runtime.delegation_store import Delegation, PerProjectDelegationStores
from sweave.runtime.review import offers_verdict, review_target_of
from tests.test_m2_2_fix_round import _endpoint_state, _StubConfigManager, _StubRunner


async def _world(tmp_path: Path, *, mode: str = "direct", target_status: str = "review"):
    stores = PerProjectDelegationStores()
    project_dir = Path(tempfile.mkdtemp(prefix="sweave-verdict-tool-"))
    store = await stores.for_project(project_dir)
    turn = Delegation(
        agent="orchestrator", task="(chat)", kind="chat", status="done",
        project_name="p", parent_session_id="S1",
    )
    turn.delegation_id = "chat-aaaaaaaaaaaa"
    await store.add(turn)
    target = Delegation(
        agent="software-engineer", task="Build Task 3", status=target_status,
        project_name="p", parent_task_id=turn.delegation_id,
        chain_root_id=turn.delegation_id,
    )
    await store.add(target)
    reviewer = Delegation(
        agent="reviewer", task="[review backstop] Review this finished work.",
        status="running", project_name="p", parent_task_id=target.delegation_id,
        parent_session_id="S1", chain_root_id=turn.delegation_id,
    )
    await store.add(reviewer)
    runner = _StubRunner(store)
    state = _endpoint_state(
        tmp_path, stores, project_dir,
        config_manager=_StubConfigManager(mode, 2), job_runner=runner,
    )
    return types.SimpleNamespace(
        stores=stores, store=store, state=state, runner=runner,
        turn=turn, target=target, reviewer=reviewer, project_dir=project_dir,
    )


async def _file(w, caller_id: str, **body) -> str:
    from sweave.web.routers.delegations import McpVerdictIn, _verdict_line

    return await _verdict_line(w.state, McpVerdictIn(caller_delegation_id=caller_id, **body))


# ---- who may judge what ---------------------------------------------------


async def test_request_changes_records_and_starts_the_fix_round(tmp_path: Path):
    w = await _world(tmp_path)
    line = await _file(
        w, w.reviewer.delegation_id, decision="request_changes",
        comments="B1: the fake engine invents an id the real one never sends",
    )
    assert line.startswith(f"verdict: request_changes recorded on {w.target.delegation_id}")
    assert "fix round 1 started" in line
    assert len(w.runner.submitted) == 1
    verdict = w.store.get(w.target.delegation_id).verdict
    assert verdict["decision"] == "request_changes"
    assert w.reviewer.delegation_id in verdict["reviewer"]


async def test_approve_records_without_a_fix(tmp_path: Path):
    w = await _world(tmp_path)
    line = await _file(w, w.reviewer.delegation_id, decision="approve")
    assert line.startswith("verdict: approve recorded")
    assert "the human promotes it" in line
    assert w.runner.submitted == []
    assert w.store.get(w.target.delegation_id).status == "review"  # never promotes


async def test_the_implementer_cannot_judge_itself(tmp_path: Path):
    w = await _world(tmp_path)
    line = await _file(w, w.target.delegation_id, decision="approve")
    assert line.startswith("rejected: only a reviewer can file a verdict")
    assert w.store.get(w.target.delegation_id).verdict is None


async def test_a_reviewer_of_a_chat_turn_has_nothing_to_judge(tmp_path: Path):
    w = await _world(tmp_path)
    other = Delegation(
        agent="reviewer", task="review", status="running", project_name="p",
        parent_task_id=w.turn.delegation_id,
    )
    await w.store.add(other)
    line = await _file(w, other.delegation_id, decision="approve")
    assert line.startswith("rejected: this review has no finished task to judge")


async def test_a_second_verdict_is_refused(tmp_path: Path):
    w = await _world(tmp_path)
    await _file(w, w.reviewer.delegation_id, decision="approve")
    line = await _file(w, w.reviewer.delegation_id, decision="approve")
    assert line.startswith("rejected: a verdict is already on record")


async def test_a_target_no_longer_in_review_is_refused(tmp_path: Path):
    w = await _world(tmp_path, target_status="done")
    line = await _file(w, w.reviewer.delegation_id, decision="approve")
    assert line.startswith(f"rejected: {w.target.delegation_id} is no longer waiting for review")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"decision": "lgtm"}, "rejected: 'decision' must be approve or request_changes"),
        ({"decision": "request_changes", "comments": "  "}, "rejected: request_changes needs comments"),
    ],
)
async def test_malformed_calls_say_how_to_fix_them(tmp_path: Path, body, expected):
    w = await _world(tmp_path)
    line = await _file(w, w.reviewer.delegation_id, **body)
    assert line.startswith(expected)
    assert "fix the call and retry" in line


@pytest.mark.parametrize("caller", ["", "../etc", "no-such-delegation"])
async def test_unknown_or_unsafe_callers_have_no_identity(tmp_path: Path, caller):
    w = await _world(tmp_path)
    line = await _file(w, caller, decision="approve")
    assert line.startswith("rejected: no delegation identity on this turn")


def test_the_tool_is_offered_only_to_a_reviewer_of_a_task():
    assert offers_verdict(types.SimpleNamespace(agent="reviewer", parent_task_id="abc123")) == "abc123"
    assert offers_verdict(types.SimpleNamespace(agent="reviewer-strict", parent_task_id="abc")) == "abc"
    assert offers_verdict(types.SimpleNamespace(agent="reviewer", parent_task_id="chat-1")) is None
    assert offers_verdict(types.SimpleNamespace(agent="reviewer", parent_task_id=None)) is None
    assert offers_verdict(types.SimpleNamespace(agent="backend", parent_task_id="abc")) is None


async def test_review_target_of_reads_only_the_callers_parent(tmp_path: Path):
    w = await _world(tmp_path)
    target, rejection = review_target_of(w.reviewer, w.store)
    assert rejection is None and target.delegation_id == w.target.delegation_id


def test_the_run_field_is_part_of_the_protocol():
    from sweave.engine.protocol import RUN_REQUEST_OPTIONAL, validate_run_request
    from tests.test_handoff_engine_passthrough import _valid_run_body

    assert "review_target" in RUN_REQUEST_OPTIONAL
    assert validate_run_request(_valid_run_body(review_target="t1"))["review_target"] == "t1"
    with pytest.raises(ValueError, match="bad:review_target"):
        validate_run_request(_valid_run_body(review_target=3))


def test_the_runtime_sets_the_run_field_for_a_reviewer_only():
    from sweave.runtime.specialist_runtime import _review_metadata

    reviewer = types.SimpleNamespace(agent="reviewer", parent_task_id="t1")
    assert _review_metadata(types.SimpleNamespace(is_orchestrator=False), reviewer) == {
        "review_target": "t1"
    }
    assert _review_metadata(types.SimpleNamespace(is_orchestrator=True), reviewer) == {}


# ---- the next orchestrator turn hears about it ----------------------------


def _loop(w):
    from sweave.chat.loop import ChatLoop

    loop = object.__new__(ChatLoop)
    loop.delegation_stores = w.stores
    loop.project_dir_resolver = lambda name: w.project_dir
    return loop


async def test_a_late_verdict_reaches_the_next_turn_once(tmp_path: Path):
    from sweave.chat.transcript import REVIEW_VERDICTS_HEADER, _review_verdicts_section

    w = await _world(tmp_path)
    await _file(w, w.reviewer.delegation_id, decision="request_changes", comments="B1: fix it")
    loop = _loop(w)
    session = types.SimpleNamespace(id="S1", project_name="p")

    store, unseen = await loop._unseen_review_verdicts(session)
    assert [r.delegation_id for r in unseen] == [w.target.delegation_id]
    text, ids = _review_verdicts_section(unseen, budget=2000)
    assert text.startswith(REVIEW_VERDICTS_HEADER)
    assert "B1: fix it" in text and ids == [w.target.delegation_id]

    # A failed turn does not consume it; a successful one does.
    loop._turn_verdict_ids = {"S1": (store, ids)}
    await loop._consume_review_verdicts("S1", success=False)
    assert len((await loop._unseen_review_verdicts(session))[1]) == 1
    loop._turn_verdict_ids = {"S1": (store, ids)}
    await loop._consume_review_verdicts("S1", success=True)
    assert (await loop._unseen_review_verdicts(session))[1] == []


async def test_another_sessions_verdict_is_not_shown(tmp_path: Path):
    w = await _world(tmp_path)
    await _file(w, w.reviewer.delegation_id, decision="approve")
    _store, unseen = await _loop(w)._unseen_review_verdicts(
        types.SimpleNamespace(id="S2", project_name="p")
    )
    assert unseen == []


def test_a_long_verdict_is_cut_never_dropped():
    from sweave.chat.transcript import _review_verdicts_section

    rec = Delegation(agent="backend", task="t", status="review")
    comments = " ".join(f"finding{i}" for i in range(1000))
    rec.verdict = {"decision": "request_changes", "comments": comments, "reviewer": "reviewer"}
    text, ids = _review_verdicts_section([rec], budget=60)
    assert rec.delegation_id in text and ids == [rec.delegation_id]
    assert "finding0" not in text  # cut to the first line, not dropped
