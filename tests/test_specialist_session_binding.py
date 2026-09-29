"""A specialist's durable conversation belongs to the chat Session
that dispatched it — never to the Specialist config record.

Incident (2026-09-27, delegation 79031df02e7b): the TP project
dispatched `software-engineer`; the name resolved to the
``scope="global"`` record in ``~/.sweave/agents.yaml``, which carried
``session_id: eng_be1457465ace`` — an engine session minted on
2026-09-14 for the *Sweave* project. The turn resumed it, so the
worker ran with 1040 messages of this repo's transcript AND that
session's 2026-09-14 charter ("isolated git worktree:
C:\\Users\\user\\sweave") while its ``worktree_path`` pointed at an
unrelated Node course project.

The mechanism had no unit at all. ``_engine_session_resume`` asked
only "is the stored id ``eng_*``?", and nothing recorded which project
minted it, so the outcome was an accident of whether a config record
had been persisted: a persisted record meant ONE conversation reused
across every project forever; a seed view meant a brand-new
conversation per delegation, i.e. no memory at all. DESIGN.md §2.1
asks for per-project; the unit wanted here is per (Session,
specialist) — neither too fine nor too coarse.

What is pinned here:

* the owner is ``Session.specialist_sessions[name]`` — the same owner,
  and the same seam, as ``Session.orchestrator_session_id``
* the anchor is the chain ROOT, not the parent task (they differ at
  depth 2 — the one shape the store actually contains)
* two projects can never see each other's conversation, and two
  Sessions in one project can never see each other's
* no owner => no resume (fresh is the safe direction), never a guess
* a config record cannot carry a session id, in memory or on disk
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sweave.projects import ProjectManager, Session
from sweave.runtime.delegation_store import (
    Delegation,
    PerProjectDelegationStores,
)
from sweave.runtime.job_runner import JobRunner
from sweave.runtime.specialist_store import Specialist

# ---------------------------------------------------------------------------
# Doubles
# ---------------------------------------------------------------------------


class _StubDelegateTool:
    async def execute(self, **_kw: Any) -> Any:  # pragma: no cover
        raise AssertionError("legacy delegate path must not be used")


class _StubRuntime:
    """Records what each turn SAW and BOUND through the seam.

    ``bound_before`` is the whole point: it is the id the runtime would
    have resumed, so a test can prove two turns in two projects saw
    two different (or no) conversations.
    """

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kw: Any) -> str:
        getter = kw.get("session_id_getter")
        setter = kw.get("session_id_setter")
        self.calls.append(
            {
                "specialist": kw["specialist"].name,
                "bound_before": getter() if getter is not None else None,
                "had_binding": getter is not None,
            }
        )
        if setter is not None:
            setter("ses_bound_1")
        return "stub output"


def _make_runner(
    tmp_path: Path,
    project_dirs: dict[str, Path],
    sessions: dict[str, Session],
    *,
    specialist_factory=None,
) -> JobRunner:
    from tests.conftest import fake_worktree_manager_factory

    pm = ProjectManager(tmp_path / "home")
    for sid, session in sessions.items():
        pm._sessions[sid] = session  # the same live-object seam server.py uses

    def _bindings(session_id: str, specialist_name: str):
        session = pm.get_session_meta(session_id)
        if session is None:
            return None

        def _get() -> str | None:
            return session.specialist_sessions.get(specialist_name) or None

        def _set(new_id: str) -> None:
            session.specialist_sessions[specialist_name] = new_id
            pm.save_session(session)

        return _get, _set

    def _factory(name: str, project_name: str | None = None):
        return Specialist(
            name=name,
            scope="project",
            is_orchestrator=False,
            system_prompt="",
            harness="sweave-engine",
        )

    return JobRunner(
        delegate_tool=_StubDelegateTool(),
        delegation_stores=PerProjectDelegationStores(),
        event_bus=None,
        traces_dir=tmp_path / "traces",
        project_dir_resolver=lambda name: project_dirs.get(name or "", tmp_path),
        specialist_runtime=_StubRuntime(),
        specialist_factory=specialist_factory or _factory,
        session_bindings=_bindings,
        worktree_manager_factory=fake_worktree_manager_factory()[0],
    )


def _session(project: str, sid: str) -> Session:
    return Session(id=sid, project_name=project, name="s")


# ---------------------------------------------------------------------------
# The incident: two projects, one specialist name
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_projects_never_share_a_specialist_conversation(tmp_path: Path):
    """The regression itself: a second project must NOT see the first
    project's session id, and must not resume it.

    Before the fix the name resolved to one ``scope="global"`` record
    holding a single id, so project B resumed project A's transcript.
    """
    sweave_dir = tmp_path / "sweave"
    tp_dir = tmp_path / "tp"
    sweave_dir.mkdir()
    tp_dir.mkdir()
    dirs = {"Sweave": sweave_dir, "TP": tp_dir}
    sessions = {
        "Sweave-1": _session("Sweave", "Sweave-1"),
        "TP-1": _session("TP", "TP-1"),
    }
    runner = _make_runner(tmp_path, dirs, sessions)

    d1 = await runner.submit(
        "software-engineer", "build the resolver", project_name="Sweave",
        parent_session_id="Sweave-1",
    )
    await runner.wait(d1.delegation_id, timeout=10)

    d2 = await runner.submit(
        "software-engineer", "build the REST modules", project_name="TP",
        parent_session_id="TP-1",
    )
    await runner.wait(d2.delegation_id, timeout=10)

    # Each project bound its OWN conversation on the OWN Session.
    assert sessions["Sweave-1"].specialist_sessions == {
        "software-engineer": "ses_bound_1"
    }
    assert sessions["TP-1"].specialist_sessions == {
        "software-engineer": "ses_bound_1"
    }
    # ...and neither turn resumed anything the other one minted.
    runtime = runner.specialist_runtime
    assert runtime is not None
    assert [c["bound_before"] for c in runtime.calls] == [None, None]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_second_turn_in_one_session_resumes(tmp_path: Path):
    """The positive case, and the reason the binding exists at all: two
    delegations to the same specialist inside ONE chat Session share a
    conversation, so the second turn sees the first turn's work."""
    proj = tmp_path / "proj"
    proj.mkdir()
    session = _session("proj", "proj-1")
    runner = _make_runner(tmp_path, {"proj": proj}, {"proj-1": session})

    d1 = await runner.submit(
        "alpha", "first half", project_name="proj", parent_session_id="proj-1",
    )
    await runner.wait(d1.delegation_id, timeout=10)
    d2 = await runner.submit(
        "alpha", "second half", project_name="proj", parent_session_id="proj-1",
    )
    await runner.wait(d2.delegation_id, timeout=10)

    runtime = runner.specialist_runtime
    assert [c["bound_before"] for c in runtime.calls] == [None, "ses_bound_1"]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_two_sessions_in_one_project_do_not_share(tmp_path: Path):
    """Per (Session, specialist), not per (project, specialist): a
    second chat session in the SAME project starts clean."""
    proj = tmp_path / "proj"
    proj.mkdir()
    a = _session("proj", "proj-a")
    b = _session("proj", "proj-b")
    runner = _make_runner(tmp_path, {"proj": proj}, {"proj-a": a, "proj-b": b})

    d1 = await runner.submit(
        "alpha", "in session a", project_name="proj", parent_session_id="proj-a",
    )
    await runner.wait(d1.delegation_id, timeout=10)
    d2 = await runner.submit(
        "alpha", "in session b", project_name="proj", parent_session_id="proj-b",
    )
    await runner.wait(d2.delegation_id, timeout=10)

    runtime = runner.specialist_runtime
    assert [c["bound_before"] for c in runtime.calls] == [None, None]  # type: ignore[attr-defined]
    # Each minted its own; neither adopted the other's.
    assert a.specialist_sessions == {"alpha": "ses_bound_1"}
    assert b.specialist_sessions == {"alpha": "ses_bound_1"}
    assert a is not b


@pytest.mark.asyncio
async def test_two_specialists_in_one_session_are_separate(tmp_path: Path):
    """The map is keyed by name: a backend conversation is never handed
    to a frontend one, however they interleave."""
    proj = tmp_path / "proj"
    proj.mkdir()
    session = _session("proj", "proj-1")
    runner = _make_runner(tmp_path, {"proj": proj}, {"proj-1": session})

    for agent in ("backend-specialist", "frontend-specialist", "backend-specialist"):
        d = await runner.submit(
            agent, f"work for {agent}", project_name="proj",
            parent_session_id="proj-1",
        )
        await runner.wait(d.delegation_id, timeout=10)

    assert set(session.specialist_sessions) == {
        "backend-specialist",
        "frontend-specialist",
    }


# ---------------------------------------------------------------------------
# The anchor: chain root, not parent task
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_nested_defer_binds_to_the_root_chat_session(tmp_path: Path):
    """Depth 2: a task that defers again must land on the ROOT chat
    Session, not on the parent task.

    The store pins ``chain_root_id`` to the root chat delegation at
    every depth and ``chain_root_id != parent_task_id`` at depth 2 —
    the shape the real store contains (Sweave's ``7f6ae839717a``). So
    keying on the parent task would answer a different question.
    """
    proj = tmp_path / "proj"
    proj.mkdir()
    session = _session("proj", "proj-1")
    runner = _make_runner(tmp_path, {"proj": proj}, {"proj-1": session})

    # chat turn -> task (depth 1) -> task (depth 2), all one project.
    root = Delegation(
        delegation_id="chat-root", agent="orchestrator", task="go",
        project_name="proj", parent_session_id="proj-1", kind="chat",
    )
    mid = Delegation(
        delegation_id="task-mid", agent="backend-specialist", task="middle",
        project_name="proj", parent_task_id="chat-root",
        chain_root_id="chat-root", depth=1, kind="task",
    )
    leaf = Delegation(
        delegation_id="task-leaf", agent="reviewer-specialist", task="leaf",
        project_name="proj", parent_task_id="task-mid",
        chain_root_id="chat-root", depth=2, kind="task",
    )
    store = await runner._store_for(root)
    for rec in (root, mid, leaf):
        await store.add(rec)

    # The parent task's own session is None (only chat turns carry one);
    # resolution must therefore go through the chain root.
    assert leaf.parent_session_id is None
    assert mid.parent_session_id is None
    assert await runner._owning_session_id(leaf) == "proj-1"


@pytest.mark.asyncio
async def test_no_chain_means_no_owner_and_no_resume(tmp_path: Path):
    """A task submitted straight through the API has no chat Session.
    There is no owner, so there is nothing to resume and nothing to
    bind — a fresh conversation, never a guess."""
    proj = tmp_path / "proj"
    proj.mkdir()
    runner = _make_runner(tmp_path, {"proj": proj}, {})

    d = await runner.submit("alpha", "orphan task", project_name="proj")
    await runner.wait(d.delegation_id, timeout=10)

    runtime = runner.specialist_runtime
    assert runtime is not None
    assert runtime.calls[0]["had_binding"] is False  # type: ignore[attr-defined]
    assert runtime.calls[0]["bound_before"] is None  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_unknown_session_declines_the_binding(tmp_path: Path):
    """A dangling parent_session_id must not crash the turn and must
    not resume anything."""
    proj = tmp_path / "proj"
    proj.mkdir()
    runner = _make_runner(tmp_path, {"proj": proj}, {})

    d = await runner.submit(
        "alpha", "task", project_name="proj", parent_session_id="ghost-session",
    )
    final = await runner.wait(d.delegation_id, timeout=10)
    assert final is not None and final.status == "review"
    runtime = runner.specialist_runtime
    assert runtime is not None
    assert runtime.calls[0]["had_binding"] is False  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# The owner itself
# ---------------------------------------------------------------------------


def test_session_specialist_sessions_roundtrip(tmp_path: Path):
    s = _session("p", "p-1")
    s.specialist_sessions["alpha"] = "eng_1"
    s.specialist_sessions["beta"] = "eng_2"
    data = s.to_dict(include_messages=False)
    assert data["specialist_sessions"] == {"alpha": "eng_1", "beta": "eng_2"}
    back = Session.from_dict(data)
    assert back.specialist_sessions == {"alpha": "eng_1", "beta": "eng_2"}


def test_legacy_session_file_loads_with_empty_map(tmp_path: Path):
    """Pre-existing session files have no ``specialist_sessions`` key;
    they load as {} and mint on first dispatch. No schema bump."""
    legacy = {
        "id": "p-1",
        "project_name": "p",
        "name": "s",
        "created_at": "2026-09-01T00:00:00",
        "updated_at": "2026-09-01T00:00:00",
        "schema_version": 2,
        "message_count": 0,
    }
    s = Session.from_dict(legacy)
    assert s.specialist_sessions == {}


def test_specialist_sessions_persist_and_reload(tmp_path: Path):
    """The binding survives a restart: it is written to the session
    meta file, so a fresh serve finds the conversation again."""
    home = tmp_path / "home"
    pm = ProjectManager(home)
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    proj = pm.create_project("proj", str(proj_dir))
    session = pm.create_session(proj.name, "chat")
    session.specialist_sessions["alpha"] = "eng_persisted"
    pm.save_session(session)

    reloaded = ProjectManager(home)
    reloaded.load()
    got = reloaded.get_session_meta(session.id)
    assert got is not None
    assert got.specialist_sessions == {"alpha": "eng_persisted"}


# ---------------------------------------------------------------------------
# The config record cannot carry a session any more
# ---------------------------------------------------------------------------


def test_config_record_has_no_session_id_to_leak():
    s = Specialist(name="alpha", scope="global")
    assert "session_id" not in s.to_dict()
    assert "session_id" not in s.public_dict()
    assert not hasattr(s, "session_id")


def test_legacy_on_disk_session_id_is_ignored_and_dropped(tmp_path: Path):
    """A real ``agents.yaml`` from before the move carries a stale
    cross-project id. It must be ignored on load and gone after the
    next write, or the leak survives the upgrade."""
    from sweave.runtime.specialist_store import GlobalSpecialistStore

    path = tmp_path / "agents.yaml"
    path.write_text(
        json.dumps(
            {
                "specialists": [
                    {
                        "name": "software-engineer",
                        "scope": "global",
                        "is_orchestrator": False,
                        "role_ref": None,
                        "description": "",
                        "system_prompt": "",
                        "harness": "sweave-engine",
                        "worktree_policy": "none",
                        "current_model": None,
                        # The 2026-09-14 Sweave-project id, verbatim.
                        "session_id": "eng_be1457465ace",
                        "created_at": "2026-09-09T20:54:32",
                        "updated_at": "2026-09-19T03:48:29",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    store = GlobalSpecialistStore(path)
    rec = store.get("software-engineer")
    assert rec is not None
    # Ignored, and the attribute is gone entirely.
    assert not hasattr(rec, "session_id")
    assert "session_id" not in rec.to_dict()
