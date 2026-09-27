"""The change log is wired to every turn end (Step 1 of SESSION_CHANGE_LOG_PLAN).

The module's own tests prove the log works. These prove it is WIRED, which is
a different claim and the one the plan's §Granularity is actually about: a
record nothing writes is not a record.

The interesting case is the interruption the user cannot initiate. The copy
store's after-capture is reached from success, from a user Stop, and from a
crash -- but NOT from a cancel caused by server shutdown or an external
``task.cancel()``, which is why the one interruption nobody chose had no
boundary. The change log's after-capture therefore lives in the turn's
``finally``, where it covers every exit path by construction, and that is what
these tests pin: the log has an ``after`` boundary for all four.

Phase A only. Nothing here changes what undo reads; the log records.
"""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from sweave.chat.loop import ChatLoop
from sweave.chat.tools import tool_event
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.specialist_store import Specialist
from sweave.workspace.changes import ChangeLog


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True,
    )
    return result.stdout


class _Runtime:
    """A runtime that can succeed, hang, or blow up on demand."""

    def __init__(self, *, hang: bool = False, error: Exception | None = None):
        self.hang = hang
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def run(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        getter = kwargs.get("session_id_getter")
        setter = kwargs.get("session_id_setter")
        if getter is not None and setter is not None and not getter():
            setter("eng-stable")
        if self.error is not None:
            raise self.error
        if self.hang:
            await asyncio.Event().wait()
        return "ok"


def _git_project(tmp_path: Path):
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "wiring@example.invalid")
    _git(project, "config", "user.name", "Wiring Probe")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", "state.txt")
    _git(project, "commit", "-q", "-m", "base")
    direct = tmp_path / "direct"
    _git(project, "worktree", "add", "-q", "-b", "sweave/direct/s1", str(direct))
    return project, direct


def _setup(tmp_path: Path, runtime: _Runtime):
    project, direct = _git_project(tmp_path)
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s1"
    pm.save_session(session)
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
    return project, session, chat


def _log_for(pm: ProjectManager, project: Path) -> ChangeLog:
    return ChangeLog("demo", project,
                     metadata_dir=pm.projects_dir / "demo" / "changes")


def _boundaries(log: ChangeLog, session_id: str) -> list[tuple[str, str, bool]]:
    return [(c.turn_id, c.phase, c.complete)
            for c in log.changes(session_id)]


@pytest.mark.asyncio
async def test_a_normal_turn_records_before_and_after(tmp_path: Path):
    project, session, chat = _setup(tmp_path, _Runtime())
    await chat.run_turn(session_id=session.id, user_content="write",
                        mode="direct", operation_id="op-1", expected_revision=0)

    rows = _boundaries(_log_for(ProjectManager(base_path=tmp_path / "state"),
                                project), session.id)
    phases = [phase for _t, phase, _c in rows]
    assert phases == ["before", "after"], rows
    assert all(complete for _t, _p, complete in rows), rows


@pytest.mark.asyncio
async def test_a_crashed_turn_still_records_after(tmp_path: Path):
    """A provider error is finalised as an error turn, not raised at us."""
    project, session, chat = _setup(
        tmp_path, _Runtime(error=RuntimeError("provider exploded")))
    pm = ProjectManager(base_path=tmp_path / "state")

    await chat.run_turn(session_id=session.id, user_content="write",
                        mode="direct", operation_id="op-1", expected_revision=0)

    rows = _boundaries(_log_for(pm, project), session.id)
    assert [phase for _t, phase, _c in rows] == ["before", "after"], rows
    assert all(complete for _t, _p, complete in rows), rows


async def _await_boundary(pm, project, session, phase, timeout=15.0):
    """Poll until a boundary lands. A capture is ~430ms cold, but the turn
    has a lot of setup in front of it, so the wait is generous on purpose."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        rows = _log_for(pm, project).changes(session.id)
        if any(r.phase == phase for r in rows):
            return rows
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"no {phase} boundary within {timeout}s; got "
        f"{[(r.phase, r.complete) for r in _log_for(pm, project).changes(session.id)]}"
    )


@pytest.mark.asyncio
async def test_an_external_cancel_records_after(tmp_path: Path):
    """THE GAP.

    A cancel the user did not ask for -- server shutdown, an external
    ``task.cancel()`` -- is the one interruption with no boundary, because
    the copy store's after-capture has no call site on that branch. The change
    log's lives in the ``finally``, so it must land here.

    Two things this test has to get right, and both were wrong on the first
    attempt:

    - It must cancel the LOOP-OWNED task (``_active_turns[...].task``), not the
      ``run_turn`` task. ``run_turn`` shields the turn deliberately -- that is
      the client-refresh contract -- so cancelling the outer task leaves the
      turn running and the branch is never reached.
    - ``turn_timeout`` is raised well past the test, or the timeout resolves
      the hang first and the test stops being about cancellation at all.
    """
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "wiring@example.invalid")
    _git(project, "config", "user.name", "Wiring Probe")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", "state.txt")
    _git(project, "commit", "-q", "-m", "base")
    direct = tmp_path / "direct"
    _git(project, "worktree", "add", "-q", "-b", "sweave/direct/s1", str(direct))
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s1"
    pm.save_session(session)
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=_Runtime(hang=True),
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator", scope="project", is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=120.0,
    )
    log = ChangeLog("demo", project, metadata_dir=pm.projects_dir / "demo" / "changes")

    outer = asyncio.create_task(chat.run_turn(
        session_id=session.id, user_content="write", mode="direct",
        operation_id="op-1", expected_revision=0))

    await _await_boundary(pm, project, session, "before")
    entry = chat._active_turns.get(session.id)
    assert entry is not None and entry.task is not None
    # The interruption the user did not initiate: not via cancel_turn, so the
    # cancel flag is unset and the turn takes the non-Stop branch.
    entry.task.cancel()

    with pytest.raises((asyncio.CancelledError, Exception)):
        await outer
    await _await_boundary(pm, project, session, "after")

    rows = _boundaries(log, session.id)
    assert [phase for _t, phase, _c in rows] == ["before", "after"], rows
    assert all(complete for _t, _p, complete in rows), rows


@pytest.mark.asyncio
async def test_a_failed_log_capture_does_not_fail_the_turn(tmp_path: Path):
    """Phase A reads nothing from the log, so it must not be able to break a turn.

    The point of Phase A is that the log is a passenger. If recording a
    boundary could fail a turn, the overlap window would be a regression
    rather than a safe shadow.
    """
    project, session, chat = _setup(tmp_path, _Runtime())

    async def explode(*args: Any, **kwargs: Any):
        raise RuntimeError("log is down")

    chat._capture_change_log = explode  # type: ignore[assignment]
    result = await chat.run_turn(session_id=session.id, user_content="write",
                                 mode="direct", operation_id="op-1",
                                 expected_revision=0)
    assert result is not None
    assert result.get("content") == "ok"


@pytest.mark.asyncio
async def test_an_orchestrate_turn_records_nothing(tmp_path: Path):
    """No worktree means no boundary -- the log is per-worktree state."""
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init", "-q", "-b", "main")
    _git(project, "config", "user.email", "wiring@example.invalid")
    _git(project, "config", "user.name", "Wiring Probe")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", "state.txt")
    _git(project, "commit", "-q", "-m", "base")
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=_Runtime(),
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator", scope="project", is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=5,
    )

    await chat.run_turn(session_id=session.id, user_content="write",
                        mode="orchestrate", operation_id="op-1",
                        expected_revision=0)
    assert _log_for(pm, project).changes(session.id) == []


# -- Step 2: attribution rides the after record ---------------------------


class _WritingRuntime(_Runtime):
    """A runtime that writes files and reports the tools it used.

    The tools are fired through the real ``on_tool`` chain with the real
    ``tool_event`` shape, so this exercises the same path a live harness
    does -- not a hand-built dict that happens to match.
    """

    def __init__(self, *, writes: list[tuple[str, str]], bash_makes: list[str]):
        super().__init__()
        self.writes = writes
        self.bash_makes = bash_makes

    async def run(self, **kwargs: Any) -> str:
        await super().run(**kwargs)
        on_tool = kwargs.get("on_tool")
        worktree = Path(kwargs.get("worktree_path") or ".")
        for i, (tool, rel) in enumerate(self.writes):
            target = worktree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"written by {tool}\n", encoding="utf-8")
            if on_tool is not None:
                await on_tool(tool_event(f"w{i}", tool, {
                    "status": "completed",
                    "input": {"filePath": str(target)},
                }))
        for i, rel in enumerate(self.bash_makes):
            target = worktree / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("written by a shell\n", encoding="utf-8")
            if on_tool is not None:
                await on_tool(tool_event(f"b{i}", "bash", {
                    "status": "completed",
                    "input": {"command": f"cat > {rel}"},
                }))
        # A read that must NOT be attributed.
        if on_tool is not None:
            await on_tool(tool_event("r0", "read", {
                "status": "completed",
                "input": {"filePath": str(worktree / "state.txt")},
            }))
        return "ok"


@pytest.mark.asyncio
async def test_a_turn_records_the_paths_its_tools_claimed(tmp_path: Path):
    project, direct = _git_project(tmp_path)
    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s1"
    pm.save_session(session)
    chat = ChatLoop(
        project_manager=pm,
        specialist_runtime=_WritingRuntime(
            writes=[("write", "made_by_write.txt"), ("edit", "made_by_edit.txt")],
            bash_makes=["made_by_bash.txt"],
        ),
        specialist_factory=lambda name, project_name=None: Specialist(
            name="orchestrator", scope="project", is_orchestrator=True,
            system_prompt="seed",
        ),
        project_dir_resolver=lambda name: project,
        delegation_stores=PerProjectDelegationStores(),
        turn_timeout=10,
    )

    await chat.run_turn(session_id=session.id, user_content="write",
                        mode="direct", operation_id="op-1", expected_revision=0)

    log = _log_for(pm, project)
    rows = log.changes(session.id)
    after = [r for r in rows if r.phase == "after"]
    assert len(after) == 1, rows
    change = after[0]

    # Attributed: the two path-bearing writes. NOT the read, NOT the bash file.
    assert change.attributed_paths == ["made_by_edit.txt", "made_by_write.txt"]
    assert "state.txt" not in change.attributed_paths
    assert "made_by_bash.txt" not in change.attributed_paths

    # And the authority sees all three, naming the gap.
    rec = log.reconcile_turn(session.id, rows[0].turn_id)
    assert rec.complete is True
    assert set(rec.changed_paths) == {
        "made_by_write.txt", "made_by_edit.txt", "made_by_bash.txt"}
    assert rec.unattributed == ["made_by_bash.txt"]
    assert rec.phantom == []
