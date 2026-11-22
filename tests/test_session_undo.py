from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from sweave.chat.loop import ChatLoop, UndoConflict
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import Delegation, PerProjectDelegationStores
from sweave.runtime.specialist_store import Specialist
from sweave.web.routers.projects import MessageCreate, api_add_message
from tests.undo_backends import (
    BACKENDS,
    DualCapture,
    forbid_copy_store,
    select_backend,
)


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout


class _Runtime:
    def __init__(self) -> None:
        self.calls = 0

    async def run(self, **kwargs: Any) -> str:
        self.calls += 1
        worktree = Path(kwargs["worktree_path"])
        (worktree / "state.txt").write_text(f"changed-{self.calls}\n", encoding="utf-8")
        _git(worktree, "add", "state.txt")
        _git(worktree, "commit", "-m", f"turn-{self.calls}")
        return "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_staged_undo_redo_and_replacement_message(
    tmp_path: Path, backend: str, monkeypatch: Any
):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init")
    _git(project, "config", "user.email", "undo@example.invalid")
    _git(project, "config", "user.name", "Undo Probe")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", "state.txt")
    _git(project, "commit", "-m", "base")
    direct = tmp_path / "direct"
    _git(project, "worktree", "add", "-b", "sweave/direct/session", str(direct))

    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    select_backend(backend, pm, "demo")
    if backend == "log":
        forbid_copy_store(monkeypatch)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/session"
    pm.save_session(session)

    runtime = _Runtime()
    chat = ChatLoop(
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

    first = await chat.run_turn(
        session_id=session.id,
        user_content="first",
        mode="direct",
        operation_id="send-1",
        expected_revision=0,
    )
    second = await chat.run_turn(
        session_id=session.id,
        user_content="second",
        mode="direct",
        operation_id="send-2",
        expected_revision=1,
    )
    user_id = pm.get_session(session.id).messages[0].id
    assert (direct / "state.txt").read_text(encoding="utf-8") == "changed-2\n"

    staged = await chat.undo_turn(
        session_id=session.id,
        message_id=user_id,
        operation_id="undo-1",
        expected_revision=2,
    )
    assert staged["undo_state"]["status"] == "staged"
    assert (direct / "state.txt").read_text(encoding="utf-8") == "base\n"
    assert all(
        message["id"] not in {first["id"], second["id"]}
        for message in staged["session"]["messages"]
    )

    redone = await chat.redo_turn(
        session_id=session.id,
        operation_id="redo-1",
        expected_revision=3,
    )
    assert redone["undo_state"] is None
    assert (direct / "state.txt").read_text(encoding="utf-8") == "changed-2\n"
    assert any(message["id"] == first["id"] for message in redone["session"]["messages"])
    assert any(message["id"] == second["id"] for message in redone["session"]["messages"])

    await chat.undo_turn(
        session_id=session.id,
        message_id=user_id,
        operation_id="undo-2",
        expected_revision=4,
    )
    await chat.run_turn(
        session_id=session.id,
        user_content="replacement",
        mode="direct",
        operation_id="send-3",
        expected_revision=5,
    )
    visible = pm.get_session(session.id).to_dict()["messages"]
    assert [message["content"] for message in visible if message["role"] == "user"] == [
        "replacement"
    ]
    assert (direct / "state.txt").read_text(encoding="utf-8") == "changed-3\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", BACKENDS)
async def test_undo_aggregates_later_turns_and_removes_created_worktrees(
    tmp_path: Path, backend: str, monkeypatch: Any
):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init")
    _git(project, "config", "user.email", "undo@example.invalid")
    _git(project, "config", "user.name", "Undo Probe")
    (project / ".gitignore").write_text(".sweave/\n", encoding="utf-8")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", ".")
    _git(project, "commit", "-m", "base")
    base = _git(project, "rev-parse", "HEAD").strip()

    direct = tmp_path / "direct"
    child_one = tmp_path / "child-one"
    child_two = tmp_path / "child-two"
    _git(project, "worktree", "add", "-b", "sweave/direct/session", str(direct))
    _git(project, "worktree", "add", "-b", "sweave/child/one", str(child_one))
    _git(project, "worktree", "add", "-b", "sweave/child/two", str(child_two))

    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    select_backend(backend, pm, "demo")
    if backend == "log":
        forbid_copy_store(monkeypatch)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/session"
    pm.save_session(session)
    first = pm.append_message(
        session.id,
        "user",
        "first",
        metadata={"mode": "direct", "turn_id": "turn-1"},
    )
    second = pm.append_message(
        session.id,
        "user",
        "second",
        metadata={"mode": "direct", "turn_id": "turn-2"},
    )

    store = DualCapture(project, pm, "demo")
    store.capture(
        session_id=session.id,
        turn_id="turn-1",
        worktree_path=direct,
        phase="before",
        branch="sweave/direct/session",
    )
    (direct / "state.txt").write_text("changed-1\n", encoding="utf-8")
    _git(direct, "add", "state.txt")
    _git(direct, "commit", "-m", "turn-1")
    store.capture(
        session_id=session.id,
        turn_id="turn-1",
        worktree_path=direct,
        phase="after",
        branch="sweave/direct/session",
    )
    store.capture(
        session_id=session.id,
        turn_id="turn-2",
        worktree_path=direct,
        phase="before",
        branch="sweave/direct/session",
    )
    (direct / "state.txt").write_text("changed-2\n", encoding="utf-8")
    _git(direct, "add", "state.txt")
    _git(direct, "commit", "-m", "turn-2")
    store.capture(
        session_id=session.id,
        turn_id="turn-2",
        worktree_path=direct,
        phase="after",
        branch="sweave/direct/session",
    )

    child_one_before = store.capture(
        session_id=session.id,
        turn_id="turn-1",
        worktree_path=child_one,
        phase="before",
        branch="sweave/child/one",
        created=True,
    )
    (child_one / "state.txt").write_text("child-one\n", encoding="utf-8")
    _git(child_one, "add", "state.txt")
    _git(child_one, "commit", "-m", "child-one")
    store.capture(
        session_id=session.id,
        turn_id="turn-1",
        worktree_path=child_one,
        phase="after",
        branch="sweave/child/one",
    )
    _git(project, "worktree", "remove", "--force", str(child_one))

    child_two_before = store.capture(
        session_id=session.id,
        turn_id="turn-2",
        worktree_path=child_two,
        phase="before",
        branch="sweave/child/two",
        created=True,
    )
    (child_two / "state.txt").write_text("child-two\n", encoding="utf-8")
    _git(child_two, "add", "state.txt")
    _git(child_two, "commit", "-m", "child-two")
    store.capture(
        session_id=session.id,
        turn_id="turn-2",
        worktree_path=child_two,
        phase="after",
        branch="sweave/child/two",
    )
    _git(project, "worktree", "remove", "--force", str(child_two))

    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=_Runtime(),
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator",
            scope="project",
            is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
    )
    (direct / "state.txt").write_text("human edit\n", encoding="utf-8")
    with pytest.raises(UndoConflict):
        await chat.undo_turn(
            session_id=session.id,
            message_id=first.id,
            operation_id="undo-conflict",
            expected_revision=pm.get_session(session.id).revision,
        )
    assert (direct / "state.txt").read_text(encoding="utf-8") == "human edit\n"
    (direct / "state.txt").write_text("changed-2\n", encoding="utf-8")

    result = await chat.undo_turn(
        session_id=session.id,
        message_id=first.id,
        operation_id="undo-descendants",
        expected_revision=pm.get_session(session.id).revision,
    )

    assert result["undo_state"]["status"] == "staged"
    assert (direct / "state.txt").read_text(encoding="utf-8") == "base\n"
    assert not child_one.exists()
    assert not child_two.exists()
    assert _git(project, "rev-parse", "refs/heads/sweave/child/one").strip() == base
    assert _git(project, "rev-parse", "refs/heads/sweave/child/two").strip() == base
    assert all(
        message["id"] not in {first.id, second.id}
        for message in result["session"]["messages"]
    )
    assert child_one_before["head"] == base
    assert child_two_before["head"] == base

    redone = await chat.redo_turn(
        session_id=session.id,
        operation_id="redo-descendants",
        expected_revision=pm.get_session(session.id).revision,
    )
    assert redone["undo_state"] is None
    assert (direct / "state.txt").read_text(encoding="utf-8") == "changed-2\n"
    assert (child_one / "state.txt").read_text(encoding="utf-8") == "child-one\n"
    assert (child_two / "state.txt").read_text(encoding="utf-8") == "child-two\n"
    assert any(message["id"] == first.id for message in redone["session"]["messages"])
    assert any(message["id"] == second.id for message in redone["session"]["messages"])


@pytest.mark.asyncio
async def test_undo_rejects_live_descendant_delegation(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    target = pm.append_message(
        session.id,
        "user",
        "first",
        metadata={"mode": "direct", "turn_id": "turn-1"},
    )
    stores = PerProjectDelegationStores()
    store = await stores.for_project(project)
    await store.add(
        Delegation(
            delegation_id="child-1",
            parent_session_id=session.id,
            project_name="demo",
            chain_root_id="turn-1",
            status="running",
        )
    )
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=_Runtime(),
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator",
            scope="project",
            is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=stores,
    )
    with pytest.raises(UndoConflict):
        await chat.undo_turn(
            session_id=session.id,
            message_id=target.id,
            operation_id="undo-live",
            expected_revision=pm.get_session(session.id).revision,
        )


@pytest.mark.asyncio
async def test_message_route_forwards_per_message_mode_and_revision():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    loop = SimpleNamespace(run_turn=AsyncMock(return_value={"id": "a1"}))
    state = SimpleNamespace(chat_loop=loop)
    result = await api_add_message(
        "s1",
        MessageCreate(
            role="user",
            content="hello",
            mode="direct",
            operation_id="op-1",
            expected_revision=4,
        ),
        state,
    )
    assert result["assistant"] == {"id": "a1"}
    loop.run_turn.assert_awaited_once_with(
        session_id="s1",
        user_content="hello",
        mode="direct",
        operation_id="op-1",
        expected_revision=4,
    )
