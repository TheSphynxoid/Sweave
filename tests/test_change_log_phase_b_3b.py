"""Change-log Step 3b.4: a project in Phase B (SESSION_CHANGE_LOG_PLAN.md).

The plan's end-to-end gate: flip a scratch project to Phase B and run
send -> undo -> redo through ``ChatLoop`` with NO copy-store files written for
that project. Under Phase B the copy store is read-only legacy (§Authority
handoff), so its writers stop too, and the log's capture becomes the guard a
Direct turn cannot run without -- the role the copy store's capture had.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from sweave.chat.loop import ChatLoop
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.specialist_store import Specialist
from sweave.workspace.changes import CAPTURE_MODE_RAW, ChangeLog
from tests.undo_backends import forbid_copy_store, select_backend


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    ).stdout


def _copy_store_files(project: Path) -> list[Path]:
    root = project / ".sweave" / "snapshots"
    return [p for p in root.rglob("*") if p.is_file()] if root.exists() else []


class _Runtime:
    def __init__(self) -> None:
        self.calls = 0

    async def run(self, **kwargs: Any) -> str:
        self.calls += 1
        worktree = Path(kwargs["worktree_path"])
        (worktree / "state.txt").write_bytes(f"changed-{self.calls}\r\n".encode())
        (worktree / f"new-{self.calls}.txt").write_bytes(b"lf only\n")
        return "ok"

    async def rewrite_history_before(self, **kwargs: Any) -> str:
        return "reverted"


def _setup(tmp_path: Path) -> dict[str, Any]:
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "phaseb@example.invalid")
    _git(project, "config", "user.name", "Phase B Probe")
    _git(project, "config", "core.autocrlf", "true")
    (project / ".gitignore").write_text(".sweave/\n", encoding="utf-8")
    (project / "state.txt").write_bytes(b"base\n")
    _git(project, "add", ".")
    _git(project, "commit", "-q", "-m", "base")
    direct = tmp_path / "direct"
    _git(project, "worktree", "add", "-q", "-b", "sweave/direct/s", str(direct))
    (direct / "mixed.txt").write_bytes(b"a\r\nb\nc\r\n")

    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    select_backend("log", pm, "demo")
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s"
    pm.save_session(session)
    runtime = _Runtime()
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=runtime,
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator", scope="project", is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=5,
    )
    return {"project": project, "direct": direct, "pm": pm,
            "session_id": session.id, "chat": chat, "runtime": runtime}


@pytest.mark.asyncio
async def test_send_undo_redo_in_phase_b_writes_no_copy_store_files(
    tmp_path, monkeypatch
):
    ctx = _setup(tmp_path)
    forbid_copy_store(monkeypatch)
    pm, chat, direct = ctx["pm"], ctx["chat"], ctx["direct"]
    sid = ctx["session_id"]
    # Whatever checkout wrote (CRLF under autocrlf=true): byte-exact means
    # THESE bytes come back, not a normalized spelling of them.
    original = (direct / "state.txt").read_bytes()

    await chat.run_turn(session_id=sid, user_content="go", mode="direct",
                        operation_id="send-1", expected_revision=0)
    assert (direct / "state.txt").read_bytes() == b"changed-1\r\n"
    rows = ChangeLog("demo", ctx["project"],
                     metadata_dir=pm.change_log_dir("demo")).changes(sid)
    # One before (the guard) and one after (the finally), both raw.
    assert [r.phase for r in rows] == ["before", "after"]
    assert all(r.capture_mode == CAPTURE_MODE_RAW and r.complete for r in rows)

    target = pm.get_session(sid).messages[0].id
    await chat.undo_turn(session_id=sid, message_id=target,
                         operation_id="undo-1",
                         expected_revision=pm.get_session(sid).revision)
    assert (direct / "state.txt").read_bytes() == original
    assert (direct / "mixed.txt").read_bytes() == b"a\r\nb\nc\r\n"
    assert not (direct / "new-1.txt").exists()

    await chat.redo_turn(session_id=sid, operation_id="redo-1",
                         expected_revision=pm.get_session(sid).revision)
    assert (direct / "state.txt").read_bytes() == b"changed-1\r\n"
    assert (direct / "new-1.txt").read_bytes() == b"lf only\n"

    assert _copy_store_files(ctx["project"]) == []


@pytest.mark.asyncio
async def test_a_failed_log_capture_refuses_the_turn_in_phase_b(tmp_path):
    """The log is the guard now: a Direct turn with no undo point is the
    silent degradation the plan exists to prevent, so it is refused."""
    ctx = _setup(tmp_path)
    info = ctx["project"] / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("*.txt text\n", encoding="utf-8")
    result = await ctx["chat"].run_turn(
        session_id=ctx["session_id"], user_content="go", mode="direct",
        operation_id="send-1", expected_revision=0,
    )
    assert "worktree snapshot unavailable" in result["content"]
    assert ctx["runtime"].calls == 0
    assert _copy_store_files(ctx["project"]) == []


@pytest.mark.asyncio
async def test_a_child_in_phase_b_writes_the_log_and_not_the_copy_store(tmp_path):
    from sweave.runtime.delegation_store import Delegation
    from sweave.runtime.job_runner import JobRunner

    ctx = _setup(tmp_path)
    project, pm = ctx["project"], ctx["pm"]
    child = tmp_path / "child"
    _git(project, "worktree", "add", "-q", "-b", "sweave/c/b", str(child), "HEAD")
    runner = JobRunner(
        delegate_tool=MagicMock(),
        delegation_stores=PerProjectDelegationStores(),
        project_dir_resolver=lambda name: project,
        change_log_dir_resolver=pm.change_log_dir,
    )
    delegation = Delegation(
        agent="backend", kind="task", parent_session_id=ctx["session_id"],
        project_name="demo", worktree_path=str(child), branch="sweave/c/b",
        chain_root_id="chat-turn-1",
    )
    assert await runner._capture_task_snapshot(delegation, MagicMock(), "before",
                                               created=True)
    assert _copy_store_files(project) == []
    rows = ChangeLog("demo", project, metadata_dir=pm.change_log_dir("demo")).changes(
        ctx["session_id"]
    )
    assert [(r.phase, r.created) for r in rows] == [("before", True)]

    # And a capture the log cannot make fails the child, as a copy-store
    # failure does in Phase A.
    info = project / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "attributes").write_text("*.txt text\n", encoding="utf-8")
    assert not await runner._capture_task_snapshot(delegation, MagicMock(), "after")
