"""Legacy-history coverage (SESSION_LIFECYCLE_PLAN Step 2/§6).

Sessions created before per-message mode capture carry user rows with
NO ``mode`` and NO ``turn_id``. They must keep working: readable, rerunnable
(back-filling the field on the row it touches), and honestly un-undoable --
there is no snapshot ledger to roll back to, and the plan forbids inventing
one. A staged undo must also stay out of the model's context: the
transcript reference filters undo-hidden rows, so a rolled-back tail is
absent from the next prompt.

Migration is LAZY by design: nothing rewrites old rows, so a legacy session
loads on old data and only NEW turns carry the modern shape.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from sweave.chat.loop import ChatLoop, UndoNotAvailable
from sweave.projects import ProjectManager
from sweave.runtime.delegation_store import PerProjectDelegationStores
from sweave.runtime.specialist_store import Specialist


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
        return "ok"


def _legacy_session(tmp_path: Path):
    """A Direct session whose first user row predates the capture."""
    project = tmp_path / "project"
    project.mkdir()
    _git(project, "init")
    _git(project, "config", "user.email", "legacy@example.invalid")
    _git(project, "config", "user.name", "Legacy Probe")
    (project / "state.txt").write_text("base\n", encoding="utf-8")
    _git(project, "add", "state.txt")
    _git(project, "commit", "-m", "base")
    direct = tmp_path / "direct"
    _git(project, "worktree", "add", "-b", "sweave/direct/s1", str(direct))

    pm = ProjectManager(base_path=tmp_path / "state")
    pm.create_project("demo", path=project)
    session = pm.create_session("demo", session_name="s1")
    session.mode = "direct"
    session.direct_worktree_path = str(direct)
    session.direct_branch = "sweave/direct/s1"
    # The legacy row: no mode, no turn_id, no envelope facts.
    session.add_message(role="user", content="ancient question")
    session.add_message(role="assistant", content="ancient answer")
    pm.save_messages(session)
    pm.save_session(session)
    return pm, project, session


def _loop(pm: ProjectManager, project: Path) -> ChatLoop:
    return ChatLoop(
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
        turn_timeout=5,
    )


def _legacy_row(pm: ProjectManager, session_id: str):
    return next(
        m
        for m in pm.get_session(session_id).messages
        if m.content == "ancient question"
    )


@pytest.mark.asyncio
async def test_legacy_turn_is_not_undoable_and_says_why(tmp_path: Path):
    """No ledger means no rollback. The refusal is explicit and typed --
    it must never half-apply to the worktree."""
    pm, project, session = _legacy_session(tmp_path)
    chat = _loop(pm, project)
    legacy = _legacy_row(pm, session.id)

    with pytest.raises(UndoNotAvailable) as excinfo:
        await chat.undo_turn(
            session_id=session.id,
            message_id=legacy.id,
            operation_id="undo-legacy",
            expected_revision=pm.get_session(session.id).revision,
        )
    assert "snapshot ledger" in str(excinfo.value)
    # Nothing staged, nothing hidden, worktree untouched.
    assert pm.get_session(session.id).undo_state is None
    assert not pm.get_session(session.id).messages[0].metadata.get("undo_hidden")
    assert (Path(session.direct_worktree_path) / "state.txt").read_text(
        encoding="utf-8"
    ) == "base\n"


@pytest.mark.asyncio
async def test_legacy_turn_rerun_backfills_the_captured_mode(tmp_path: Path):
    """Rerun is the lazy-migration path: a pure retry reuses the row, so
    the legacy prompt itself gains the modern shape and the answer it
    produced becomes history."""
    pm, project, session = _legacy_session(tmp_path)
    chat = _loop(pm, project)
    legacy = _legacy_row(pm, session.id)

    await chat.rerun_turn(
        session_id=session.id,
        from_message_id=legacy.id,
        mode="direct",
        operation_id="rerun-legacy",
        expected_revision=pm.get_session(session.id).revision,
    )

    migrated = _legacy_row(pm, session.id)
    assert migrated.id == legacy.id  # same row: a retry does not duplicate
    assert migrated.metadata["mode"] == "direct"
    assert migrated.metadata["turn_id"].startswith("chat-")
    assert migrated.metadata["context_epoch"].startswith("ep_")
    assert migrated.metadata["write_policy"] == "direct_full"
    # The answer the legacy prompt produced is now audit trail.
    ancient_answer = pm.get_session(session.id).messages[1]
    assert ancient_answer.metadata.get("superseded") is True
    # And the session's authoritative envelope is this turn's.
    assert pm.get_session(session.id).last_turn_envelope["turn_id"] == (
        migrated.metadata["turn_id"]
    )


@pytest.mark.asyncio
async def test_a_new_turn_after_legacy_history_is_modern(tmp_path: Path):
    """No bulk migration: a legacy session loads as-is, and only the new
    turn carries mode/turn_id/envelope facts."""
    pm, project, session = _legacy_session(tmp_path)
    chat = _loop(pm, project)

    await chat.run_turn(
        session_id=session.id,
        user_content="modern question",
        mode="direct",
        operation_id="op-1",
        expected_revision=pm.get_session(session.id).revision,
    )

    fresh = next(
        m
        for m in pm.get_session(session.id).messages
        if m.content == "modern question"
    )
    assert fresh.metadata["mode"] == "direct"
    assert fresh.metadata["turn_id"].startswith("chat-")
    assert fresh.metadata["context_epoch"].startswith("ep_")
    # The legacy rows keep their original (absent) metadata, and the
    # session envelope is the modern turn's.
    assert _legacy_row(pm, session.id).metadata.get("turn_id") is None
    envelope = pm.get_session(session.id).last_turn_envelope
    assert envelope["mode"] == "direct"
    assert envelope["base_commit"] is not None


def test_transcript_reference_excludes_undo_hidden_messages():
    """A staged rollback must be invisible to the model: the undone tail
    is neither counted nor quoted in the next prompt (ruling 7).

    Same shape as the superseded-tries pin in
    ``tests/test_m1_7_step4_transcript.py`` -- undo-hidden rows are the
    same class of thing for a stronger reason: the user asked for that
    history to be rolled back.
    """
    from sweave.chat.transcript import _transcript_reference

    def msg(role: str, content: str, *, hidden: bool = False, superseded: bool = False):
        m = type("M", (), {"role": role, "content": content})()
        metadata: dict[str, Any] = {}
        if hidden:
            metadata["undo_hidden"] = True
        if superseded:
            metadata["superseded"] = True
        m.metadata = metadata
        return m

    reference = _transcript_reference(
        transcript_messages=[
            msg("user", "live question"),
            msg("assistant", "live answer"),
            msg("user", "rolled back question", hidden=True),
            msg("assistant", "rolled back answer", hidden=True),
            msg("user", "superseded try", superseded=True),
        ],
        budget=500,
    )
    assert "5 messages" not in reference
    assert "2 messages" in reference
    assert "live question" in reference
    assert "rolled back" not in reference
    assert "superseded try" not in reference
    # A history of nothing but hidden rows produces no reference at all,
    # rather than an empty-sounding one.
    assert _transcript_reference(
        transcript_messages=[msg("user", "rolled back", hidden=True)],
        budget=500,
    ) == ""
