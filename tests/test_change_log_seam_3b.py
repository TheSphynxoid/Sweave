"""Change-log Step 3b.2: the backend seam, widened (SESSION_CHANGE_LOG_PLAN.md).

Two owners move to where the plan's owner table puts them, with no behaviour
change in Phase A:

* the redo target an undo captures goes through the selected backend
  (``WorktreeBackend.capture_current``), not a copy store ``undo_turn`` built
  itself -- a second reader decision is what §Authority handoff forbids;
* the main-checkout protect is the transaction's, once, for every backend,
  checked before any backend call.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from sweave.workspace.transaction import (
    UNDO_APPLYING,
    RollbackTransaction,
    UndoConflict,
)


class _FakeBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []

    def list_for_turn(self, turn_id: str) -> list[dict[str, Any]]:
        return []

    def matches(self, state_id: str) -> bool:
        return False

    def at_target(self, state_id: str, *, removed: bool = False) -> bool:
        return False

    async def restore(self, state_id, *, expected_state_id, allow_missing=False):
        self.calls.append(("restore", state_id))
        return Path(".")

    async def remove(self, state_id, *, expected_state_id):
        self.calls.append(("remove", state_id))

    async def capture_current(self, *, session_id, turn_id, worktree_path, branch):
        self.calls.append(("capture_current", str(worktree_path)))
        return "current-1"


def _txn(backend: _FakeBackend) -> RollbackTransaction:
    return RollbackTransaction(
        project_manager=MagicMock(),
        project_dir_resolver=lambda name: None,
        backend_for=lambda project_dir: backend,
        lock_for=None,
        engine_history_cut=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["restore", "remove"])
@pytest.mark.parametrize("direction", ["undo", "redo"])
async def test_a_pair_aimed_at_the_main_checkout_is_refused_before_the_backend(
    tmp_path, action, direction
):
    project = tmp_path / "project"
    project.mkdir()
    backend = _FakeBackend()
    session = SimpleNamespace(
        undo_state={
            "status": UNDO_APPLYING,
            "worktrees": [
                {
                    "worktree_path": str(project),
                    "before": "b", "after": "a", "redo": "r",
                    "action": action,
                }
            ],
            "cursor": 0,
        }
    )
    with pytest.raises(UndoConflict, match="The main project checkout is protected"):
        await _txn(backend).apply(session, project, direction)
    assert backend.calls == []


@pytest.mark.asyncio
async def test_a_pair_on_another_worktree_still_reaches_the_backend(tmp_path):
    project = tmp_path / "project"
    other = tmp_path / "wt"
    project.mkdir()
    other.mkdir()
    backend = _FakeBackend()
    session = SimpleNamespace(
        undo_state={
            "status": UNDO_APPLYING,
            "worktrees": [
                {"worktree_path": str(other), "before": "b", "after": "a",
                 "action": "restore"}
            ],
            "cursor": 0,
        }
    )
    assert await _txn(backend).apply(session, project, "undo") == 1
    assert backend.calls == [("restore", "b")]


@pytest.mark.asyncio
async def test_undo_captures_the_redo_target_through_the_selected_backend(
    tmp_path, monkeypatch
):
    """The undo_current capture is the backend's: under Phase B the redo
    target must never be written to, or read from, the copy store."""
    from tests.test_undo_apply_cursor import _make_chat, _one_turn_with_a_child

    ctx = await _one_turn_with_a_child(tmp_path)
    chat = _make_chat(ctx["pm"], ctx["project"], ctx["runtime"])
    real = chat._worktree_backend_for
    captured: list[str] = []

    def spying_backend(project_dir: Path) -> Any:
        backend = real(project_dir)
        original = backend.capture_current

        async def capture_current(**kwargs: Any) -> str:
            captured.append(str(kwargs["worktree_path"]))
            return await original(**kwargs)

        backend.capture_current = capture_current
        return backend

    monkeypatch.setattr(chat, "_worktree_backend_for", spying_backend)
    await chat.undo_turn(
        session_id=ctx["session_id"],
        message_id=ctx["target_id"],
        operation_id="undo-seam",
        expected_revision=ctx["pm"].get_session(ctx["session_id"]).revision,
    )
    # The direct worktree exists, so its current state is captured; the
    # child was retired, so it has none to capture.
    assert [Path(p).resolve() for p in captured] == [ctx["direct"].resolve()]
