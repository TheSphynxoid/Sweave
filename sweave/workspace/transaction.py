"""The transaction half: intent, cursor, resume. Relocated from ``chat/loop.py``.

This is the machinery that closed lifecycle Step 4, moved here because the
plan's owner table says so: "the phase of a multi-target mutation (intent +
cursor + resume)" is owned by the change log, not by ``ChatLoop``. It is NOT
redesigned. Every rule, refusal, and ordering constraint below is the shipped
one, and the gate for the move is the existing suite (15 tests over
``test_undo_apply_cursor.py`` + ``test_session_undo.py``) passing **unmodified**.

Why the move matters, and why it had to be its own step: the transaction half
is generic, has exactly one consumer, and read as an appendage bolted onto
``undo_turn``. Given a second consumer it deserves its own module. Doing the
move BEFORE the log's apply is what keeps there from ever being a moment with
two copies of the cursor/resume logic -- the same shape as the copy-store vs
tree-log overlap the plan calls its top risk.

What stayed in ``ChatLoop``, and why (the plan lists these as part of the
transaction half; they are not, and lumping them in would have moved a shared
mechanism onto a new owner for no reason):

* ``undo_turn`` / ``redo_turn`` -- the COMMAND surface: validation, the
  session revision/receipt state machine, and the conversation effects. Not
  transaction state.
* ``begin_session_operation`` and ``Session.undo_state`` -- the *operation
  receipt* mechanism, which send/rerun/cancel use too, and a session meta
  field respectively. Moving either would put a shared primitive on a new
  owner and a durable field somewhere other than where old rows live.

The worktree backend is the seam Phase A/B needs. ``ChatLoop`` asks
:attr:`RollbackTransaction.backend` which store answers; ``ChangeLog`` implements
the log-backed one. Exactly one is live per project, chosen by the phase
switch -- never merged, never dual-read (a merged read is two answers wearing
one API, and the disagreement is invisible exactly when it matters).
"""

from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

#: The phase vocabulary. Durable: these strings live in ``Session.undo_state``
#: on disk, so renaming one is a migration, not an edit.
UNDO_APPLYING = "applying"
UNDO_STAGED = "staged"
UNDO_COMMITTING = "committing"

#: Phases a transaction can be resumed FROM. ``staged`` is excluded on purpose:
#: a staged rollback is waiting for the user's next message, not half-applied.
UNDO_PENDING_PHASES = (UNDO_APPLYING, UNDO_COMMITTING)


class UndoNotAvailable(ValueError):
    """This rollback cannot be offered at all (no recorded state, an
    Orchestrate turn in range, a legacy turn with no ledger).

    A ``ValueError`` because the router maps it to a 4xx: the request is
    well-formed and the answer is "not available", not "something broke".
    """


class UndoConflict(RuntimeError):
    """This rollback is refused because the world moved (drift, a live
    descendant, a recreated worktree).

    A ``RuntimeError`` because the same request is fine in general and only
    conflicts right now. The distinction is load-bearing in the router, so
    these base classes moved WITH the half rather than being re-declared.
    """


class WorktreeBackend(Protocol):
    """What the transaction half needs from a per-worktree state store.

    Deliberately narrow, and shaped by what the cursor logic actually asks
    rather than by either store's full surface. ``snapshot_id`` is the generic
    name for "a recorded state of one worktree" -- a manifest id in the
    snapshot store, a tree sha in the change log.
    """

    def list_for_turn(self, turn_id: str) -> list[dict[str, Any]]:
        """Every recorded state for a turn."""

    def matches(self, state_id: str) -> bool:
        """Is the worktree exactly at this recorded state?"""

    def at_target(self, state_id: str, *, removed: bool = False) -> bool:
        """Has this recorded state's operation already happened?"""

    async def restore(
        self, state_id: str, *, expected_state_id: str | None,
        allow_missing: bool = False,
    ) -> Path: ...

    async def remove(
        self, state_id: str, *, expected_state_id: str | None,
    ) -> None: ...

    async def capture_current(
        self, *, session_id: str, turn_id: str, worktree_path: Path,
        branch: str | None,
    ) -> str:
        """Record the worktree as it is now (an undo's redo target)."""


#: The refusal for a pair aimed at the main checkout. Error text is part of
#: the contract: it is the copy store's message, byte for byte.
MAIN_CHECKOUT_PROTECTED = "The main project checkout is protected"


class SnapshotStoreBackend:
    """The Phase A backend: the copy-based ledger in ``workspace/snapshots.py``.

    An adapter, not a subclass, and it exists to translate one vocabulary into
    the protocol's. A manifest's ``snapshot_id`` is a "recorded state of one
    worktree" here called a ``state_id``, because in the log that same thing
    is a tree sha -- and the transaction half must not be able to tell which
    store it is driving, or the day the log backs it, every ``pair[...]``
    lookup becomes a place that only works for one of them.

    Retired in Step 4, when this is no longer selected for any project.
    """

    def __init__(self, store: Any) -> None:
        self.store = store

    @classmethod
    def for_project(cls, project_dir: Path) -> SnapshotStoreBackend:
        from sweave.workspace.snapshots import WorktreeSnapshotStore

        return cls(WorktreeSnapshotStore(project_dir))

    def list_for_turn(self, turn_id: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for manifest in self.store.list_for_turn(turn_id):
            out.append(
                {
                    "state_id": str(manifest.get("snapshot_id") or ""),
                    "worktree_path": manifest.get("worktree_path"),
                    "phase": manifest.get("phase"),
                    "branch": manifest.get("branch"),
                    "created": bool(manifest.get("created")),
                }
            )
        return out

    def matches(self, state_id: str) -> bool:
        return self.store.matches(state_id)

    def at_target(self, state_id: str, *, removed: bool = False) -> bool:
        return self.store.at_target(state_id, removed=removed)

    async def restore(
        self, state_id: str, *, expected_state_id: str | None,
        allow_missing: bool = False,
    ) -> Path:
        from sweave.workspace.snapshots import SnapshotRestoreConflict

        try:
            return await self.store.arestore(
                state_id,
                expected_snapshot_id=expected_state_id,
                allow_missing=allow_missing,
            )
        except SnapshotRestoreConflict as exc:
            raise UndoConflict(str(exc)) from exc

    async def remove(
        self, state_id: str, *, expected_state_id: str | None,
    ) -> None:
        from sweave.workspace.snapshots import SnapshotRestoreConflict

        try:
            await self.store.aremove(
                state_id, expected_snapshot_id=expected_state_id,
            )
        except SnapshotRestoreConflict as exc:
            raise UndoConflict(str(exc)) from exc

    async def capture_current(
        self, *, session_id: str, turn_id: str, worktree_path: Path,
        branch: str | None,
    ) -> str:
        manifest = await self.store.acapture(
            session_id=session_id,
            turn_id=turn_id,
            worktree_path=worktree_path,
            phase="undo_current",
            branch=branch,
        )
        return str(manifest["snapshot_id"])


class RollbackTransaction:
    """Intent, cursor, and resume for a multi-worktree rollback.

    Collaborators are injected rather than reached for, because the whole
    point of the move is that this half no longer depends on ``ChatLoop``. The
    four hooks it needs from its host are exactly the ones that are genuinely
    chat-shaped -- saving a session, resolving a project dir, taking the
    session lock, and cutting the engine journal -- plus ``emit`` for the
    session invalidation a live client needs to see a recovery land.
    """

    def __init__(
        self,
        *,
        project_manager: Any,
        project_dir_resolver: Any,
        backend_for: Any,
        lock_for: Any,
        engine_history_cut: Any,
        emit: Any = None,
    ) -> None:
        self.project_manager = project_manager
        self.project_dir_resolver = project_dir_resolver
        self.backend_for = backend_for
        self.lock_for = lock_for
        self.engine_history_cut = engine_history_cut
        self.emit = emit

    # -- backend --------------------------------------------------------

    def backend(self, project_dir: Path) -> WorktreeBackend:
        return self.backend_for(project_dir)

    # -- intent ---------------------------------------------------------

    def plan(
        self,
        project_dir: Path,
        turn_ids: list[str],
        direct_worktree: Path | None,
    ) -> list[dict[str, Any]]:
        """Group a range's recorded states into one pair per worktree.

        The `before` is the first boundary for the worktree and the `after` the
        last, so a range spanning several turns still rolls the worktree back
        to where the range started. A worktree the range CREATED becomes a
        removal rather than a restore -- except the session's own direct
        worktree, which predates the range by construction.
        """
        store = self.backend(project_dir)
        grouped: dict[str, dict[str, Any]] = {}
        for turn_id in turn_ids:
            records = store.list_for_turn(turn_id)
            if not records:
                raise UndoNotAvailable(
                    f"Turn '{turn_id}' has no worktree snapshot ledger"
                )
            for record in records:
                path = str(record.get("worktree_path") or "")
                if not path:
                    continue
                entry = grouped.setdefault(path, {})
                if record.get("phase") == "before" and not entry.get("before"):
                    entry["before"] = str(record["state_id"])
                    entry["branch"] = str(record.get("branch") or "")
                if record.get("phase") == "after":
                    entry["after"] = str(record["state_id"])
                if record.get("created"):
                    entry["created"] = True
        if not grouped:
            raise UndoNotAvailable("The undo range has no worktree snapshots")
        direct = Path(direct_worktree).resolve() if direct_worktree else None
        pairs: list[dict[str, Any]] = []
        for path, entry in grouped.items():
            if not entry.get("before") or not entry.get("after"):
                raise UndoNotAvailable(
                    f"Turn snapshots are incomplete for worktree '{path}'"
                )
            action = (
                "remove"
                if entry.get("created")
                and (direct is None or Path(path).resolve() != direct)
                else "restore"
            )
            pairs.append(
                {
                    "worktree_path": path,
                    "branch": str(entry.get("branch") or ""),
                    "before": str(entry["before"]),
                    "after": str(entry["after"]),
                    "action": action,
                }
            )
        return pairs

    def validate(
        self,
        project_dir: Path,
        pairs: list[dict[str, Any]],
        direction: str,
    ) -> None:
        """Refuse a transaction whose worktrees are not where it expects.

        Run over the WHOLE plan before the first mutation on a fresh command
        (so a rejected undo changes nothing), and per pair when a resume
        re-enters mid-transaction.
        """
        store = self.backend(project_dir)
        for pair in pairs:
            path = Path(pair["worktree_path"])
            action = pair.get("action", "restore")
            if direction == "undo":
                if path.exists():
                    if not store.matches(pair["after"]):
                        raise UndoConflict(
                            f"Worktree changed since the last snapshot: {path}"
                        )
                elif not pair.get("allow_missing"):
                    raise UndoConflict(
                        f"Worktree was removed after the snapshot: {path}"
                    )
            elif action == "remove":
                if path.exists():
                    raise UndoConflict(
                        f"Worktree was recreated before redo: {path}"
                    )
            elif not store.matches(pair["before"]):
                raise UndoConflict(f"Worktree changed since undo: {path}")

    # -- cursor ---------------------------------------------------------

    @staticmethod
    def cursor(state: dict[str, Any]) -> int:
        """Index of the next worktree to apply.

        A state staged before the cursor existed carries none and had already
        applied every pair, so an absent cursor means "done" for a staged state
        and "start" for an in-flight one.
        """
        pairs = state.get("worktrees") or []
        found = state.get("cursor")
        if not isinstance(found, int):
            return len(pairs) if state.get("status") == UNDO_STAGED else 0
        return max(0, min(int(found), len(pairs)))

    def _advance_cursor(self, session: Any, position: int) -> None:
        state = session.undo_state
        if not isinstance(state, dict):
            return
        state["cursor"] = int(position)
        state["updated_at"] = datetime.now().isoformat()
        self.project_manager.save_session(session)

    def _settled(
        self, store: WorktreeBackend, pair: dict[str, Any], direction: str
    ) -> bool:
        """True when the worktree already sits at the transaction's target.

        This is what makes a replay idempotent: a crash between the restore
        and the cursor write leaves the tree at its target with the cursor
        still behind it, and the resume must recognise that instead of
        restoring a second time. A removal's target includes the branch
        rewind, not just the missing checkout.
        """
        if pair.get("action") == "remove":
            if direction == "undo":
                return store.at_target(str(pair["before"]), removed=True)
            return store.at_target(str(pair["redo"]))
        target = pair.get("before") if direction == "undo" else pair.get("redo")
        if not target:
            return False
        return store.matches(str(target))

    async def _apply_pair(
        self,
        store: WorktreeBackend,
        pair: dict[str, Any],
        direction: str,
        project_dir: Path | None = None,
    ) -> None:
        """Restore (or remove/recreate) ONE worktree of the transaction.

        The main-checkout protect lives HERE, once, for every backend (3b.2):
        a pair aimed at the project's own checkout is refused before any
        backend is called. The copy store keeps its own check until Step 4
        deletes it; this one is the owner.
        """
        if project_dir is not None and (
            Path(pair["worktree_path"]).resolve() == Path(project_dir).resolve()
        ):
            raise UndoConflict(MAIN_CHECKOUT_PROTECTED)
        if pair.get("action") == "remove":
            if direction == "undo":
                await store.remove(
                    pair["before"], expected_state_id=pair["after"],
                )
            else:
                await store.restore(
                    pair["redo"], expected_state_id=None,
                )
        elif direction == "undo":
            await store.restore(
                pair["before"],
                expected_state_id=pair["after"],
                allow_missing=bool(pair.get("allow_missing")),
            )
        else:
            await store.restore(
                pair["redo"], expected_state_id=pair["before"],
            )

    async def apply(
        self,
        session: Any,
        project_dir: Path,
        direction: str,
        *,
        resuming: bool = False,
    ) -> int:
        """Apply every remaining worktree, one cursor step at a time.

        The cursor is persisted after each worktree, so a process that dies
        here leaves a transaction that names exactly how far it got. Pairs
        already at their target are skipped, so replaying the plan finishes the
        tail without touching what is done. Returns how many worktrees this
        call actually mutated.
        """
        state = session.undo_state
        if not isinstance(state, dict):
            return 0
        pairs = state.get("worktrees") or []
        position = self.cursor(state)
        store = self.backend(project_dir)
        applied = 0
        for index in range(position, len(pairs)):
            pair = pairs[index]
            if self._settled(store, pair, direction):
                self._advance_cursor(session, index + 1)
                continue
            if resuming:
                # A resume cannot pre-validate the whole plan (the early
                # pairs are already rolled back), so each remaining pair is
                # checked as it is reached. Drift here is the crash window's
                # human edit: refuse, never repair.
                self.validate(project_dir, [pair], direction)
            await self._apply_pair(store, pair, direction, project_dir)
            applied += 1
            self._advance_cursor(session, index + 1)
        return applied

    # -- conversation tail ----------------------------------------------

    async def stage_tail(self, session: Any) -> None:
        """Hide the undone tail, then mark the transaction staged.

        The body write comes BEFORE the status flip, and both steps are
        idempotent, so a crash between them replays into the same outcome.
        ``hidden_message_ids`` stays the set this transaction actually hid --
        rows hidden by an EARLIER, already-committed rollback are deliberately
        left out, or a redo would resurrect a tail the user replaced.
        """
        state = session.undo_state
        if not isinstance(state, dict):
            return
        hidden_ids: list[str] = list(state.get("hidden_message_ids") or [])
        target_index = int(state.get("target_index") or 0)
        for message in session.messages[target_index:]:
            if message.metadata.get("undo_hidden"):
                continue
            message.metadata["undo_hidden"] = True
            hidden_ids.append(message.id)
        state["hidden_message_ids"] = hidden_ids
        self.project_manager.save_messages(session)
        state["status"] = UNDO_STAGED
        state["cursor"] = len(state.get("worktrees") or [])
        state["updated_at"] = datetime.now().isoformat()
        self.project_manager.save_session(session)

    def clear_tail(self, session: Any) -> None:
        """Un-hide exactly what the staged rollback hid, and clear it."""
        state = session.undo_state if isinstance(session.undo_state, dict) else {}
        hidden_ids = set(state.get("hidden_message_ids") or [])
        for message in session.messages:
            if message.id in hidden_ids:
                message.metadata.pop("undo_hidden", None)
        session.undo_state = None
        self.project_manager.save_messages(session)

    @staticmethod
    def pending(session: Any) -> dict[str, Any] | None:
        state = getattr(session, "undo_state", None)
        if isinstance(state, dict) and state.get("status") in UNDO_PENDING_PHASES:
            return state
        return None

    # -- tracing --------------------------------------------------------

    @staticmethod
    def trace_id(session_id: str) -> str:
        return f"undo-{session_id}"

    async def trace(
        self,
        session_id: str,
        event: str,
        payload: dict[str, Any],
        *,
        publish: bool = False,
    ) -> None:
        """Trace a rollback transaction event under the session's own id.

        Undo runs outside any chat turn, so it has no delegation to hang a
        trace off; ``undo-{session_id}`` gives every rollback of a session one
        greppable file. ``publish`` also pushes the session invalidation a live
        client needs to see a recovery land.
        """
        from sweave.runtime.trace_log import TraceLog

        record = {"session_id": session_id, **payload}
        try:
            TraceLog(self.trace_id(session_id)).append(event, record)
        except OSError as exc:  # a full disk must not fail a rollback
            logger.warning("Undo trace append failed (%s): %s", event, exc)
        if publish and self.emit is not None:
            await self.emit("session.undo_changed", {"id": session_id, **record})

    # -- resume ---------------------------------------------------------

    async def resume_session(self, session_id: str) -> dict[str, Any] | None:
        """Finish a transaction a previous process left half-applied.

        No-ops unless the session carries an in-flight phase. Refuses (leaving
        the phase in place, loudly) when a remaining worktree drifted: a guard
        can refuse, never repair, so a half-applied rollback is surfaced rather
        than forced through.
        """
        session = self.project_manager.get_session(session_id)
        if self.pending(session) is None:
            return None
        lock = await self.lock_for(session_id)
        async with lock:
            session = self.project_manager.get_session(session_id) or session
            state = self.pending(session)
            if state is None:
                return None
            direction = str(state.get("direction") or "undo")
            summary: dict[str, Any] = {
                "direction": direction,
                "operation_id": state.get("driving_operation_id"),
                "resumed_from_cursor": self.cursor(state),
                "worktrees": len(state.get("worktrees") or []),
            }
            await self.trace(session_id, "undo_recovery_started", summary)
            if state.get("status") == UNDO_COMMITTING:
                # The engine cut is a pointer set, so replaying it is
                # idempotent; only the clear was missing.
                await self.engine_history_cut(session, state)
                self.clear_tail(session)
                await self.trace(
                    session_id,
                    "undo_recovery_completed",
                    {**summary, "status": "cleared", "applied": 0},
                    publish=True,
                )
                return {"status": "cleared", "resumed": True, "applied": 0}
            project_dir = self.project_dir_resolver(session.project_name)
            if project_dir is None:
                raise UndoConflict("The project directory is unavailable")
            try:
                applied = await self.apply(
                    session, project_dir, direction, resuming=True
                )
                if direction == "undo":
                    await self.stage_tail(session)
                    status = UNDO_STAGED
                else:
                    self.clear_tail(session)
                    status = "cleared"
            except UndoConflict as exc:
                await self.trace(
                    session_id,
                    "undo_recovery_blocked",
                    {**summary, "error": str(exc)},
                    publish=True,
                )
                raise
            await self.trace(
                session_id,
                "undo_recovery_completed",
                {**summary, "status": status, "applied": applied},
                publish=True,
            )
            # Settle the receipt the dead process left in flight, so a client
            # that retries that operation id replays the finished answer
            # instead of colliding with it. Only for the undo directions: a
            # `committing` transaction is driven by a send/rerun whose result
            # shape is a turn, not a session.
            driving = state.get("driving_operation_id")
            if isinstance(driving, str) and driving:
                self.project_manager.complete_session_operation(
                    session_id,
                    driving,
                    result={
                        "session": session.to_dict(),
                        "undo_state": session.undo_state,
                        "resumed": True,
                    },
                )
            return {"status": status, "resumed": True, "applied": applied}

    async def resume_all(self) -> dict[str, Any]:
        """Boot recovery: finish every rollback a previous process left
        half-applied, before any new turn can be accepted.

        The per-command resume is the backstop; this is the eager half of the
        ruling, so a restarted server does not sit on worktrees it already
        rolled back. A session whose recovery is refused is reported, never
        raised: one unwedged thread must not stop boot.
        """
        resumed: list[str] = []
        blocked: list[dict[str, str]] = []
        for project in self.project_manager.list_projects():
            for shell in self.project_manager.list_sessions(project.name) or []:
                session = self.project_manager.get_session(shell.id) or shell
                if self.pending(session) is None:
                    continue
                try:
                    await self.resume_session(shell.id)
                    resumed.append(shell.id)
                except (UndoConflict, UndoNotAvailable, ValueError) as exc:
                    blocked.append({"session_id": shell.id, "error": str(exc)})
                    logger.warning(
                        "Boot recovery: rollback recovery refused for %s: %s",
                        shell.id,
                        exc,
                    )
        return {"resumed": resumed, "blocked": blocked}
