"""Per-turn execution envelope: built once, recorded, observable
(SESSION_LIFECYCLE_PLAN §2/§7, rulings 16-17).

The plan requires the resolved envelope to be readable, not just
computed. These tests pin the three places it lands and the epoch
semantics:

* the ``turn_envelope`` trace event (per turn, on disk);
* the turn's own user-message row (the record the UI and the transcript
  read) — mode/turn_id plus the envelope *facts*;
* ``Session.last_turn_envelope`` (the currently-authoritative envelope,
  durable across a reload).

The epoch is a fingerprint, not a counter: same effective context ->
same epoch; a mode switch or a different location -> a new one. Model
and revision changes deliberately do NOT move it (they are new turns,
not a new system context).
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from sweave.chat.envelope import (
    EPOCH_FIELDS,
    build_turn_envelope,
    context_epoch,
    envelope_facts,
)
from sweave.chat.loop import ChatLoop
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.specialist_runtime import (
    ORCHESTRATOR_DIRECT_WRITE_MAP,
    ORCHESTRATOR_MD_WRITE_MAP,
    write_policy_for_mode,
)
from sweave.runtime.specialist_store import Specialist
from sweave.runtime.trace_log import read_trace


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    )
    return result.stdout


class _Runtime:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        getter = kwargs.get("session_id_getter")
        setter = kwargs.get("session_id_setter")
        if getter is not None and setter is not None and not getter():
            setter("eng-stable")
        return "ok"


def _git_project(tmp_path: Path):
    """A real repo + one linked Direct worktree (real base commit)."""
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init")
    _git(project, "config", "user.email", "envelope@example.invalid")
    _git(project, "config", "user.name", "Envelope Probe")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", "state.txt")
    _git(project, "commit", "-m", "base")
    base = _git(project, "rev-parse", "HEAD").strip()
    direct = tmp_path / "direct"
    _git(project, "worktree", "add", "-b", "sweave/direct/s1", str(direct))
    return project, direct, base


def _loop(pm: ProjectManager, project: Path, runtime: _Runtime) -> ChatLoop:
    return ChatLoop(
        project_manager=pm,
        specialist_runtime=runtime,
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator",
            scope="project",
            is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=5,
    )


def _trace_envelope(turn_id: str) -> dict[str, Any]:
    events = [
        event
        for event in read_trace(turn_id)
        if event.get("event") == "turn_envelope"
    ]
    assert events, "the turn traced no turn_envelope event"
    return events[-1]


# ---------------------------------------------------------------------------
# The fingerprint itself
# ---------------------------------------------------------------------------


def test_epoch_moves_only_with_the_system_context():
    direct_kwargs: dict[str, Any] = dict(
        turn_id="t1",
        session_id="s1",
        mode="direct",
        profile="orchestrator",
        harness="sweave-engine",
        model="m1",
        cwd="C:/wt",
        worktree="C:/wt",
        branch="b",
        write_scope="C:/wt",
        write_policy="direct_full",
    )
    base = build_turn_envelope(**direct_kwargs)
    # Same effective context, different turn/model/revision -> same epoch:
    # a new turn is not a new system context.
    twin = build_turn_envelope(
        **{**direct_kwargs, "turn_id": "t2", "model": "m2", "session_revision": 7}
    )
    assert twin["context_epoch"] == base["context_epoch"]
    # A mode switch, a different location, a different write policy and a
    # different profile each mean "new context".
    for changed in (
        {"mode": "orchestrate", "write_policy": "md_only", "worktree": None,
         "branch": None, "write_scope": None},
        {"cwd": "C:/other", "worktree": "C:/other", "write_scope": "C:/other"},
        {"profile": "sweave-orchestrator-direct"},
        {"harness": "opencode"},
    ):
        moved = build_turn_envelope(**{**direct_kwargs, **changed})
        assert moved["context_epoch"] != base["context_epoch"], changed
    # write_policy is DERIVED from mode (direct_full <-> direct), so it is
    # deliberately not an epoch input: an inconsistent pair cannot exist
    # in a real envelope, and counting it twice would make the fingerprint
    # sensitive to a field it already determines.
    assert (
        build_turn_envelope(
            **{**direct_kwargs, "write_policy": "md_only"}
        )["context_epoch"]
        == base["context_epoch"]
    )
    # The epoch is computed from the documented fields only.
    assert set(EPOCH_FIELDS) == {
        "mode", "cwd", "worktree", "write_scope", "profile", "harness",
    }
    assert context_epoch({"mode": None}) == context_epoch({"mode": None})


def test_write_policy_name_and_applied_map_cannot_drift():
    """The envelope names the policy; the runtime applies the map. One
    table, so the recorded name can never describe a map that was not
    used."""
    assert write_policy_for_mode("direct") == "direct_full"
    assert write_policy_for_mode("orchestrate") == "md_only"
    for mode, policy in (("direct", "direct_full"), ("orchestrate", "md_only")):
        applied = (
            ORCHESTRATOR_DIRECT_WRITE_MAP
            if policy == "direct_full"
            else ORCHESTRATOR_MD_WRITE_MAP
        )
        assert applied is (
            ORCHESTRATOR_DIRECT_WRITE_MAP
            if mode == "direct"
            else ORCHESTRATOR_MD_WRITE_MAP
        )


def test_envelope_facts_are_a_subset_with_stable_keys():
    envelope = build_turn_envelope(
        turn_id="t1", session_id="s1", mode="direct", profile="orchestrator",
        harness="sweave-engine", model="m1", cwd="C:/wt", worktree="C:/wt",
        write_scope="C:/wt", write_policy="direct_full", base_commit="abc123",
    )
    facts = envelope_facts(envelope)
    assert set(facts) == {
        "context_epoch", "profile", "harness", "location",
        "write_policy", "base_commit",
    }
    assert facts["location"] == "C:/wt"
    assert facts["base_commit"] == "abc123"
    # No envelope (legacy turn) contributes nothing rather than nulls.
    assert envelope_facts(None) == {}


# ---------------------------------------------------------------------------
# A real Direct turn
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_direct_turn_records_the_resolved_envelope(tmp_path: Path):
    project, direct, base = _git_project(tmp_path)
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s1"
    pm.save_session(session)

    runtime = _Runtime()
    chat = _loop(pm, project, runtime)
    await chat.run_turn(
        session_id=session.id, user_content="write", mode="direct",
        operation_id="op-1", expected_revision=0,
    )

    envelope = pm.get_session(session.id).last_turn_envelope
    assert envelope is not None
    assert envelope["mode"] == "direct"
    assert envelope["session_id"] == session.id
    assert envelope["turn_id"].startswith("chat-")
    assert envelope["profile"] == "orchestrator"
    assert envelope["harness"] == "sweave-engine"
    assert Path(envelope["cwd"]) == direct
    assert Path(envelope["worktree"]) == direct
    assert Path(envelope["write_scope"]) == direct
    assert envelope["branch"] == "sweave/direct/s1"
    assert envelope["base_commit"] == base
    assert envelope["write_policy"] == "direct_full"
    assert envelope["session_revision"] == 1
    # The first turn of a session has no binding yet: the envelope records
    # the binding as known at RESOLUTION time, and the run's own binding
    # lands on the delegation record (asserted on turn 2 below).
    assert envelope["engine_session_id"] is None
    assert envelope["context_epoch"].startswith("ep_")

    # 1) the trace event carries the same envelope
    traced = _trace_envelope(envelope["turn_id"])
    assert traced["context_epoch"] == envelope["context_epoch"]
    assert traced["base_commit"] == base
    assert traced["write_policy"] == "direct_full"

    # 2) the turn's own row carries the facts (mode + turn_id already did)
    user_row = next(
        m for m in pm.get_session(session.id).messages if m.role == "user"
    )
    assert user_row.metadata["mode"] == "direct"
    assert user_row.metadata["turn_id"] == envelope["turn_id"]
    assert user_row.metadata["context_epoch"] == envelope["context_epoch"]
    assert user_row.metadata["write_policy"] == "direct_full"
    assert user_row.metadata["location"] == str(direct)
    assert user_row.metadata["base_commit"] == base

    # 3) durable: survives a reload, envelope and message facts alike
    reloaded = ProjectManager(base_path=tmp_path / "state")
    reloaded.load()
    stored = reloaded.get_session_meta(session.id)
    assert stored.last_turn_envelope is not None
    assert (
        stored.last_turn_envelope["context_epoch"] == envelope["context_epoch"]
    )
    assert stored.to_dict()["last_turn_envelope"]["mode"] == "direct"
    reloaded_session = reloaded.get_session(session.id)
    reloaded_row = next(
        m for m in reloaded_session.messages if m.role == "user"
    )
    assert reloaded_row.metadata["context_epoch"] == envelope["context_epoch"]


@pytest.mark.asyncio
async def test_epoch_is_shared_by_repeats_and_moved_by_a_mode_switch(
    tmp_path: Path,
):
    project, direct, _base = _git_project(tmp_path)
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s1"
    pm.save_session(session)

    chat = _loop(pm, project, _Runtime())
    await chat.run_turn(
        session_id=session.id, user_content="one", mode="direct",
        operation_id="op-1", expected_revision=0,
    )
    first = pm.get_session(session.id).last_turn_envelope
    await chat.run_turn(
        session_id=session.id, user_content="two", mode="direct",
        operation_id="op-2", expected_revision=1,
    )
    repeated = pm.get_session(session.id).last_turn_envelope
    assert repeated["context_epoch"] == first["context_epoch"]
    assert repeated["turn_id"] != first["turn_id"]
    # The binding created by turn 1 is visible to turn 2's envelope.
    assert repeated["engine_session_id"] == "eng-stable"

    await chat.run_turn(
        session_id=session.id, user_content="three", mode="orchestrate",
        operation_id="op-3", expected_revision=2,
    )
    switched = pm.get_session(session.id).last_turn_envelope
    assert switched["context_epoch"] != first["context_epoch"]
    assert switched["mode"] == "orchestrate"


@pytest.mark.asyncio
async def test_orchestrate_envelope_records_no_rollback_target(tmp_path: Path):
    """An Orchestrate turn runs in the main checkout, which is
    deliberately NOT a rollback target (ruling 9): the envelope must not
    imply a worktree, branch, base commit or write scope."""
    project, _direct, _base = _git_project(tmp_path)
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")

    chat = _loop(pm, project, _Runtime())
    await chat.run_turn(
        session_id=session.id, user_content="delegate", mode="orchestrate",
        operation_id="op-1", expected_revision=0,
    )

    envelope = pm.get_session(session.id).last_turn_envelope
    assert envelope["mode"] == "orchestrate"
    assert Path(envelope["cwd"]) == project
    assert envelope["worktree"] is None
    assert envelope["branch"] is None
    assert envelope["base_commit"] is None
    assert envelope["write_scope"] is None
    assert envelope["write_policy"] == "md_only"
    traced = _trace_envelope(envelope["turn_id"])
    assert traced["write_scope"] is None
    assert traced["write_policy"] == "md_only"


@pytest.mark.asyncio
async def test_permission_roots_reach_the_envelope(tmp_path: Path):
    project, _direct, _base = _git_project(tmp_path)
    pm = ProjectManager(base_path=tmp_path / "state")
    demo = pm.create_project("demo", path=project)
    demo.permission_roots = [str(project / "shared")]
    pm.save_project(demo)
    session = pm.create_session("demo", session_name="s1")

    chat = _loop(pm, project, _Runtime())
    await chat.run_turn(
        session_id=session.id, user_content="go", mode="orchestrate",
        operation_id="op-1", expected_revision=0,
    )
    envelope = pm.get_session(session.id).last_turn_envelope
    assert envelope["permission_roots"] == [str(project / "shared")]
