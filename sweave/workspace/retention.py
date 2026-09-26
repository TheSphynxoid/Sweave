"""Snapshot retention: what a GC is allowed to remove.

Undo may target any user message (ruling 5), so every Direct turn's
before/after pair in a live session is a potential undo/redo target,
and a staged rollback additionally pins the worktrees it captured at
undo time. Retention therefore works by REACHABILITY first: the ledger
is only ever pruned outside that set, and the byte budget is enforced
by refusing new snapshots loudly rather than by expiring a snapshot a
session can still reach.

Two traps this module exists to avoid:

* ``ProjectManager.list_sessions`` returns META shells -- ``.messages``
  is empty until a transcript is faulted in. Walking that would make
  every snapshot look unreachable and GC the whole ledger, so bodies
  are faulted explicitly with ``get_session``.
* A transcript that should have messages and comes back empty means
  reachability cannot be proven. That raises instead of collecting:
  an undecidable ledger is not a licence to delete.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from sweave.workspace.snapshots import (
    DEFAULT_GC_KEEP_NEWEST,
    DEFAULT_GC_MIN_AGE_S,
    DEFAULT_LEDGER_BYTE_BUDGET,
    WorktreeSnapshotStore,
)


class RetentionUndecidable(RuntimeError):
    """Reachability could not be proven, so nothing may be collected."""


def _sessions_with_bodies(project_manager: Any, project_name: str) -> list[Any]:
    """Sessions for *project_name* with their transcripts faulted in.

    Two ways reachability can silently come back empty, both of which
    would read as "nothing to protect" and let GC delete live undo
    points, so both raise instead:

    * an UNLOADED manager (``ProjectManager()`` does not load on
      construction -- ``load()`` is explicit), so a caller that forgot
      it sees zero sessions;
    * a session whose transcript should have messages and reads back
      empty.
    """
    sessions: list[Any] = []
    for shell in project_manager.list_sessions(project_name) or []:
        session = project_manager.get_session(shell.id) or shell
        expected = int(getattr(session, "message_count", 0) or 0)
        messages = getattr(session, "messages", None) or []
        if expected and not messages:
            raise RetentionUndecidable(
                f"Session '{session.id}' reports {expected} messages but its "
                "transcript could not be read; snapshot GC refuses to guess "
                "which snapshots are still undoable."
            )
        sessions.append(session)
    if not sessions:
        sessions_dir = Path(project_manager.projects_dir) / project_name / "sessions"
        try:
            on_disk = any(sessions_dir.glob("*.json"))
        except OSError:
            on_disk = False
        if on_disk:
            raise RetentionUndecidable(
                f"Project '{project_name}' has sessions on disk but none are "
                "loaded; snapshot GC refuses to treat an unreadable thread "
                "list as 'nothing to protect'."
            )
    return sessions


def reachable_turn_ids(sessions: list[Any]) -> set[str]:
    """Turn ids a live session could still undo or redo.

    An active user message's ``turn_id`` is a target whenever undo could
    name it, so all of them count -- not just the newest. Undo-hidden
    and superseded rows are excluded: the hidden tail is committed (or
    still staged in ``undo_state``, which is collected separately), so
    its turns are no longer user-reachable.
    """
    turn_ids: set[str] = set()
    for session in sessions:
        for message in getattr(session, "messages", None) or []:
            if getattr(message, "role", None) != "user":
                continue
            metadata = getattr(message, "metadata", None) or {}
            if metadata.get("undo_hidden") or metadata.get("superseded"):
                continue
            turn_id = metadata.get("turn_id")
            if isinstance(turn_id, str) and turn_id:
                turn_ids.add(turn_id)
        state = getattr(session, "undo_state", None)
        if isinstance(state, dict):
            for turn_id in state.get("turn_ids") or []:
                if isinstance(turn_id, str) and turn_id:
                    turn_ids.add(turn_id)
    return turn_ids


def reachable_snapshot_ids(
    sessions: list[Any], store: WorktreeSnapshotStore
) -> set[str]:
    """Snapshot ids those sessions still depend on.

    Two sources: the before/after pairs of every undoable turn, and the
    exact ids a staged rollback pinned (including the ``undo_current``
    capture redo replays from).
    """
    by_turn: dict[str, list[str]] = {}
    for manifest in store.inventory():
        turn_id = str(manifest.get("turn_id") or "")
        snapshot_id = str(manifest.get("snapshot_id") or "")
        if not turn_id or not snapshot_id:
            continue
        by_turn.setdefault(turn_id, []).append(snapshot_id)
    reachable: set[str] = set()
    for turn_id in reachable_turn_ids(sessions):
        reachable.update(by_turn.get(turn_id, ()))
    for session in sessions:
        state = getattr(session, "undo_state", None)
        if not isinstance(state, dict):
            continue
        for pair in state.get("worktrees") or []:
            if not isinstance(pair, dict):
                continue
            for key in ("before", "after", "redo", "current"):
                value = pair.get(key)
                if isinstance(value, str) and value:
                    reachable.add(value)
    return reachable


def plan_project_gc(
    project_manager: Any,
    project_dir: Path,
    project_name: str,
    *,
    byte_budget: int | None = None,
    keep_newest: int = DEFAULT_GC_KEEP_NEWEST,
    min_age_s: float = DEFAULT_GC_MIN_AGE_S,
    store: WorktreeSnapshotStore | None = None,
) -> dict[str, Any]:
    """Dry-run the GC for one project. Never deletes.

    ``byte_budget=None`` (the default) means "collect every eligible
    orphan" -- what an operator asking for a GC expects. Passing a budget
    switches to budget-driven mode: the walk stops as soon as the ledger
    fits, so it frees only what it must. The automatic ceiling that
    refuses new snapshots is a separate thing
    (``WorktreeSnapshotStore.enforce_budget``).

    Raises ``RetentionUndecidable`` when a transcript cannot be read --
    an unreadable thread must not be read as "nothing to protect".
    """
    ledger = store or WorktreeSnapshotStore(project_dir)
    sessions = _sessions_with_bodies(project_manager, project_name)
    reachable = reachable_snapshot_ids(sessions, ledger)
    plan = ledger.plan_gc(
        reachable=reachable,
        keep_newest=keep_newest,
        min_age_s=min_age_s,
        byte_budget=byte_budget,
    )
    plan["reachable"] = len(reachable)
    plan["byte_budget"] = byte_budget
    plan["usage"] = ledger.usage()
    return plan


def run_project_gc(
    project_manager: Any,
    project_dir: Path,
    project_name: str,
    *,
    byte_budget: int | None = None,
    keep_newest: int = DEFAULT_GC_KEEP_NEWEST,
    min_age_s: float = DEFAULT_GC_MIN_AGE_S,
) -> dict[str, Any]:
    """Plan + apply. Returns what was removed and the resulting usage."""
    plan = plan_project_gc(
        project_manager,
        project_dir,
        project_name,
        byte_budget=byte_budget,
        keep_newest=keep_newest,
        min_age_s=min_age_s,
    )
    ledger = WorktreeSnapshotStore(project_dir)
    return ledger.run_gc(plan)
