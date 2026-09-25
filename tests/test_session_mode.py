from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sweave.chat.loop import ChatLoop
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.specialist_store import Specialist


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


@pytest.mark.asyncio
async def test_mode_is_captured_per_message_without_rotating_session(tmp_path: Path):
    pm = ProjectManager(base_path=tmp_path / "projects")
    project_path = tmp_path / "project"
    project_path.mkdir()
    pm.create_project("demo", path=project_path)
    session = pm.create_session("demo", session_name="s1")
    direct_path = tmp_path / "direct"
    direct_path.mkdir()
    session.direct_worktree_path = str(direct_path)
    session.direct_branch = "sweave/direct/s1"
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
        project_dir_resolver=lambda name: project_path,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=5,
    )

    first = await chat.run_turn(
        session_id=session.id,
        user_content="write",
        mode="direct",
        operation_id="op-direct",
        expected_revision=0,
    )
    duplicate = await chat.run_turn(
        session_id=session.id,
        user_content="write",
        mode="direct",
        operation_id="op-direct",
        expected_revision=0,
    )
    assert duplicate["id"] == first["id"]
    await chat.run_turn(
        session_id=session.id,
        user_content="explain",
        mode="orchestrate",
        operation_id="op-orchestrate",
        expected_revision=1,
    )

    assert [call["orchestrator_mode"] for call in runtime.calls] == [
        "direct",
        "orchestrate",
    ]
    assert Path(runtime.calls[0]["worktree_path"]) == direct_path
    assert Path(runtime.calls[1]["worktree_path"]) == project_path
    assert session.orchestrator_session_id == "eng-stable"

    messages = pm.get_session(session.id).messages
    user_messages = [message for message in messages if message.role == "user"]
    assert [message.metadata["mode"] for message in user_messages] == [
        "direct",
        "orchestrate",
    ]
