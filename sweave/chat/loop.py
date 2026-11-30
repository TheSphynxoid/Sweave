"""Chat loop: the orchestrator's per-turn conversation driver.

M1.7 step 2: POST /api/sessions/{id}/messages (user role) -> persist
message -> create a chat-turn Delegation (kind=chat, agent=orchestrator,
depth=0; Direct mode uses the session's dedicated worktree) -> run the
orchestrator specialist through SpecialistRuntime -> persist the assistant reply.

Per-session serial queue: an asyncio.Lock keyed by session_id. A second
user message arriving while a turn is already active is REJECTED as
``TurnActiveError`` (HTTP 409; the double-send guard) -- the old
lock-as-queue semantics wait-hidden multi-minute HTTP hangs, and a
refreshed client could never see the queued message. Concurrent calls
on different sessions are independent.

Turn execution is DETACHED from the HTTP handler: ``run_turn`` spawns
the turn into a task held by the loop and shields it, so a client
refresh/disconnect cancels the POST but not the turn -- the reply is
still persisted + emitted when it finishes. The loop's turn-activity
registry (``_active_turns``) is the client-refresh recovery surface:
``active_turn_snapshot`` (served by GET /api/sessions/{id}/turn)
carries the delegation id, phase and the already-streamed text, and
the streaming coalescer accumulates + periodically persists the
partial reply onto the delegation record so a hard server death
leaves it on disk (boot recovery marks the stale record failed and
keeps the partial output).

Orchestrator binding: the durable opencode session id lives on the
Session record (Session.orchestrator_session_id, M1.7 step 1), not on
the Specialist record. The runtime gets session_id_getter /
session_id_setter callbacks that close over the in-memory Session
record (the ChatLoop also persists the Session so the binding survives
a server restart; the same field is in the Session's on-disk JSON).

Auto-done (M1.7 step 3 will revisit): for now a chat turn that
finishes successfully transitions the delegation to "review" via the
runtime's existing code path; a follow-up auto-promote to "done" lands
in step 3. Step 5's live gate will exercise the auto-done path.

Error handling: if the runtime errors, TimeoutErrors, or the orchestrator
serve is unreachable, the chat loop persists an assistant message
that explains the failure explicitly. There is no silent fallback to
the rule-router for chat (the orchestrator is the only consumer of
chat messages; the rule-router is the fallback for direct task
submissions only).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from sweave.chat import titling as titling_mod
from sweave.chat.envelope import build_turn_envelope, envelope_facts
from sweave.chat.streaming import ChatDeltaCoalescer
from sweave.projects import SESSION_MODES, ProjectManager
from sweave.runtime.agent_permission import orchestrator_mode_notice
from sweave.runtime.delegation_store import (
    CANCELLED_BY_USER_ERROR,
    Delegation,
    PerProjectDelegationStores,
    in_join_set,
    is_join_settled,
    read_resume_note,
    was_delivered_in_turn,
)
from sweave.runtime.handoff_types import HANDOFF_KIND
from sweave.runtime.specialist_runtime import SpecialistRuntime, write_policy_for_mode
from sweave.runtime.specialist_store import Specialist, parse_model_ref
from sweave.security import slugify
from sweave.timestamps import stamp
from sweave.workspace.snapshots import (
    DEFAULT_LEDGER_BYTE_BUDGET,
    SnapshotBudgetExceeded,
    WorktreeSnapshotStore,
)

# The transaction half (intent, cursor, resume) now lives here, per the
# change-log plan's owner table. The phase constants below are re-exported
# rather than deleted: they are DURABLE strings that live in
# `Session.undo_state["status"]` on disk, and other modules import them from
# this one.
from sweave.workspace.transaction import (
    UNDO_APPLYING,
    UNDO_COMMITTING,
    UNDO_PENDING_PHASES,
    UNDO_STAGED,
    RollbackTransaction,
    SnapshotStoreBackend,
    UndoConflict,
    UndoNotAvailable,
)

__all__ = [
    "UNDO_APPLYING",
    "UNDO_COMMITTING",
    "UNDO_PENDING_PHASES",
    "UNDO_STAGED",
    "ChatLoop",
    "RollbackTransaction",
    "TurnActiveError",
    "UndoConflict",
    "UndoNotAvailable",
]

logger = logging.getLogger(__name__)

# Staged-rollback transaction phases (``Session.undo_state["status"]``).
#
# ``applying`` is a write-ahead-log state: the plan is durable and some
# worktrees may already be rolled back, but the conversation tail has not
# been hidden yet. ``staged`` is the settled, reversible state a redo
# replays from. ``committing`` is the same WAL discipline on the other
# side of the ledger -- the engine history cut is in flight, so the
# staged state must survive a crash until the cut is known to have
# landed.
# (Defined in sweave/workspace/transaction.py and imported above; see the
# note there on why renaming one is a migration.)


class TurnActiveError(RuntimeError):
    """A turn is already active (or in flight) for the session.

    Raised by :meth:`ChatLoop.run_turn` / :meth:`ChatLoop.rerun_turn`
    as the double-send guard: a second POST while a turn is running is
    REJECTED (HTTP 409), not silently queued -- a queued POST would hang
    the client's HTTP request for up to ``turn_timeout`` with no UI
    feedback, and a refreshed client cannot see it waiting.

    ``snapshot`` carries the active turn's state in exactly the shape
    ``GET /api/sessions/{id}/turn`` returns, so the router can hand the
    client the same recovery payload in the 409 response.
    """

    def __init__(self, message: str, snapshot: dict[str, Any]) -> None:
        super().__init__(message)
        self.snapshot = snapshot


class StaleOperationError(RuntimeError):
    """A mutating command's receipt exists but the command never finished.

    Raised when a client reuses an ``operation_id`` whose receipt is
    still in flight while NOTHING is running -- the signature of a
    process that died between accepting the command and completing it.
    It is deliberately not a :class:`TurnActiveError`: there is no turn
    to reconnect to, and answering with a fabricated running-turn
    snapshot would leave the client retrying a turn that does not exist.
    """


def _normalise_turn_mode(mode: str | None, fallback: str | None = None) -> str:
    value = mode or fallback or "orchestrate"
    if value not in SESSION_MODES:
        raise ValueError(f"Unknown turn mode: {value!r}")
    return value


@dataclass
class _ActiveTurn:
    """The running turn's live state for one session (in-memory registry).

    This is the server's half of the client-refresh recovery contract:
    a freshly loaded page calls ``GET /api/sessions/{id}/turn`` and gets
    this snapshot instead of seeing a dead ``idle`` thread.

    * ``stream_text`` / ``thinking_text`` accumulate the partial reply /
      reasoning emitted so far (the coalescer's emit closure appends),
      so a re-subscriber gets the current text, not just "a turn exists".
      Both reset when the turn advances to a new round (first turn ->
      synthesis): the prior round's text is already persisted as its
      own assistant message, so the snapshot always describes the
      CURRENT bubble, never a mix of rounds.
    * ``round`` (0 = first turn, 1 = synthesis) scopes the snapshot to
      the live round's bubble (multi-message turns, 2026-09-11).
    * ``pending_question`` is True while a blocking human question
      (ask_human / permission) holds the turn open (M1.11).
    * ``tools`` accumulates the current round's compact tool rows
      (chat transparency: one row per callID, latest status wins).
      Reset on round change like the text accumulators.
    * ``durable_until`` tracks the last periodic persist of the partial
      text onto the delegation record (see ChatLoop.stream_persist_interval).
    """

    session_id: str
    delegation_id: str | None = None
    registered_at: datetime = field(default_factory=datetime.now)
    stream_text: str = ""
    thinking_text: str = ""
    round: int = 0
    pending_question: bool = False
    task: asyncio.Task | None = None
    tools: list = field(default_factory=list)
    # Change log Step 2: the turn's path attributor, published here because
    # `_on_tool` (which feeds it) and the `finally` that records the turn's
    # after-boundary (which reads it) are in different scopes. Not part of
    # `snapshot()` -- this is bookkeeping for the log, not client state.
    attributor: Any = None

    def snapshot(self) -> dict[str, Any]:
        if self.pending_question:
            phase = "question"
        elif self.stream_text or self.thinking_text or self.tools:
            phase = "streaming"
        else:
            phase = "waiting"
        return {
            "session_id": self.session_id,
            "delegation_id": self.delegation_id,
            "status": "running",
            "phase": phase,
            "started_at": stamp(self.registered_at),
            "stream_text": self.stream_text,
            "thinking_text": self.thinking_text,
            "round": self.round,
            "pending_question": self.pending_question,
            "tools": list(self.tools),
        }


# Silence-class turn failures: the declared-stalled turn is KILLED
# (KILL_ON_SILENCE, plus an explicit kill-verify on the timeout path,
# whose task.cancel carries no abort) and the session is ALWAYS kept.
# No-rotation invariant (user ruling): a stop kills the work, never
# the conversation — retry continues the same session. Content errors
# (auth/model rejections, validation) need no kill: the session is
# healthy and the failure is the reply.
STALE_SESSION_ERROR_MARKERS: tuple[str, ...] = (
    "stalled after",  # stall watchdog (_send_message)
    "turn exceeded",  # turn_timeout in _run_orchestrator_turn
    "ReadTimeout",  # httpx gave up first (shouldn't win anymore)
    "incomplete turn",  # stream ended without a terminal flag
)


def _is_stale_session_error(error_text: str) -> bool:
    """True iff a ``[chat error: ...]`` text is silence-class."""
    return any(m in error_text for m in STALE_SESSION_ERROR_MARKERS)


def _is_reviewer_agent(agent_name: Any) -> bool:
    """True when an agent name is the reviewer role. Name-shaped
    heuristic for the review-backstop coverage check — the
    verdict/fix_of links are the primary signals, this catches
    reviewer children that never filed either. One owner:
    :func:`sweave.runtime.review.is_reviewer_agent`."""
    from sweave.runtime.review import is_reviewer_agent

    return is_reviewer_agent(agent_name)


def _build_review_task(
    target: Any, request: dict[str, Any], project_dir: Any = None
) -> str:
    """Compose the reviewer brief for one uncovered review target.
    One owner: :func:`sweave.runtime.review.build_review_brief` (the
    review packet: task, report, where the change is, the method)."""
    from sweave.runtime.review import build_review_brief

    return build_review_brief(target, request, project_dir)


def direct_worktree_task_id(session_id: str) -> str:
    """The strict-slug worktree task id for a chat session's direct
    workspace.

    Session ids embed the project name (``{project}-{ts}-{hex}``,
    :meth:`sweave.projects.ProjectManager.create_session`), and project
    names may be any path-safe human name — non-ASCII and long both
    legal per ``require_safe_identifier``. Worktree ids, though, must
    pass ``require_strict_identifier`` (``[A-Za-z0-9._-]``, ≤128) —
    the one gate every worktree path, branch name and git argv element
    goes through. So: slug via the shared primitive (non-ASCII
    collapses, length capped), then a short digest of the FULL session
    id, so a truncated slug can never collide with another session
    from the same long-named project. (2026-10-06 audit: the old
    inline slug kept Unicode alnum characters uncapped and was
    rejected by the gate — every direct turn on such a project failed
    with ``UnsafeIdentifier`` before any work ran.)
    """
    raw = str(session_id)
    slug = slugify(raw, field="session_id", max_len=100)
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:8]
    return f"direct-{slug}-{digest}"


def child_escalation_lines(agent: str, rec: dict[str, Any] | None) -> list[str]:
    """Synthesis lines for one child's escalation record.

    2026-10-02 security pass: the question text is CHILD-AUTHORED
    (whichever agent called the tool); only the answer is
    human-supplied. Both sides are labelled so the model never reads
    child text as human instruction. A notice that a human ask
    replaced in the one-slot store rides on the record as
    ``superseded_notice`` and is shown too (A4 dogfood run,
    2026-11-23), so the orchestrator still reads it.
    """
    if not isinstance(rec, dict) or rec.get("status") not in {
        "pending",
        "answered",
        "skipped",
        "timeout",
    }:
        return []
    lines = [
        f"Child {agent} escalation "
        f"({rec.get('kind', 'escalation')}/{rec.get('status')}): "
        f"[child-authored] Q: {str(rec.get('question', '')).strip()} "
        f"[human-supplied] A: "
        f"{str(rec.get('response', '') or '').strip() or '(pending)'}"
    ]
    carried = rec.get("superseded_notice")
    if isinstance(carried, dict) and str(carried.get("question") or "").strip():
        lines.append(
            f"Child {agent} notice (superseded by the ask above): "
            f"[child-authored] {str(carried.get('question')).strip()}"
        )
    return lines


class ChatLoop:
    """The orchestrator chat loop, one per server.

    Constructed in the FastAPI lifespan; :meth:`run_turn` is called per
    user message. The class owns the per-session asyncio locks that
    enforce serial conversation semantics.
    """

    def __init__(
        self,
        *,
        project_manager: ProjectManager,
        specialist_runtime: SpecialistRuntime,
        specialist_factory: Callable[[str, str | None], Specialist | None],
        project_dir_resolver: Callable[[str | None], Path | None],
        delegation_stores: PerProjectDelegationStores,
        event_bus: Any = None,
        turn_timeout: float = 14400.0,
        model_resolver: Callable[[str, str | None], str | None] | None = None,
        synthesis_token_cap: int = 8_000,
        # M1.7 step 4: transcript system hooks. The ChatLoop is the
        # composer driver; the backend hooks are passed in so the
        # loop stays decoupled from MemoryTool / GitSnapshotter.
        memory_recall: Any = None,
        memory_bank_id_resolver: Callable[[str], str | None] | None = None,
        memory_whats_new_recall: Any = None,
        git_snapshotter: Any = None,
        # M1.8: streaming knobs. The runtime builds a
        # ``ChatDeltaCoalescer`` per turn and emits ``chat.delta``
        # events on the WSEventBus while the orchestrator replies.
        # The persisted ``message.added`` event (Step 2 final) is
        # authoritative; the chat.delta events are partial
        # snapshots the UI uses for incremental rendering.
        stream_coalesce_ms: int = 100,
        stream_char_threshold: int = 64,
        # M1.11: escalation store for blocking questions. When the
        # orchestrator calls ask_human during its turn, the MCP call
        # returns immediately but the turn stays open (no assistant
        # persisted) until answered | skipped. None = legacy path.
        escalation_store: Any = None,
        # Stop button (2026-09-14): the JobRunner owns the child
        # delegation tasks, so subtree cancel routes through it.
        # None = legacy path (parent turn cancels, live children
        # keep running into the Children lane).
        job_runner: Any = None,
        # Retry budget (turn_retries setting, default 3): retries AFTER
        # the first provider attempt on engine turns (opencode retries
        # inside its own stack). Hot-reloaded like turn_timeout; None
        # keeps the sidecar default. A per-turn project overlay value
        # wins over this singleton when project_config_resolver is set.
        turn_retries: int | None = 3,
        # Two-file config ruling: (project_name) -> effective
        # SweaveConfig (global + project overlay) or None.
        project_config_resolver: Callable[[str | None], Any | None] | None = None,
        direct_worktree_manager_factory: Callable[[Path, str | None], Any] | None = None,
        # Retention (ruling 2026-09-26): the hard ceiling on one
        # project's snapshot ledger. Over budget, a Direct turn is
        # refused loudly rather than run without an undo point; only GC
        # shrinks the ledger. 0 disables the ceiling.
        snapshot_byte_budget: int = DEFAULT_LEDGER_BYTE_BUDGET,
    ) -> None:
        self.project_manager = project_manager
        self.snapshot_byte_budget = int(snapshot_byte_budget)
        self.runtime = specialist_runtime
        # Spend limits: the server sets this to SpendGate.global_halted so
        # a background title turn never spends while the window is halted.
        self.spend_halted: Any = None
        self.specialist_factory = specialist_factory
        self.project_dir_resolver = project_dir_resolver
        self.delegation_stores = delegation_stores
        self.event_bus = event_bus
        self.turn_timeout = turn_timeout
        # model_resolver(agent, project_name) -> model string (the same
        # chain the /api/v2/tasks endpoint uses, project-aware). For
        # chat we resolve against "orchestrator" in the turn's own
        # project (task scope, not focus scope); an explicit model on
        # the chat delegation would override (none today).
        self.model_resolver = model_resolver
        # project_config_resolver(project_name) -> effective SweaveConfig
        # (global + project overlay) or None. Drives the per-turn
        # routing (timeout bound, retry budget) and the project harness
        # tier. None = global singletons (legacy/tests).
        self.project_config_resolver = project_config_resolver
        self.direct_worktree_manager_factory = direct_worktree_manager_factory
        # M1.7 step 3: synthesis prompt token cap. The synthesis
        # prompt is the per-section budget for the orchestrator's
        # second turn (per-child truncation is oldest-first when
        # the total overflows). Step 4 added per-section budgets;
        # this cap remains the synthesis-specific dial.
        self.synthesis_token_cap = synthesis_token_cap
        # M1.7 step 4 transcript hooks
        self.memory_recall = memory_recall
        # Session handoff: set by the server lifespan once the service
        # exists; reports rendered per running turn, consumed at finalise.
        self.handoff_service: Any = None
        self._turn_handoff_ids: dict[str, list[str]] = {}
        self.memory_bank_id_resolver = memory_bank_id_resolver
        # memory_whats_new_recall(query, bank_id, since_ts, limit) ->
        # list of entries with ts > since_ts. Distinct from
        # memory_recall because "what's new" is a temporal query
        # (filtered by ts), not a relevance query.
        self.memory_whats_new_recall = memory_whats_new_recall
        self.git_snapshotter = git_snapshotter
        # M1.8 streaming knobs
        self.stream_coalesce_ms = stream_coalesce_ms
        self.stream_char_threshold = stream_char_threshold
        # M1.11 blocking questions
        self.escalation_store = escalation_store
        # Stop button (2026-09-14)
        self.job_runner = job_runner
        # Retry budget (turn_retries setting)
        self.turn_retries = turn_retries
        # Two-file config ruling: project overlay resolver (see the
        # model_resolver note above for the contract).
        self.project_config_resolver = project_config_resolver
        # Per-session serial locks. Created on first use; never
        # persisted. The dict is mutated under _locks_meta so
        # concurrent first-callers don't race.
        self._locks: dict[str, asyncio.Lock] = {}
        self._locks_meta: Optional[asyncio.Lock] = None
        # Turn-activity registry (client-refresh recovery contract).
        # ``_active_turns`` maps session_id -> the turn's live state
        # while a turn runs on this process; ``active_turn_snapshot``
        # is what GET /api/sessions/{id}/turn serves. Entries are
        # removed in the turn's finally (never persisted: a turn in
        # an old process has no live counterpart, and boot recovery
        # marks those stale delegation records failed instead).
        self._active_turns: dict[str, _ActiveTurn] = {}
        # Review-backstop targets being spawned right now (see
        # _backstop_review_target): keeps the turn-end and child-settle
        # triggers from spawning two reviewers for one child.
        self._review_backstop_claims: set[str] = set()
        # Synchronously-maintained companion of _active_turns: added
        # BEFORE the turn task is spawned so two simultaneous callers
        # can never both pass the guard (the registry entry itself
        # only appears after the task acquires the lock).
        self._turn_inflight: set[str] = set()
        # Live turn tasks by session (Stop button): registered alongside
        # _turn_inflight BEFORE the task is spawned, discarded in the
        # turn's finally. Lets cancel_turn drive task.cancel() on the
        # actual driver instead of only marking records.
        self._turn_tasks: dict[str, asyncio.Task] = {}
        # Delegation id per live session (pre-registration window: the
        # registry entry only appears after lock acquisition, but the
        # delegation id is minted up front in run_turn/rerun_turn).
        self._turn_delegations: dict[str, str] = {}
        # User-cancel ownership (Stop button): delegation ids whose
        # CancelledError must finalise as a deliberate stop (bubble
        # persisted, binding rotated) rather than a crash. Consumed
        # by the turn task itself; cancel_turn only sets.
        self._cancel_requested: set[str] = set()
        # Cancel-finalised bubbles by delegation id: _cancel_finalise
        # stashes here, cancel_turn pops (bounded: one entry per
        # cancel, popped on read).
        self._cancel_results: dict[str, dict[str, Any]] = {}
        # How often (seconds) the accumulated partial reply is
        # persisted onto the chat delegation record (``output``) so a
        # hard server death leaves the already-streamed text on disk.
        # 0 disables. The final ``_finalise_turn`` write is always
        # authoritative, this is only the crash tail.
        self.stream_persist_interval: float = 2.0

    # ---- turn-activity registry (refresh recovery) ----------------------

    def active_turn_snapshot(self, session_id: str) -> dict[str, Any] | None:
        """The session's active turn snapshot, or None when idle.

        Served by GET /api/sessions/{id}/turn right after a page load /
        WS reconnect so a freshly mounted thread can restore the
        waiting/streaming indicator + the already-streamed bubble.
        """
        entry = self._active_turns.get(session_id)
        if entry is None:
            return None
        snap = entry.snapshot()
        snap["updated_at"] = None
        return snap

    def is_busy(self, session_id: str) -> bool:
        return session_id in self._turn_inflight

    def _resolve_duplicate_operation(
        self, session_id: str, operation: Any
    ) -> dict[str, Any]:
        if operation.status == "completed" and operation.result:
            return operation.result
        if operation.status == "completed" and operation.result_id:
            session = self.project_manager.get_session(session_id)
            if session is not None:
                for message in session.messages:
                    if message.id == operation.result_id:
                        return message.to_dict()
        if operation.status == "failed":
            raise RuntimeError(operation.error or "The operation already failed")
        # "In flight" is only true while something is actually running.
        # The receipt is written BEFORE the work, so a process that died
        # in between leaves a receipt that will never complete and no
        # live turn behind it. Reporting that as a running turn is a
        # fiction the client cannot escape -- every retry of that id
        # would collect the same phantom -- so name the real situation
        # and point at the one thing that can move it forward.
        live = self.active_turn_snapshot(session_id)
        if live is None and session_id not in self._turn_inflight:
            raise StaleOperationError(
                f"Operation '{operation.operation_id}' was accepted but never "
                "completed (the process ended mid-command); retry with a new "
                "operation_id."
            )
        snapshot = live or {
            "session_id": session_id,
            "delegation_id": None,
            "status": "running",
            "phase": "waiting",
            "started_at": None,
            "stream_text": "",
            "thinking_text": "",
            "pending_question": False,
            "tools": [],
        }
        raise TurnActiveError(
            f"Operation '{operation.operation_id}' is already running",
            snapshot=snapshot,
        )

    def _ensure_idle(self, session_id: str) -> None:
        snapshot = self.active_turn_snapshot(session_id)
        if snapshot is None and session_id in self._turn_inflight:
            snapshot = {
                "session_id": session_id,
                "delegation_id": None,
                "status": "running",
                "phase": "waiting",
                "started_at": None,
                "stream_text": "",
                "thinking_text": "",
                "pending_question": False,
                "tools": [],
            }
        if snapshot is not None:
            raise TurnActiveError(
                f"Session '{session_id}' already has an active chat turn",
                snapshot=snapshot,
            )

    @staticmethod
    def _undo_turn_ids(
        session: Any,
        target_index: int,
        target: Any,
    ) -> list[str]:
        turn_ids: list[str] = []
        for message in session.messages[target_index:]:
            if message.role != "user":
                continue
            metadata = message.metadata or {}
            if metadata.get("undo_hidden") or metadata.get("superseded"):
                continue
            mode = metadata.get("mode") or getattr(session, "mode", "orchestrate")
            if mode != "direct":
                raise UndoNotAvailable(
                    "A later Orchestrate turn is in the undo range"
                )
            turn_id = metadata.get("turn_id")
            if not isinstance(turn_id, str) or not turn_id:
                raise UndoNotAvailable("An active turn has no snapshot ledger")
            if turn_id not in turn_ids:
                turn_ids.append(turn_id)
        if not turn_ids or turn_ids[0] != target.metadata.get("turn_id"):
            raise UndoNotAvailable("The undo target has no snapshot ledger")
        return turn_ids

    # ------------------------------------------------------------------
    # The transaction half (intent, cursor, resume) moved to
    # `sweave/workspace/transaction.py`, per the change-log plan's owner
    # table. What follows is delegation only -- `undo_turn`/`redo_turn` below
    # are UNCHANGED, which is what makes this a provable move: the existing
    # 15 tests over the apply cursor pass without a single edit.
    # ------------------------------------------------------------------

    def _authoritative_change_log(self, project_dir: Path | None) -> Any:
        """The project's change log if its phase switch is set, else None.

        The switch lives with the log, so the project is found by its
        directory. A directory that is no project's, or more than one
        project's, has no switch to read and stays on Phase A.
        """
        if project_dir is None:
            return None
        from sweave.workspace.changes import ChangeLog, _path_key

        want = _path_key(project_dir)
        names = [
            project.name
            for project in self.project_manager.list_projects()
            if getattr(project, "path", None) and _path_key(project.path) == want
        ]
        if len(names) != 1:
            return None
        log = ChangeLog(
            names[0],
            project_dir,
            metadata_dir=self.project_manager.change_log_dir(names[0]),
        )
        return log if log.is_authoritative() else None

    def _worktree_backend_for(self, project_dir: Path) -> Any:
        """Which store answers for this project. The ONE reader decision.

        Phase A: the copy-based ledger. Phase B (the log) is selected here and
        nowhere else, by the project's own phase switch
        (``ChangeLog.is_authoritative``). Never both, never merged, and no
        fallback from one to the other -- a merged read is two answers wearing
        one API, and the disagreement is invisible exactly when it matters.

        The switch is read by :meth:`_authoritative_change_log`; the copy
        store's writers consult the same switch, so under Phase B nothing
        writes the store nothing reads.
        """
        from sweave.workspace.changes import ChangeLogBackend

        log = self._authoritative_change_log(project_dir)
        if log is not None:
            return ChangeLogBackend(log)
        return SnapshotStoreBackend.for_project(project_dir)

    def _rollback(self) -> RollbackTransaction:
        """The transaction half, wired to this loop's collaborators."""
        cached = getattr(self, "_rollback_txn", None)
        if cached is None:
            cached = RollbackTransaction(
                project_manager=self.project_manager,
                project_dir_resolver=self.project_dir_resolver,
                backend_for=self._worktree_backend_for,
                lock_for=self._lock_for,
                engine_history_cut=self._engine_history_cut,
                emit=self._emit,
            )
            self._rollback_txn = cached
        return cached

    def _plan_snapshot_rollback(
        self,
        project_dir: Path,
        turn_ids: list[str],
        direct_worktree: Path | None,
    ) -> list[dict[str, Any]]:
        return self._rollback().plan(project_dir, turn_ids, direct_worktree)

    async def _ensure_no_live_children(
        self, project_dir: Path, turn_ids: list[str]
    ) -> None:
        store = await self.delegation_stores.for_project(project_dir)
        turn_set = set(turn_ids)
        live = [
            record
            for record in store.list()
            if record.status in {"queued", "running"}
            # A handoff links to another session; it is not this turn's work.
            and record.kind != HANDOFF_KIND
            and (
                record.delegation_id in turn_set
                or record.parent_task_id in turn_set
                or record.chain_root_id in turn_set
            )
        ]
        if live:
            raise UndoConflict(
                "A delegation in the undo range is still running"
            )

    def _validate_undo_pairs(
        self,
        project_dir: Path,
        pairs: list[dict[str, Any]],
        direction: str,
    ) -> None:
        self._rollback().validate(project_dir, pairs, direction)

    def _undo_cursor(self, state: dict[str, Any]) -> int:
        return RollbackTransaction.cursor(state)

    async def _apply_undo_pairs(
        self,
        session: Any,
        project_dir: Path,
        direction: str,
        *,
        resuming: bool = False,
    ) -> int:
        return await self._rollback().apply(
            session, project_dir, direction, resuming=resuming
        )

    async def _stage_undo_tail(self, session: Any) -> None:
        await self._rollback().stage_tail(session)

    def _clear_undo_tail(self, session: Any) -> None:
        self._rollback().clear_tail(session)

    def _pending_undo_transaction(self, session: Any) -> dict[str, Any] | None:
        return RollbackTransaction.pending(session)

    def _undo_trace_id(self, session_id: str) -> str:
        return RollbackTransaction.trace_id(session_id)

    async def _trace_undo(
        self,
        session_id: str,
        event: str,
        payload: dict[str, Any],
        *,
        publish: bool = False,
    ) -> None:
        await self._rollback().trace(session_id, event, payload, publish=publish)

    async def _resume_session_undo(self, session_id: str) -> dict[str, Any] | None:
        return await self._rollback().resume_session(session_id)

    async def resume_undo_transactions(self) -> dict[str, Any]:
        return await self._rollback().resume_all()



    async def undo_turn(
        self,
        *,
        session_id: str,
        message_id: str,
        operation_id: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_idle(session_id)
        session = self.project_manager.get_session(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found")
        # A rollback this process never finished owns the command: the
        # client that retries it (or a user clicking undo again) gets
        # the finished transaction back, not a second rollback. In
        # process this branch is only reachable after a crash, because a
        # live apply holds the session for its whole duration.
        if self._pending_undo_transaction(session) is not None:
            await self._resume_session_undo(session_id)
            return {
                "session": session.to_dict(),
                "undo_state": session.undo_state,
                "resumed": True,
            }
        target_index, target = next(
            (
                (index, message)
                for index, message in enumerate(session.messages)
                if message.id == message_id
            ),
            (None, None),
        )
        if target is None or target.role != "user":
            raise UndoNotAvailable("Undo target must be an active user message")
        if target.metadata.get("undo_hidden") or target.metadata.get("superseded"):
            raise UndoNotAvailable("Undo target is not active")
        if (target.metadata.get("mode") or session.mode) != "direct":
            raise UndoNotAvailable("In-tree Orchestrate turns are not undoable")
        turn_id = target.metadata.get("turn_id")
        project_dir = self.project_dir_resolver(session.project_name)
        if not turn_id or project_dir is None:
            raise UndoNotAvailable("The turn has no worktree snapshot ledger")
        turn_ids = self._undo_turn_ids(session, target_index, target)
        await self._ensure_no_live_children(project_dir, turn_ids)
        direct_worktree = getattr(session, "direct_worktree_path", None)
        pairs = self._plan_snapshot_rollback(
            project_dir,
            turn_ids,
            Path(direct_worktree) if direct_worktree else None,
        )
        # The redo target is the selected backend's (3b.2): under Phase B it
        # is written to and read from the log, never the copy store.
        backend = self._worktree_backend_for(project_dir)
        for pair in pairs:
            current_id: str | None = None
            worktree_path = Path(pair["worktree_path"])
            if worktree_path.exists():
                current_id = await backend.capture_current(
                    session_id=session_id,
                    turn_id=f"{turn_id}:undo-current",
                    worktree_path=worktree_path,
                    branch=pair.get("branch") or None,
                )
            pair["current"] = current_id
            pair["redo"] = current_id or pair["after"]
            pair["allow_missing"] = not worktree_path.exists()
        operation_id = operation_id or f"undo-op-{uuid.uuid4().hex}"
        operation = self.project_manager.begin_session_operation(
            session_id,
            operation_id,
            expected_revision=expected_revision,
            kind="chat.undo",
        )
        if operation.duplicate:
            return self._resolve_duplicate_operation(session_id, operation)
        # Refuse the whole plan before touching anything, so a rejected
        # undo is not a half-applied one.
        self._validate_undo_pairs(project_dir, pairs, "undo")
        now = datetime.now().isoformat()
        state = {
            # Write-ahead log: the plan and the phase are durable BEFORE
            # the first worktree moves. Everything below is replayable
            # from here; nothing above mutated anything but a snapshot.
            "status": UNDO_APPLYING,
            "direction": "undo",
            "operation_id": operation_id,
            "driving_operation_id": operation_id,
            "target_message_id": target.id,
            "target_index": target_index,
            "prompt": target.content,
            "hidden_message_ids": [],
            "worktrees": pairs,
            "turn_ids": turn_ids,
            "engine_message_id": target.metadata.get("engine_message_id"),
            "cursor": 0,
            "started_at": now,
            "updated_at": now,
        }
        session.undo_state = state
        self.project_manager.save_session(session)
        try:
            await self._apply_undo_pairs(session, project_dir, "undo")
            await self._stage_undo_tail(session)
        except UndoConflict as exc:
            await self._trace_undo(
                session_id,
                "undo_conflict",
                {
                    "operation_id": operation_id,
                    "cursor": self._undo_cursor(state),
                    "worktrees": len(pairs),
                    "error": str(exc),
                },
            )
            self.project_manager.complete_session_operation(
                session_id, operation_id, error=str(exc)
            )
            raise
        except Exception as exc:
            self.project_manager.complete_session_operation(
                session_id, operation_id, error=str(exc)
            )
            raise
        result = {
            "session": session.to_dict(),
            "undo_state": session.undo_state,
        }
        self.project_manager.complete_session_operation(
            session_id,
            operation_id,
            result=result,
        )
        return result

    async def redo_turn(
        self,
        *,
        session_id: str,
        operation_id: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_idle(session_id)
        session = self.project_manager.get_session(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found")
        if self._pending_undo_transaction(session) is not None:
            await self._resume_session_undo(session_id)
            return {
                "session": session.to_dict(),
                "undo_state": session.undo_state,
                "resumed": True,
            }
        state = session.undo_state
        if not isinstance(state, dict) or state.get("status") != UNDO_STAGED:
            raise UndoNotAvailable("There is no staged undo to redo")
        project_dir = self.project_dir_resolver(session.project_name)
        pairs = state.get("worktrees") or []
        if project_dir is None or not isinstance(pairs, list):
            raise UndoNotAvailable("The staged undo has no restorable worktrees")
        operation_id = operation_id or f"redo-op-{uuid.uuid4().hex}"
        operation = self.project_manager.begin_session_operation(
            session_id,
            operation_id,
            expected_revision=expected_revision,
            kind="chat.redo",
        )
        if operation.duplicate:
            return self._resolve_duplicate_operation(session_id, operation)
        self._validate_undo_pairs(project_dir, pairs, "redo")
        # Same write-ahead log as the undo direction, over the same plan:
        # the staged state is re-stamped as in-flight and its cursor
        # restarts at 0, so a crash mid-redo resumes the redo (not the
        # rollback that is being undone).
        state["status"] = UNDO_APPLYING
        state["direction"] = "redo"
        state["driving_operation_id"] = operation_id
        state["cursor"] = 0
        state["updated_at"] = datetime.now().isoformat()
        self.project_manager.save_session(session)
        try:
            await self._apply_undo_pairs(session, project_dir, "redo")
            self._clear_undo_tail(session)
            result = {"session": session.to_dict(), "undo_state": None}
            self.project_manager.complete_session_operation(
                session_id,
                operation_id,
                result=result,
            )
            return result
        except UndoConflict as exc:
            await self._trace_undo(
                session_id,
                "undo_conflict",
                {
                    "operation_id": operation_id,
                    "direction": "redo",
                    "cursor": self._undo_cursor(state),
                    "worktrees": len(pairs),
                    "error": str(exc),
                },
            )
            self.project_manager.complete_session_operation(
                session_id, operation_id, error=str(exc)
            )
            raise
        except Exception as exc:
            self.project_manager.complete_session_operation(
                session_id, operation_id, error=str(exc)
            )
            raise

    async def _engine_history_cut(
        self, session: Any, state: dict[str, Any]
    ) -> None:
        """Cut the engine's view of history at the staged rollback point.

        Idempotent by construction: the sidecar's ``/revert`` only sets a
        pointer, so replaying it after a crash reaches the same history.
        """
        engine_message_id = state.get("engine_message_id")
        rewriter = getattr(self.runtime, "rewrite_history_before", None)
        if session.orchestrator_session_id and callable(rewriter) and not engine_message_id:
            raise UndoConflict("The staged undo has no engine message mapping")
        if engine_message_id and session.orchestrator_session_id:
            if not callable(rewriter):
                raise UndoConflict("The active harness cannot commit staged undo")
            project_dir = self.project_dir_resolver(session.project_name)
            if project_dir is None:
                raise UndoConflict("The project directory is unavailable")
            result = await rewriter(
                specialist_name="orchestrator",
                worktree_path=project_dir,
                session_id=session.orchestrator_session_id,
                before_ids=[str(engine_message_id)],
            )
            if result != "reverted":
                raise UndoConflict(f"Engine history rollback failed: {result}")

    async def _commit_staged_undo(self, session_id: str) -> None:
        """Commit a staged rollback because a new message arrived.

        Crash-safe in the same direction as the apply: a rollback left
        in flight is finished first, the engine cut is bracketed by a
        durable ``committing`` phase, and the staged state is cleared
        only once the cut is known to have landed.
        """
        await self._resume_session_undo(session_id)
        session = self.project_manager.get_session(session_id)
        if session is None or not isinstance(session.undo_state, dict):
            return
        state = session.undo_state
        if state.get("status") != UNDO_STAGED:
            return
        state["status"] = UNDO_COMMITTING
        state["updated_at"] = datetime.now().isoformat()
        self.project_manager.save_session(session)
        try:
            await self._engine_history_cut(session, state)
        except Exception:
            # The cut never landed, so the rollback is still staged and
            # the next message retries it. The engine pointer is a set,
            # not an append, so the retry is the same operation.
            state["status"] = UNDO_STAGED
            state["updated_at"] = datetime.now().isoformat()
            self.project_manager.save_session(session)
            raise
        session.undo_state = None
        self.project_manager.save_session(session)

    def _workspace_for_session(
        self, session: Any, project_dir: Path | None, mode: str | None = None
    ) -> Path:
        selected_mode = mode or getattr(session, "mode", "orchestrate")
        if selected_mode == "direct":
            direct = getattr(session, "direct_worktree_path", None)
            if direct:
                return Path(direct)
        return project_dir or Path.home() / ".sweave"

    async def _ensure_direct_workspace(
        self,
        *,
        session: Any,
        project_dir: Path | None,
        delegation: Delegation,
        store: Any,
        trace: Any,
    ) -> Path:
        existing = getattr(session, "direct_worktree_path", None)
        if existing:
            path = Path(existing)
            if path.is_dir():
                return path
            raise RuntimeError(
                f"direct workspace is missing: {path}"
            )
        if project_dir is None:
            raise RuntimeError("direct mode requires a project directory")
        factory = self.direct_worktree_manager_factory
        if factory is None:
            raise RuntimeError("direct mode has no worktree manager")
        manager = factory(project_dir, session.project_name)
        task_id = direct_worktree_task_id(str(session.id))
        creator = getattr(manager, "async_create_worktree", None)
        if callable(creator):
            info = await creator(task_id, "orchestrator")
        else:
            info = await asyncio.to_thread(
                manager.create_worktree, task_id, "orchestrator"
            )
        path = Path(info.path)
        branch = str(info.branch)
        session.direct_worktree_path = str(path)
        session.direct_branch = branch
        self.project_manager.save_session(session)
        delegation.worktree_path = str(path)
        delegation.branch = branch
        await store.update(
            delegation.delegation_id,
            worktree_path=str(path),
            branch=branch,
            worktree_owned=True,
        )
        try:
            trace.append(
                "direct_workspace_created",
                {"worktree": str(path), "branch": branch},
            )
        except Exception:  # noqa: BLE001
            pass
        return path

    def _remember_engine_message_id(
        self,
        session: Any,
        user_msg: Any,
        delegation_id: str,
    ) -> None:
        try:
            from sweave.runtime.trace_log import read_trace

            events = read_trace(delegation_id)
            for event in reversed(events):
                if event.get("event") != "engine_user_message":
                    continue
                message_id = event.get("id")
                if isinstance(message_id, str) and message_id:
                    user_msg.metadata["engine_message_id"] = message_id
                    self.project_manager.save_messages(session)
                    return
        except Exception:  # noqa: BLE001
            return

    async def _capture_chat_snapshot(
        self,
        *,
        session: Any,
        project_dir: Path | None,
        turn_id: str,
        phase: str,
        trace: Any,
        mode: str,
    ) -> dict[str, Any] | bool:
        """Capture the turn's worktree state. Returns the manifest.

        Truthiness is unchanged for existing callers: the manifest dict
        on capture, ``True`` when there is nothing to capture
        (Orchestrate turn, or Direct without a worktree yet), ``False``
        on a real failure. The manifest is returned so the turn envelope
        can name the base commit this turn started from.
        """
        if mode != "direct":
            return True
        worktree = getattr(session, "direct_worktree_path", None)
        if not project_dir or not worktree:
            return True
        authoritative = self._authoritative_change_log(project_dir)
        if authoritative is not None:
            return await self._capture_authoritative_change(
                authoritative, session=session, turn_id=turn_id, phase=phase,
                worktree=Path(worktree), trace=trace,
            )
        try:
            store = WorktreeSnapshotStore(project_dir)
            # Budget first, and it is a HARD stop: the ledger is only
            # ever shrunk by GC, never by expiring a snapshot a session
            # can still undo (ruling 2026-09-26).
            await asyncio.to_thread(
                store.enforce_budget, byte_budget=self.snapshot_byte_budget
            )
            manifest = await store.acapture(
                session_id=session.id,
                turn_id=turn_id,
                worktree_path=Path(worktree),
                phase=phase,
                branch=getattr(session, "direct_branch", None),
            )
        except SnapshotBudgetExceeded as budget_err:
            # Loud, and BEFORE any provider work: the caller turns this
            # into a refused turn. A Direct turn that runs with no undo
            # point is exactly the silent degradation this plan exists to
            # prevent, so a full ledger stops the turn instead.
            try:
                trace.append(
                    "chat_worktree_snapshot_budget_exceeded",
                    {"phase": phase, "error": str(budget_err)},
                )
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as exc:  # noqa: BLE001
            if not (project_dir / ".git").exists():
                return True
            try:
                trace.append(
                    "chat_worktree_snapshot_failed",
                    {"phase": phase, "error": str(exc)},
                )
            except Exception:  # noqa: BLE001
                pass
            return False
        try:
            trace.append(
                "chat_worktree_snapshot",
                {
                    "phase": phase,
                    "snapshot_id": manifest["snapshot_id"],
                    "worktree": str(worktree),
                },
            )
        except Exception:  # noqa: BLE001
            pass
        return manifest

    async def _capture_authoritative_change(
        self,
        log: Any,
        *,
        session: Any,
        turn_id: str,
        phase: str,
        worktree: Path,
        trace: Any,
    ) -> dict[str, Any] | bool:
        """Phase B: the change log is the guarding capture (3b.4).

        The ``before`` row is what the copy store's capture was -- the undo
        point a Direct turn cannot run without -- so a row that is not
        restorable refuses the turn (``False``), and the manifest-shaped
        return carries the base commit the turn envelope names. The ``after``
        row is written by ``_capture_change_log_after`` in the turn's
        ``finally``, which covers every exit path, so this writes nothing for
        ``after`` (a second row for one boundary would be a duplicate).
        """
        if phase != "before":
            return True
        from sweave.workspace.changes import state_id_for

        change = await asyncio.to_thread(
            log.capture_or_incomplete,
            session_id=session.id,
            turn_id=turn_id,
            worktree_path=worktree,
            phase=phase,
            branch=getattr(session, "direct_branch", None),
        )
        try:
            trace.append(
                "chat_worktree_change" if change.is_restorable
                else "chat_worktree_change_incomplete",
                {
                    "phase": phase,
                    "tree": change.tree_sha or None,
                    "worktree": str(worktree),
                    "authoritative": True,
                    "reason": change.incomplete_reason,
                },
            )
        except Exception:  # noqa: BLE001
            pass
        if not change.is_restorable:
            return False
        return {
            "snapshot_id": state_id_for(change),
            "base_commit": change.base_commit,
            "worktree_path": change.worktree_path,
        }

    def _register_active_turn(
        self, session_id: str, delegation_id: str
    ) -> _ActiveTurn:
        entry = _ActiveTurn(session_id=session_id, delegation_id=delegation_id)
        self._active_turns[session_id] = entry
        return entry

    def _unregister_active_turn(self, session_id: str) -> None:
        self._active_turns.pop(session_id, None)
        self._turn_inflight.discard(session_id)
        self._turn_tasks.pop(session_id, None)
        self._turn_delegations.pop(session_id, None)

    def _set_question_flag(self, session_id: str, pending: bool) -> None:
        entry = self._active_turns.get(session_id)
        if entry is not None:
            entry.pending_question = pending

    async def _lock_for(self, session_id: str) -> asyncio.Lock:
        """Return a per-session asyncio lock, creating on first use."""
        if self._locks_meta is None:
            self._locks_meta = asyncio.Lock()
        async with self._locks_meta:
            existing = self._locks.get(session_id)
            if existing is not None:
                return existing
            lock = asyncio.Lock()
            self._locks[session_id] = lock
            return lock

    async def _compose_prompt(
        self,
        *,
        session: Any,
        user_content: str,
        project_dir: Path | None,
        children: list | None,
    ) -> Any:
        """Build the runtime's composed prompt for one orchestrator turn.

        M1.7 step 4: the composer is the runtime's view. The LLM
        sees what the runtime built -- curated memory, multi-source
        "what's new", synthesis (when children), a one-paragraph
        transcript reference, and the user message. Per-section
        token budgets keep the prompt bounded regardless of
        conversation length.
        """
        from sweave.chat.transcript import compose_turn_prompt

        service = getattr(self, "handoff_service", None)
        handoff_reports = service.unseen_reports(session.id) if service is not None else None
        handoff_owed_to = (
            await service.owed_report_origin(session.id) if service is not None else None
        )
        verdict_store, review_verdicts = await self._unseen_review_verdicts(session)
        bank_id: str | None = None
        if self.memory_bank_id_resolver is not None:
            try:
                bank_id = self.memory_bank_id_resolver(
                    session.project_name or ""
                )
            except Exception:  # noqa: BLE001
                bank_id = None
        composed = await compose_turn_prompt(
            session=session,
            user_message=user_content,
            project_dir=project_dir,
            memory_bank_id=bank_id,
            memory_backend=self.memory_recall,
            git_snapshotter=self.git_snapshotter,
            children=children,
            transcript_messages=list(session.messages),
            synthesis_budget=self.synthesis_token_cap,
            handoff_reports=handoff_reports,
            handoff_owed_to=handoff_owed_to,
            review_verdicts=review_verdicts,
        )
        rendered = self._turn_handoff_ids.setdefault(session.id, [])
        rendered += [i for i in composed.handoff_report_ids if i not in rendered]
        if composed.review_verdict_ids and verdict_store is not None:
            pending = self.__dict__.setdefault("_turn_verdict_ids", {})
            seen = pending.setdefault(session.id, (verdict_store, []))[1]
            seen += [i for i in composed.review_verdict_ids if i not in seen]
        return composed

    async def _unseen_review_verdicts(self, session: Any) -> tuple[Any, list]:
        """``(store, records)``: verdicts filed on this session's work that
        no successful turn has shown yet (slash-commands run 2 finding 1:
        a backstop reviewer files after the turn that started the work has
        ended, so its verdict has no other way back to the orchestrator).

        Belongs to the session = the record's chain root, or its parent, is
        one of the session's chat turns. Shown = ``verdict["seen_at"]``,
        written only by :meth:`_consume_review_verdicts`. Never raises.
        """
        try:
            stores = getattr(self, "delegation_stores", None)
            if stores is None:
                return None, []
            project_dir = (
                self.project_dir_resolver(session.project_name)
                if session.project_name and self.project_dir_resolver is not None
                else None
            )
            store = await stores.for_project(project_dir or Path.home() / ".sweave")
            records = store.list()
            turns = {
                r.delegation_id
                for r in records
                if getattr(r, "kind", "task") == "chat"
                and getattr(r, "parent_session_id", None) == session.id
            }
            unseen = [
                r
                for r in records
                if isinstance(getattr(r, "verdict", None), dict)
                and not r.verdict.get("seen_at")
                and (
                    getattr(r, "chain_root_id", None) in turns
                    or getattr(r, "parent_task_id", None) in turns
                )
            ]
            return store, unseen
        except Exception:  # noqa: BLE001 — a missing section never fails a turn
            logger.exception("ChatLoop: reading review verdicts failed for %s", session.id)
            return None, []

    async def _consume_review_verdicts(self, session_id: str, *, success: bool) -> None:
        """Stamp the verdicts this turn showed as seen — only on success
        (the handoff-report rule: a failed turn shows them again)."""
        pending = self.__dict__.get("_turn_verdict_ids") or {}
        store, ids = pending.pop(session_id, (None, []))
        if not success or not ids or store is None:
            return
        for delegation_id in ids:
            try:
                rec = store.get(delegation_id)
                if rec is None or not isinstance(rec.verdict, dict):
                    continue
                await store.update(
                    delegation_id, verdict={**rec.verdict, "seen_at": stamp()}
                )
            except Exception:  # noqa: BLE001
                logger.exception("ChatLoop: marking verdict %s seen failed", delegation_id)

    async def _consume_handoff_reports(self, session_id: str, *, success: bool) -> None:
        """Mark the handoff reports this turn rendered as seen — only on success.

        Reports that arrived after the turn composed its prompt were never
        rendered, so they stay unseen for the next turn.
        """
        ids = self._turn_handoff_ids.pop(session_id, [])
        service = getattr(self, "handoff_service", None)
        if not success or not ids or service is None:
            return
        try:
            await service.mark_seen(ids)
        except Exception:
            logger.exception("ChatLoop: marking handoff reports seen failed for %s", session_id)

    async def _refresh_handoff_cost(self, session_id: str) -> None:
        """Recount a filed report's cost now this turn's tokens are recorded."""
        service = getattr(self, "handoff_service", None)
        if service is None:
            return
        try:
            await service.refresh_report_cost(session_id)
        except Exception:
            logger.exception("ChatLoop: refreshing handoff cost failed for %s", session_id)

    async def _emit(self, event: str, data: dict[str, Any]) -> None:
        if self.event_bus is not None:
            try:
                await self.event_bus.publish(event, data)
            except Exception as e:  # noqa: BLE001
                logger.warning("ChatLoop: event_bus publish failed for %s: %s", event, e)

    async def _wait_for_children(
        self,
        store: Any,
        parent_delegation_id: str,
        trace: Any = None,
        timeout: float | None = None,
    ) -> list:
        """Wait until every JOIN-SET child (``blocking == True``) with
        parent_task_id == *parent_delegation_id* reaches a join-settled
        state, or the turn timeout elapses.

        M2.1 wait-set: ``blocking=false`` children are fire-and-forget
        into the Children lane — excluded from the gate (still listed
        in Children, still in the trace) and named in a
        ``wait_set_scoped`` trace event so the scoping is auditable.
        An empty join set returns immediately (no deadline burn on
        all-fire-and-forget turns). ``review`` counts as settled
        (promotion is explicit and may lag) — the shared
        ``JOIN_SETTLED_STATUSES`` rule, same as the JobRunner parent
        gate.

        Concurrent tools Step 2: a joined child whose result was
        already delivered to its parent IN-TURN (``joined_in_turn_at``
        set by the ``joined`` endpoint) is excluded from the join set
        — it must not be re-delivered via synthesis. NOTE: the
        JobRunner parent gate (job_runner.py) shares ``in_join_set``
        deliberately (two waits, one rule) and does NOT gain this
        exclusion — delivery here is chat-turn narration only.

        Bounded by the turn timeout (the same cap the runtime
        uses; ``timeout`` overrides the singleton for project-scoped
        turns) so a wedged join-set child can't stall the chat
        forever — except a join child with a PENDING escalation,
        which holds the wait open (deadline slides; ``wait_join_held``
        traced once). Late-arriving children are silently absorbed --
        whatever is terminal when the deadline hits is what we
        synthesise on.

        Returns the list of JOIN-SET child records (in completion
        order) — the synthesis input.
        """
        cap = float(timeout) if timeout else float(self.turn_timeout)
        deadline = asyncio.get_running_loop().time() + cap
        poll_interval = 0.25
        children_found = False
        scoped_logged = False
        held_logged = False

        def _split() -> tuple[list, list]:
            all_children = [
                r for r in store.list()
                if r.parent_task_id == parent_delegation_id
            ]
            join = [
                r for r in all_children
                if in_join_set(r) and not was_delivered_in_turn(r)
            ]
            skipped = [r for r in all_children if r not in join]
            return join, skipped

        while True:
            join, skipped = _split()
            if join:
                children_found = True
            if skipped and trace is not None and not scoped_logged:
                # Audit the scoping once per wait (the skip is always
                # visible; never silently absorbed).
                try:
                    trace.append(
                        "wait_set_scoped",
                        {
                            "parent": parent_delegation_id,
                            "joined": [r.delegation_id for r in join],
                            "skipped": [r.delegation_id for r in skipped],
                        },
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "ChatLoop: wait_set_scoped trace append failed for %s",
                        parent_delegation_id,
                    )
                scoped_logged = True
            if not join and not children_found:
                # No join-set children ever existed (leaf, or all
                # fire-and-forget): no gate needed. When skipped
                # children exist the scoping event above is the
                # audit record.
                return []
            if children_found and all(
                is_join_settled(r.status) for r in join
            ):
                return sorted(
                    join,
                    key=lambda c: c.completed_at or c.updated_at,
                )
            held = await self._join_hold_ids(join)
            if held:
                # A joined child awaits a human answer: hold the
                # synthesis wait open (the deadline slides by the
                # slice just waited). Never abandon a join over an
                # unanswered question (soft-cap ruling 2026-09-16).
                if not held_logged:
                    if trace is not None:
                        try:
                            trace.append(
                                "wait_join_held",
                                {
                                    "parent": parent_delegation_id,
                                    "held": held,
                                },
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "ChatLoop: wait_join_held trace append failed for %s",
                                parent_delegation_id,
                            )
                    held_logged = True
                deadline += poll_interval
            now = asyncio.get_running_loop().time()
            if now >= deadline:
                logger.warning(
                    "ChatLoop: child wait timed out for %s after %.0fs; "
                    "proceeding with %d children (some may not be terminal)",
                    parent_delegation_id,
                    cap,
                    len(join),
                )
                # Hygiene B6: a partial join must be VISIBLE. The
                # synthesis input silently drops to "whatever is
                # terminal" here — trace exactly who was unsettled so
                # the final bubble is auditable as partial coverage,
                # not mistaken for complete.
                if trace is not None:
                    try:
                        trace.append(
                            "child_wait_timeout",
                            {
                                "parent": parent_delegation_id,
                                "cap": cap,
                                "joined": [r.delegation_id for r in join],
                                "settled": [
                                    r.delegation_id
                                    for r in join
                                    if is_join_settled(r.status)
                                ],
                                "pending": [
                                    r.delegation_id
                                    for r in join
                                    if not is_join_settled(r.status)
                                ],
                            },
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "ChatLoop: child_wait_timeout trace append failed for %s",
                            parent_delegation_id,
                        )
                return sorted(
                    join,
                    key=lambda c: c.completed_at or c.updated_at,
                )
            await asyncio.sleep(poll_interval)

    async def _wait_for_escalation(self, delegation_id: str) -> dict | None:
        """Wait until the delegation's escalation resolves, no deadline.

        M1.11 blocking questions (user ruling: no timeout). Returns
        the resolved record (status answered | skipped | timeout) or
        None when no escalation store is wired or no escalation was
        ever created for this delegation. Polls the store directly
        (the WS events drive the UI; the turn drives off the record).

        The LLM streaming turns stay bounded by ``turn_timeout``;
        this wait is separate and unbounded by design — the turn
        holds with no assistant persisted until the human answers
        or explicitly skips (system-confirmed in the UI).
        """
        store = self.escalation_store
        if store is None:
            return None
        # Hygiene B6: bounded retries + distinct logging on store
        # errors (a one-shot miss here used to read a live question
        # as "never asked" and resolve the wait instantly).
        from sweave.runtime.escalation import read_record_resilient

        rec, _err = await read_record_resilient(store, delegation_id)
        if rec is None:
            return None
        if rec.get("status") != "pending":
            return rec
        poll_interval = 0.5
        while True:
            await asyncio.sleep(poll_interval)
            try:
                rec = await store.get(delegation_id=delegation_id)
            except Exception:  # noqa: BLE001
                continue
            if rec is None:
                return None
            if rec.get("status") != "pending":
                return rec

    async def _peek_escalation(self, delegation_id: str) -> dict | None:
        """Non-blocking peek: a PENDING escalation record for this
        delegation, or None. Drives the turn registry's question flag
        (a peek that finds nothing does not touch the flag — the
        ask never happened / already resolved)."""
        store = self.escalation_store
        if store is None:
            return None
        try:
            rec = await store.get(delegation_id=delegation_id)
        except Exception:  # noqa: BLE001
            return None
        if rec is None or rec.get("status") != "pending":
            return None
        return rec

    async def _ceiling_hold(
        self, *, delegation_id: str, trace: Any, error_text: str
    ) -> str:
        """Keep/stop/bypass for an iteration-ceiling trip on a chat turn.

        Soft-cap ruling 2026-09-16 (same rule as the runner's
        ``_ceiling_hold``): the ceiling no longer kills by count —
        the human decides per hit (keep = the turn continues in
        the same session; stop = the error stands as today).
        Health trips keep failing fast.

        Returns "keep" (answered keep), "stop" (answered stop /
        skipped / timeout), or "bypass" (no store, not a ceiling
        error, record gone — caller keeps today's failure path).
        A pending NON-ceiling question is never touched. The wait
        is unbounded (holds are unbounded by ruling); no chat-loop
        timer bounds it (the per-turn LLM timer re-arms under
        pending questions, and this wait runs outside it).
        """
        from sweave.runtime.delegation_store import (
            ceiling_question_text,
            is_ceiling_trip_error,
            read_resume_note,
        )

        if not is_ceiling_trip_error(error_text):
            return "bypass"
        store = self.escalation_store
        if store is None:
            return "bypass"
        try:
            rec = await store.get(delegation_id=delegation_id)
        except Exception:  # noqa: BLE001
            return "bypass"
        if rec is not None and rec.get("status") == "pending":
            if not bool((rec.get("metadata") or {}).get("ceiling")):
                return "bypass"
        else:
            from sweave.runtime.job_runner import SOFT_LIMIT_OPTIONS

            resume_note = read_resume_note(trace)
            try:
                await store.create(
                    delegation_id=delegation_id,
                    question=ceiling_question_text(
                        "orchestrator", resume_note
                    ),
                    options=list(SOFT_LIMIT_OPTIONS),
                    kind="question",
                    audience="human",
                    timeout_seconds=None,
                    metadata={"soft_limit": True, "ceiling": True},
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "ChatLoop: ceiling question create failed for %s",
                    delegation_id,
                )
                return "bypass"
            try:
                trace.append(
                    "turn_ceiling_asked",
                    {
                        "reason": "max_steps",
                        "iterations": resume_note.get("iterations"),
                        "tool_calls": resume_note.get("toolCalls"),
                    },
                )
            except Exception:  # noqa: BLE001
                pass
        resolved = await self._wait_for_escalation(delegation_id)
        if resolved is None:
            return "bypass"
        if resolved.get("status") == "answered" and str(
            resolved.get("response", "") or ""
        ).strip().lower().startswith("keep"):
            return "keep"
        return "stop"

    async def _join_hold_ids(self, join: list) -> list[str]:
        """Join children with a PENDING escalation (best-effort).

        A joined child awaiting a human answer holds the synthesis
        wait open (soft-cap ruling 2026-09-16). No store / store
        error / settled child all read as "no hold".
        """
        store = self.escalation_store
        if store is None:
            return []
        held: list[str] = []
        for child in join or []:
            child_id = getattr(child, "delegation_id", None)
            if not child_id or is_join_settled(
                getattr(child, "status", None)
            ):
                continue
            try:
                rec = await store.get(delegation_id=child_id)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(rec, dict) and rec.get("status") == "pending":
                held.append(child_id)
        return held

    @staticmethod
    def _escalation_note(rec: dict) -> str:
        """One-block synthesis note for a resolved escalation.

        Batch extension (TOOL_CARDS step 3): when the record carries
        a multi-question ``questions[]``, every Q/A pair is quoted
        (``1) Q: ...``) so the synthesis turn sees each answer. A
        1-elem record (legacy or compat) renders BYTE-IDENTICAL to
        the pre-batch note via the same ``question``/``response``
        fields. Skipped batches quote every question (skip = whole
        batch -> best judgment).
        """
        status = str(rec.get("status", ""))
        kind = str(rec.get("kind", "question"))
        qs = rec.get("questions")
        answers = rec.get("answers")
        if (
            isinstance(qs, list)
            and len(qs) > 1
            and all(isinstance(x, dict) for x in qs)
        ):
            ans = answers if isinstance(answers, list) else []
            pairs = "\n".join(
                f"{i + 1}) Q: {str((q or {}).get('question', '')).strip()} "
                f"A: {str(ans[i]).strip() if i < len(ans) else '(no answer)'}"
                for i, q in enumerate(qs)
            )
            if status == "answered":
                return f"Human answers ({kind}):\n{pairs}"
            if status == "skipped":
                return (
                    f"Human skipped the questions ({kind}):\n{pairs}\n"
                    "— proceed with best judgment."
                )
            return f"Human Q&A ({kind}) resolved as {status}:\n{pairs}"
        q = str(rec.get("question", "")).strip()
        resp = str(rec.get("response", "") or "").strip()
        if status == "answered":
            return f"Human answer ({kind}): Q: {q} A: {resp or '(empty)'}"
        if status == "skipped":
            return (
                f"Human skipped the question ({kind}): Q: {q} — "
                "proceed with best judgment."
            )
        return f"Human Q&A ({kind}) resolved as {status}: Q: {q} A: {resp}"

    def _turn_scope_for(self, project_name: str | None) -> dict[str, Any]:
        """Per-turn scope: timeout, retries, project harness tier.

        Two-file config ruling: the turn's own project overlay wins;
        without a resolver (legacy/tests) the singletons apply. Never
        raises — every field falls back independently.
        """
        scope: dict[str, Any] = {
            "timeout": float(self.turn_timeout),
            "retries": self.turn_retries,
            "project_harness": None,
        }
        if self.project_config_resolver is None:
            return scope
        try:
            effective = self.project_config_resolver(project_name)
        except Exception:  # noqa: BLE001
            return scope
        if effective is None:
            return scope
        try:
            timeout = float(effective.routing.turn_timeout_s)
            if timeout > 0:
                scope["timeout"] = timeout
        except Exception:  # noqa: BLE001
            pass
        try:
            retries = effective.routing.turn_retries
            if retries is not None and int(retries) >= 0:
                scope["retries"] = int(retries)
        except Exception:  # noqa: BLE001
            pass
        try:
            harness = (effective.harness.default or "").strip()
            scope["project_harness"] = harness or None
        except Exception:  # noqa: BLE001
            pass
        return scope

    def _permission_roots_for(self, project_name: str | None) -> Any:
        """The project's user-declared permission roots (fail-safe None).

        The same read ``_run_orchestrator_turn`` does inline; split out
        so the compact path (which calls ``runtime.run`` directly) and
        the turn path cannot drift. None = unresolvable (the runtime
        renders no roots), never an error.
        """
        try:
            proj = (
                self.project_manager.get_project(project_name)
                if project_name
                else None
            )
            if proj is not None:
                return list(proj.permission_roots or [])
        except Exception:  # noqa: BLE001
            return None
        return None

    async def _resolve_model(self, project_name: str | None = None) -> str | None:
        """Resolve the orchestrator's model via the precedence chain.

        Uses the same ``model_resolver`` the legacy /api/tasks path
        uses (orchestrator -> backend -> ...), in the turn's own
        project (task scope, not focus scope). Returns None when no
        resolver is wired; the runtime's bare-name fallback then
        applies.
        """
        if self.model_resolver is None:
            return None
        try:
            return self.model_resolver("orchestrator", project_name)
        except Exception:  # noqa: BLE001
            return None

    async def _resolve_orchestrator_specialist(
        self, project_dir: Path | None, project_name: str | None = None
    ) -> Specialist:
        """Resolve the orchestrator specialist via the factory.

        Falls back to a transient Specialist if the factory returns
        None (test fixtures, edge cases). The orchestrator singleton
        is auto-seeded via SpecialistResolver.resolve_orchestrator in
        production; the fallback here matches JobRunner's pattern.
        Resolution is task-scoped: the turn's own project, never the
        UI-focused active project.
        """
        spec = None
        if self.specialist_factory is not None:
            try:
                spec = self.specialist_factory("orchestrator", project_name)
            except Exception:  # noqa: BLE001
                spec = None
        if spec is not None:
            return spec
        return Specialist(
            name="orchestrator",
            scope="project" if project_dir else "global",
            is_orchestrator=True,
            system_prompt="",
            harness="sweave-engine",
            current_model=None,
        )

    # ---- compaction (slash-commands Task 3) -----------------------------
    #
    # One transcript-entry writer + one WS mapper for BOTH triggers: a
    # manual /compact (run_compact) and an automatic compaction inside
    # a normal turn (the on_compaction callback _run_turn_body wires).
    # The engine owns what a compaction covers; this loop owns how it
    # becomes visible (chat.compaction stream + the system entry).

    async def _persist_compaction_entry(
        self,
        *,
        session_id: str,
        comp_id: str,
        trigger: str,
        focus: str | None,
        summary: str | None,
        thinking: str | None,
        covered: int | None,
        files_read: int | None,
        files_changed: int | None,
        fallback: bool | None,
        skipped_reason: str | None,
    ) -> dict[str, Any]:
        """Persist the compaction transcript entry and emit message.added.

        The ONE writer of the entry's metadata shape (both triggers
        call this): role=system, content=the summary (done) or the
        reason text (skipped), metadata={"kind": "compaction",
        "compaction": {...}} with None keys omitted — the UI renders
        the block from this record after a reload. Returns the message
        dict (the same shape every message.added payload carries).
        """
        record: dict[str, Any] = {"id": comp_id, "trigger": trigger}
        if focus is not None:
            record["focus"] = focus
        if summary is not None:
            record["summary"] = summary
        if thinking:
            record["thinking"] = thinking
        if covered is not None:
            record["covered"] = covered
        if files_read is not None:
            record["files_read"] = files_read
        if files_changed is not None:
            record["files_changed"] = files_changed
        if fallback is not None:
            record["fallback"] = fallback
        if skipped_reason is not None:
            record["skipped_reason"] = skipped_reason
        content = summary if summary is not None else (
            f"compaction skipped: {skipped_reason or 'unknown reason'}"
        )
        msg = self.project_manager.append_message(
            session_id,
            role="system",
            content=content,
            metadata={"kind": "compaction", "compaction": record},
        )
        await self._emit(
            "message.added",
            {"session_id": session_id, "message": msg.to_dict()},
        )
        return msg.to_dict()

    async def _compaction_ws_events(
        self,
        *,
        session_id: str,
        trigger_fallback: str | None = None,
        focus_override: str | None = None,
        persist_on_terminal: bool = False,
    ) -> Callable[[dict[str, Any]], Awaitable[None]]:
        """Wire the runtime's on_compaction callback to the WS stream.

        Returns the callback to hand to ``runtime.run``. Per compaction
        id (the engine's ``id``): chat.compaction events with the plan's
        snake_case payload keys, reasoning/text deltas through a
        ChatDeltaCoalescer (the chat.thinking pattern) flushed/closed on
        done|skipped. Also accumulates the joined thinking text per id
        so the terminal persist reads the same stream the UI watched.

        ``persist_on_terminal`` (the automatic path): on done|skipped
        the transcript entry persists IMMEDIATELY from the callback —
        ordering is what makes an auto-compaction's entry land before
        the turn's assistant message (the assistant persists in
        _finalise_turn, after the run settles). The manual path
        persists after the run instead (it needs the settle logic
        around the record).
        """
        coalescers: dict[str, ChatDeltaCoalescer] = {}
        thinking_by_id: dict[str, list[str]] = {}
        # Compaction ids whose terminal event already emitted: the
        # close_and_flush above pops the coalescer, but its background
        # task may still be mid-flush — those deltas must never land
        # after done (the UI folded the block on done).
        closed: set[str] = set()
        # The last terminal phase's record fields (done|skipped),
        # written by _on_event and read by the run's persist site —
        # one mutable dict owned by this closure, never copied (the
        # earlier setup-time copy read empty).
        last: dict[str, Any] = {}

        async def _emit_delta(comp_id: str, text: str) -> None:
            if comp_id in closed:
                return  # the terminal event already folded the block
            await self._emit(
                "chat.compaction",
                {
                    "session_id": session_id,
                    "compaction_id": comp_id,
                    "phase": "text",
                    "text": text,
                },
            )

        async def _on_event(event: dict[str, Any]) -> None:
            comp_id = str(event.get("id") or "")
            phase = str(event.get("phase") or "")
            if phase == "skipped" and not comp_id:
                # The engine's ``skipped`` carries no id (nothing began,
                # so nothing was numbered: loop.js and the plan's
                # Interface agree). The entry still needs one; a skip
                # is terminal by its phase, never by having an id.
                comp_id = f"skip-{uuid.uuid4().hex[:12]}"
            payload: dict[str, Any] = {
                "session_id": session_id,
                "compaction_id": comp_id,
                "phase": phase,
            }
            if phase == "started":
                payload["trigger"] = event.get("trigger")
                if event.get("focus") is not None:
                    payload["focus"] = event.get("focus")
                thinking_by_id.setdefault(comp_id, [])
                # A new compaction invalidates any earlier run's
                # terminal fields (one callback object serves a whole
                # turn; the entry records the LAST terminal phase of
                # THIS compaction, never a previous run's). trigger +
                # focus live ONLY on started — the terminal events
                # carry neither, so they are recorded here once.
                last.clear()
                last["trigger"] = event.get("trigger")
                last["focus"] = event.get("focus")
            elif phase in ("reasoning", "text"):
                text = str(event.get("text") or "")
                if phase == "reasoning":
                    # thinking = the joined reasoning deltas (the text
                    # phase is the summary streaming, never thinking).
                    thinking_by_id.setdefault(comp_id, []).append(text)
                if phase == "text":
                    coalescer = coalescers.get(comp_id)
                    if coalescer is None:
                        coalescer = ChatDeltaCoalescer(
                            emit=lambda t, _cid=comp_id: _emit_delta(_cid, t),
                            flush_interval_ms=self.stream_coalesce_ms,
                            char_threshold=self.stream_char_threshold,
                        )
                        coalescer.start()
                        coalescers[comp_id] = coalescer
                    coalescer.push(text)
                    return  # the coalescer owns the emit
                payload["text"] = text
            elif phase == "done":
                # Flush the buffered text deltas BEFORE the terminal
                # event (the same ordering rule _finish applies to
                # message.added: a trailing delta after done would
                # re-open the block the UI just folded). Popped first,
                # so the close's flush is the LAST thing that can emit
                # text for this id.
                coalescer = coalescers.pop(comp_id, None)
                if coalescer is not None:
                    await coalescer.close_and_flush()
                payload["covered"] = event.get("coveredMessages")
                payload["files_read"] = event.get("filesRead")
                payload["files_changed"] = event.get("filesChanged")
                payload["fallback"] = event.get("fallback")
                payload["summary"] = event.get("summary")
                payload["text"] = event.get("summary")
            elif phase == "skipped":
                coalescer = coalescers.pop(comp_id, None)
                if coalescer is not None:
                    await coalescer.close_and_flush()
                payload["reason"] = event.get("reason")
            await self._emit("chat.compaction", payload)
            if phase in ("done", "skipped"):
                closed.add(comp_id)
                # Terminal phase: record the entry's fields for the
                # run's persist site (last terminal phase wins — see
                # the ``last`` dict note above).
                last.update(
                    {
                        "compaction_id": comp_id,
                        "summary": event.get("summary"),
                        "covered": payload.get("covered"),
                        "files_read": payload.get("files_read"),
                        "files_changed": payload.get("files_changed"),
                        "fallback": payload.get("fallback"),
                        "skipped_reason": (
                            event.get("reason") if phase == "skipped" else None
                        ),
                    }
                )
                if persist_on_terminal:
                    await self._persist_compaction_entry(
                        session_id=session_id,
                        comp_id=comp_id,
                        trigger=last.get("trigger") or trigger_fallback or "auto",
                        focus=last.get("focus") if last.get("focus") is not None else focus_override,
                        summary=last.get("summary"),
                        thinking="".join(thinking_by_id.get(comp_id, [])) or None,
                        covered=last.get("covered"),
                        files_read=last.get("files_read"),
                        files_changed=last.get("files_changed"),
                        fallback=last.get("fallback"),
                        skipped_reason=last.get("skipped_reason"),
                    )

        async def _on_compaction(event: dict[str, Any]) -> None:
            try:
                await _on_event(event)
            except Exception as e:  # noqa: BLE001
                # Visibility never fails the run that produced it.
                logger.warning(
                    "ChatLoop: compaction event dispatch failed: %s", e
                )

        # Carry the thinking accumulator + open coalescers + the last
        # terminal phase's fields back to the caller (the persist site
        # reads them; the finally closes any coalescer a crash left
        # open). One closure-owned dict per run's compaction stream.
        _on_compaction.thinking_by_id = thinking_by_id  # type: ignore[attr-defined]
        _on_compaction.coalescers = coalescers  # type: ignore[attr-defined]
        _on_compaction.last = last  # type: ignore[attr-defined]
        return _on_compaction

    async def _close_compaction_coalescers(self, on_compaction: Any) -> None:
        """Close every coalescer the compaction stream opened (idempotent;
        the finally-path for a run that died mid-compaction)."""
        coalescers = getattr(on_compaction, "coalescers", None)
        if not coalescers:
            return
        for coalescer in list(coalescers.values()):
            try:
                await coalescer.close_and_flush()
            except Exception:  # noqa: BLE001
                pass
        coalescers.clear()

    async def run_compact(
        self,
        *,
        session_id: str,
        focus: str | None = None,
    ) -> dict[str, Any]:
        """Run a manual ``/compact`` on the session's engine binding.

        NOT a turn: no user message is persisted, no prompt is
        composed (the engine run carries ``composed_prompt=""`` plus
        ``compact: {focus}`` — protocol.py makes the prompt optional
        only on a compact run). It still runs under the per-session
        lock (a turn cannot start mid-compaction) and raises
        ``TurnActiveError`` when a turn is active — the same
        double-send guard run_turn applies, answered 409 by the route.

        The run drives the orchestrator specialist through the SAME
        runtime path a turn uses (model + engine session binding the
        session's next turn would use; a fresh session simply spawns a
        new engine session — the engine answers ``skipped`` for nothing
        to cover). The visible artifacts: chat.compaction WS events
        while it runs, then ONE system transcript entry of kind
        ``compaction`` (the shared writer).

        Record shape: a Delegation(kind="chat", task="(compact)",
        status running → done|failed) keyed ``compact-<hex>`` is
        minted per run and persisted to the per-project store — traces
        key off the delegation id (TraceLog.require_safe_identifier)
        and cancel needs an owner; no assistant message is ever
        attached to it. Returns the persisted compaction entry (the
        system message dict; the route answers
        ``{"success": True, "compaction": <entry>}``).
        """
        # Double-send guard, same shape as run_turn: the snapshot /
        # inflight / locked-lock triple (a compaction is not a turn,
        # so it does NOT register in the turn-activity registry).
        self._ensure_idle(session_id)
        session = self.project_manager.get_session(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found")
        project_dir = self.project_dir_resolver(session.project_name)
        workspace_path = self._workspace_for_session(session, project_dir)
        specialist = await self._resolve_orchestrator_specialist(
            project_dir, session.project_name
        )
        model_str = await self._resolve_model(session.project_name)
        turn_scope = self._turn_scope_for(session.project_name)

        delegation_id = f"compact-{uuid.uuid4().hex[:12]}"
        lock = await self._lock_for(session_id)
        if lock.locked():
            # A compaction is not a turn, so _ensure_idle cannot see one
            # already running; without this a second /compact waited on
            # the lock for up to the turn budget (slash-commands run 2).
            raise TurnActiveError(
                f"Session '{session_id}' is already compacting",
                snapshot={
                    "session_id": session_id,
                    "delegation_id": None,
                    "status": "running",
                    "phase": "compacting",
                    "started_at": None,
                    "stream_text": "",
                    "thinking_text": "",
                    "pending_question": False,
                    "tools": [],
                },
            )
        async with lock:
            # Re-check under the lock: a turn may have started between
            # the guard and the acquisition.
            self._ensure_idle(session_id)
            store = await self.delegation_stores.for_project(
                project_dir or Path.home() / ".sweave"
            )
            delegation = Delegation(
                delegation_id=delegation_id,
                task_id=f"compact-{uuid.uuid4().hex[:8]}",
                agent="orchestrator",
                model=model_str or "",
                task="(compact)",
                parent_session_id=session_id,
                project_name=session.project_name,
                parent_task_id=None,  # top-level: the compact run's owner
                depth=0,
                chain_root_id=None,
                coordination_tokens=0,
                kind="chat",
                status="running",
                started_at=datetime.now(),
            )
            await store.add(delegation)
            await self._emit(
                "delegation.status_changed",
                {
                    "delegation_id": delegation.delegation_id,
                    "status": "running",
                    "kind": "chat",
                    "session_id": session_id,
                },
            )

            from sweave.runtime.trace_log import TraceLog

            trace = TraceLog(delegation_id=delegation_id)

            def _get_orch_id() -> str | None:
                return session.orchestrator_session_id

            def _set_orch_id(new_id: str) -> None:
                session.orchestrator_session_id = new_id
                self.project_manager.save_session(session)

            on_compaction = await self._compaction_ws_events(
                session_id=session_id,
                trigger_fallback="manual",
                focus_override=focus,
                persist_on_terminal=False,  # the run persists after settle
            )

            async def _run() -> str:
                return await self.runtime.run(
                    specialist=specialist,
                    delegation=delegation,
                    worktree_path=workspace_path,
                    message="",  # no composed prompt on a compact run
                    trace=trace,
                    model_ref=parse_model_ref(model_str) if model_str else None,
                    session_id_getter=_get_orch_id,
                    session_id_setter=_set_orch_id,
                    on_chunk=None,
                    on_reasoning=None,
                    on_tool=None,
                    on_compaction=on_compaction,
                    compact={"focus": focus} if focus else {},
                    project_dir=project_dir or workspace_path,
                    permission_roots=self._permission_roots_for(
                        session.project_name
                    ),
                    orchestrator_mode="orchestrate",
                    max_retries=turn_scope["retries"],
                    project_harness_default=turn_scope["project_harness"],
                    turn_timeout=turn_scope["timeout"],
                    on_session_bound=None,
                )

            # The same outer-timer shape as _run_orchestrator_turn,
            # simpler: a compaction never asks a human question, so
            # there is no suspension loop — one wait_for with the
            # turn's budget, shielded so a client disconnect cannot
            # kill the run (the entry must land whatever the client
            # does).
            try:
                output = await asyncio.wait_for(
                    asyncio.shield(_run()), timeout=turn_scope["timeout"]
                )
                final_status, error = "done", None
                if isinstance(output, str) and output.strip().startswith("[chat error:"):
                    # The runtime reports an engine failure (a refused
                    # run, a provider error) as a chat-error string, not
                    # an exception: the record must fail, not settle done.
                    final_status, error = "failed", output.strip()
                elif not (getattr(on_compaction, "last", None) or {}).get("compaction_id"):
                    # A finished run that streamed no done/skipped is
                    # not a compaction anyone can see: fail it instead
                    # of answering success with an empty entry.
                    final_status, error = "failed", (
                        "[chat error: compact run ended with no compaction event]"
                    )
            except asyncio.CancelledError:
                await self._close_compaction_coalescers(on_compaction)
                final_status, error = "failed", "cancelled"
                await store.update(
                    delegation_id, status=final_status, error=error,
                    completed_at=datetime.now(),
                )
                await self._emit(
                    "delegation.status_changed",
                    {
                        "delegation_id": delegation_id,
                        "status": final_status,
                        "kind": "chat",
                        "session_id": session_id,
                    },
                )
                raise
            except Exception as e:  # noqa: BLE001
                final_status, error = "failed", (
                    f"[chat error: {type(e).__name__}: {e}]"
                )
            await self._close_compaction_coalescers(on_compaction)

            # Settle the record (mirror _finalise_turn's store.update +
            # status_changed emit — without any assistant message; the
            # transcript entry below is the user-visible artifact).
            await store.update(
                delegation_id,
                status=final_status,
                completed_at=datetime.now(),
                error=error,
            )
            self._release_chat_chain(delegation_id, store)
            await self._emit(
                "delegation.status_changed",
                {
                    "delegation_id": delegation_id,
                    "status": final_status,
                    "kind": "chat",
                    "session_id": session_id,
                },
            )
            if error is not None:
                raise RuntimeError(error)

            # The terminal event (done|skipped) filled ``last`` with the
            # record's fields; the entry persists once, here (the
            # shared writer with the automatic path).
            terminal = getattr(on_compaction, "last", {}) or {}
            comp_id = terminal["compaction_id"]  # checked before the settle
            thinking_by_id = getattr(on_compaction, "thinking_by_id", {})
            return await self._persist_compaction_entry(
                session_id=session_id,
                comp_id=comp_id,
                trigger=terminal.get("trigger") or "manual",
                focus=terminal.get("focus") if focus is None else focus,
                summary=terminal.get("summary"),
                thinking="".join(thinking_by_id.get(comp_id, [])) or None,
                covered=terminal.get("covered"),
                files_read=terminal.get("files_read"),
                files_changed=terminal.get("files_changed"),
                fallback=terminal.get("fallback"),
                skipped_reason=terminal.get("skipped_reason"),
            )

    async def run_turn(
        self,
        *,
        session_id: str,
        user_content: str,
        mode: str | None = None,
        operation_id: str | None = None,
        expected_revision: int | None = None,
        # Slash commands (Task 2): the prompt the model reads INSTEAD
        # of the typed line (the SKILL.md body under ``[skill /name]``).
        # The persisted user message keeps ``user_content`` as typed —
        # the record never stores the expanded body. None = normal turn.
        skill_prompt: str | None = None,
        # Slash-command record (finding 5): {"name", "args"} for a
        # skill-command turn, persisted on the user message's metadata
        # so a rerun (retry or edit-and-resend) can re-expand the same
        # body through the same registry the route used. None = no
        # command (a plain message).
        command: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Run one user turn end-to-end. Returns the assistant message dict.

        The turn body runs inside a DETACHED task held by the loop
        (not the HTTP handler): a client refresh/disconnect cancels
        the request coroutine but NOT the turn -- the assistant reply
        is still persisted + emitted when it finishes, and a refreshed
        client re-subscribes / refetches the turn state. The guard
        raises ``TurnActiveError`` (-> HTTP 409) when a turn is already
        running for the session: the double-send is rejected, never
        silently queued.

        Body steps (in ``_turn_owner_runner``; M1.7 step 2 + step 3):
        1. Acquire the per-session lock (serial queue).
        2. Persist the user message.
        3. Build a chat Delegation (kind=chat, agent=orchestrator,
           depth=0, no worktree) and store it.
        4. Run the orchestrator's first turn. The prompt includes
           the chat delegation's id so the orchestrator can pass it
           to the MCP ``defer`` tool as ``caller_delegation_id``.
        5. Scan for child delegations (``parent_task_id ==
           chat_d.delegation_id``). If none: fast path, the first
           turn's reply is the final answer.
        6. If children exist: wait for them to terminate (bounded by
           turn_timeout), build a server-composed synthesis prompt,
           and run a second orchestrator turn. The second turn's
           reply is the final answer.
        7. Persist assistant messages — one per orchestrator round
            (multi-message turns, 2026-09-11): the first-turn reply
            persists immediately as round 0 (``turn_final: False``)
            before the child wait, so a failed synthesis can never
            erase the turn's narration; the synthesis result persists
            as round 1 (final). Mark the chat delegation as ``done``
            (auto-done; implementation delegations still stop at
            ``review`` per the M1.4+M1.5 ruling). Childless turns keep
            the single-message fast path (round 0, final).
        8. Fire ``message.added`` per persisted message (round 0, then
            the final); the streaming bubbles are round-scoped
            (``chat.delta`` carries ``round``).

        Error handling: if either orchestrator call errors, the
        explicit error string is the assistant message. Children
        failing during the wait are included in the synthesis prompt
        with their status=``failed`` and error text -- the
        orchestrator's synthesis acknowledges them. The chat is
        never hung waiting forever; the child wait is bounded.
        """
        fallback = {
            "session_id": session_id,
            "delegation_id": None,
            "status": "running",
            "phase": "waiting",
            "started_at": None,
            "stream_text": "",
            "thinking_text": "",
            "pending_question": False,
            "tools": [],
        }
        snapshot = self.active_turn_snapshot(session_id)
        if snapshot is None and session_id in self._turn_inflight:
            snapshot = fallback
        if snapshot is None:
            lock = await self._lock_for(session_id)
            if lock.locked():
                snapshot = fallback
        if snapshot is not None:
            raise TurnActiveError(
                f"Session '{session_id}' already has an active chat turn; "
                "reconnect via GET /api/sessions/{id}/turn.",
                snapshot=snapshot,
            )

        operation_id = operation_id or f"chat-op-{uuid.uuid4().hex}"
        operation = self.project_manager.begin_session_operation(
            session_id,
            operation_id,
            expected_revision=expected_revision,
            kind="chat.send",
        )
        if operation.duplicate:
            return self._resolve_duplicate_operation(session_id, operation)
        self._turn_inflight.add(session_id)
        try:
            await self._commit_staged_undo(session_id)
        except Exception as exc:
            self._turn_inflight.discard(session_id)
            self.project_manager.complete_session_operation(
                session_id, operation_id, error=str(exc)
            )
            raise

        delegation_id = f"chat-{uuid.uuid4().hex[:12]}"
        try:
            task = asyncio.create_task(
                self._turn_owner_runner(
                    session_id=session_id,
                    user_content=user_content,
                    delegation_id=delegation_id,
                    requested_mode=mode,
                    operation_id=operation_id,
                    skill_prompt=skill_prompt,
                    command=command,
                )
            )
            self._turn_tasks[session_id] = task
            self._turn_delegations[session_id] = delegation_id
            result = await asyncio.shield(task)
            self._maybe_request_title(session_id, user_content, result)
            return result
        except asyncio.CancelledError:
            # The HTTP handler is being cancelled (client refresh /
            # disconnect). The turn task keeps running detached and
            # still persists + emits its reply on completion.
            logger.info(
                "ChatLoop: client abandoned the POST; turn %s for session "
                "%s continues detached",
                delegation_id,
                session_id,
            )
            raise

    def _maybe_request_title(
        self,
        session_id: str,
        user_content: str,
        result: Any,
    ) -> None:
        """Fire-and-forget session auto-title after a successful turn.

        Fires once ever per session: only when the turn persisted a
        final real reply, the name is still the timestamp default, and
        no attempt was recorded. Marks the attempt BEFORE firing (the
        driver re-verifies the name post-turn, so a user rename
        mid-flight always wins). Never raises — titling must not
        break the turn it follows.
        """
        try:
            if not isinstance(result, dict):
                return
            metadata = result.get("metadata") or {}
            if not metadata.get("turn_final"):
                return
            content = result.get("content") or ""
            if not isinstance(content, str) or not content.strip():
                return
            if content.strip().startswith("[chat error:"):
                return
            session = self.project_manager.get_session(session_id)
            if session is None:
                return
            if not titling_mod.is_placeholder_name(session.name):
                return
            context = session.context
            if not isinstance(context, dict):
                context = {}
                session.context = context
            if context.get(titling_mod.TITLE_ATTEMPTED_KEY):
                return
            context[titling_mod.TITLE_ATTEMPTED_KEY] = True
            try:
                self.project_manager.save_session(session)
            except Exception:  # noqa: BLE001 — flag best-effort
                pass
            explicit: str | None = None
            try:
                resolver = self.project_config_resolver
                cfg = resolver(session.project_name) if resolver else None
                titling_cfg = getattr(cfg, "titling", None) if cfg else None
                explicit = getattr(titling_cfg, "model", None) or None
            except Exception:  # noqa: BLE001 — auto resolution covers
                explicit = None
            worktree: Any = None
            try:
                if self.project_dir_resolver is not None:
                    worktree = self.project_dir_resolver(session.project_name)
            except Exception:  # noqa: BLE001
                worktree = None
            task = asyncio.ensure_future(
                titling_mod.request_title(
                    project_manager=self.project_manager,
                    publish=self._emit,
                    session_id=session_id,
                    user_text=user_content,
                    reply_text=content,
                    models=titling_mod.resolve_title_models(explicit=explicit),
                    worktree_path=worktree,
                    spend_halted=self.spend_halted,
                )
            )

            def _log_task_failure(done_task: Any) -> None:
                try:
                    exc = done_task.exception()
                except Exception:  # noqa: BLE001 — cancelled etc.
                    return
                if exc is not None:
                    logger.warning("ChatLoop: title task failed: %s", exc)

            try:
                task.add_done_callback(_log_task_failure)
            except Exception:  # noqa: BLE001
                pass
        except Exception as title_err:  # noqa: BLE001 — never break turns
            logger.warning("ChatLoop: title scheduling failed: %s", title_err)

    def _reexpand_skill_command(
        self, command: Any, project_dir: Path | None
    ) -> str | None:
        """Re-expand a persisted command record into the model's prompt.

        Finding 5: a rerun of a turn started as a skill command must
        carry the SKILL.md body again (the persisted user message is
        the typed ``/name args``, which alone would lose it). Resolved
        through the SAME registry the send route used
        (``list_commands`` + ``read_skill_body`` — discover_skills
        roots, never a request path). Only SKILL commands re-expand
        (the built-in compact is not a turn). None = no record, the
        command no longer resolves, or the skill vanished — the rerun
        degrades to the typed text, never fails.
        """
        if not isinstance(command, dict):
            return None
        name = str(command.get("name") or "").strip()
        if not name:
            return None
        args = command.get("args")
        args = args if isinstance(args, str) else ""
        try:
            from sweave.chat.commands import compose_skill_prompt, list_commands
            from sweave.chat.context import read_skill_body

            commands = list_commands(
                project_dir=project_dir, harness=None, turn_active=False
            )
            rows = [c for c in commands if c.name == name and c.kind == "skill"]
            if not rows:
                return None
            body = read_skill_body(name, project_dir)
            if body is None:
                return None
            return compose_skill_prompt(name, body, args)
        except Exception as e:  # noqa: BLE001 — degrade, never fail the rerun
            logger.warning(
                "ChatLoop: skill re-expansion failed for /%s (%s); "
                "rerun sends the typed text",
                name, e,
            )
            return None

    async def rerun_turn(
        self,
        *,
        session_id: str,
        from_message_id: str,
        content: str | None = None,
        mode: str | None = None,
        operation_id: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Re-run the turn starting at a past user message.

        The target message must be role=user (``TypeError`` otherwise;
        unknown session/message is ``ValueError``). Supersede is record,
        not deletion: child delegations of superseded turns stay exactly
        as they were. A retry (no *content*, or identical text) keeps
        the target live, flags every message after it
        ``metadata["superseded"] = True``, and reuses the existing user
        message (no duplicate persist). An edit (*content* differs)
        APPENDS a new user message (``metadata.fork_from`` links the
        target, ``metadata.revision`` marks the revision) and flags the
        target plus its tail superseded - the original prompt text
        survives on record so the pager has something to flip between
        (revision-preserving rerun, 2026-09-14).

        A rerun is a REDO in the engine's history either way: the
        provider view is cut at the target's own prompt and everything
        after it, then the (possibly edited) text is sent. The two
        concerns are separate and used to be conflated — the record
        keeps every superseded row, but only the engine cut changes what
        the model reads. Before 2026-09-27 the cut was gated on
        ``edited`` and anchored on the superseded tail, so a retry
        inherited the answer it was replacing, and an edit landed its
        prompt directly after the superseded ask.

        An edit rewrites history in place (engine ``/revert``, opencode
        native revert) while the session binding is always kept. The
        turn then runs through the same body as a fresh turn. The
        double-send guard applies here too: a rerun while a turn is
        already running for the session raises ``TurnActiveError``.

        Returns the new assistant message dict.
        """
        snapshot = self.active_turn_snapshot(session_id)
        if snapshot is None and session_id in self._turn_inflight:
            snapshot = {
                "session_id": session_id,
                "delegation_id": None,
                "status": "running",
                "phase": "waiting",
                "started_at": None,
                "stream_text": "",
                "thinking_text": "",
                "pending_question": False,
                "tools": [],
            }
        if snapshot is None:
            lock = await self._lock_for(session_id)
            if lock.locked():
                snapshot = {
                    "session_id": session_id,
                    "delegation_id": None,
                    "status": "running",
                    "phase": "waiting",
                    "started_at": None,
                    "stream_text": "",
                    "thinking_text": "",
                    "pending_question": False,
                    "tools": [],
                }
        if snapshot is not None:
            raise TurnActiveError(
                f"Session '{session_id}' already has an active chat turn; "
                "reconnect via GET /api/sessions/{id}/turn.",
                snapshot=snapshot,
            )

        # The edit + supersede bookkeeping must complete synchronously
        # (before the detached turn starts): the caller's POST response
        # only covers this part -- the turn itself streams via WS.
        session = self.project_manager.get_session(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found")
        idx = next(
            (i for i, m in enumerate(session.messages) if m.id == from_message_id),
            None,
        )
        if idx is None:
            raise ValueError(
                f"Message '{from_message_id}' not found in session '{session_id}'"
            )
        target = session.messages[idx]
        if target.role != "user":
            raise TypeError(
                f"Can only rerun from a user message (got role '{target.role}')"
            )
        target_mode = (target.metadata or {}).get("mode")
        rerun_mode = _normalise_turn_mode(
            mode, target_mode or getattr(session, "mode", "orchestrate")
        )
        operation_id = operation_id or f"chat-op-{uuid.uuid4().hex}"
        operation = self.project_manager.begin_session_operation(
            session_id,
            operation_id,
            expected_revision=expected_revision,
            kind="chat.rerun",
        )
        if operation.duplicate:
            return self._resolve_duplicate_operation(session_id, operation)
        self._turn_inflight.add(session_id)
        try:
            await self._commit_staged_undo(session_id)
        except Exception as exc:
            self._turn_inflight.discard(session_id)
            self.project_manager.complete_session_operation(
                session_id, operation_id, error=str(exc)
            )
            raise
        edited = content is not None and content != target.content
        # Revision-preserving rerun (2026-09-14): a retry reuses the
        # live target row; an edit APPENDS a new user message with
        # fork linkage and supersedes the target plus its tail, so
        # the original prompt text survives for the pager. That is a
        # RECORD decision; the engine-side cut is below and is the same
        # for both flavours.
        rerun_user_msg = target
        new_message_id: str | None = None
        if edited:
            assert content is not None
            target.metadata["superseded"] = True
            superseded = 1
            for later in session.messages[idx + 1:]:
                later.metadata["superseded"] = True
                superseded += 1
            rerun_user_msg = session.add_message(
                role="user",
                content=content,
                metadata={
                    "fork_from": from_message_id,
                    "revision": True,
                    "mode": rerun_mode,
                },
            )
            new_message_id = rerun_user_msg.id
            # No save here: the single save_messages below covers the
            # flags + the new row in one rewrite (one O(n), not two).
            await self._emit(
                "message.added",
                {
                    "session_id": session_id,
                    "message": rerun_user_msg.to_dict(),
                },
            )
        else:
            target.metadata["mode"] = rerun_mode
            superseded = 0
            for later in session.messages[idx + 1:]:
                later.metadata["superseded"] = True
                superseded += 1
        # No-rotation invariant: a rerun rewrites history in place
        # (drops the redone prompt and its tail from the provider
        # session), never discards the session. EVERY rerun cuts — a
        # retry is a redo too, and leaving the superseded answer in the
        # engine's history is the 2026-09-27 incident. The rewrite runs
        # synchronously here — the session is idle (the guard above
        # rejected an active turn), so the revert busy-guard cannot trip.
        history_rewrite = await self._rewrite_superseded_history(
            session=session, from_index=idx
        )
        # Finding 5: a skill command's record lives on the message that
        # started the turn. A retry reads it off the target; an edit
        # CARRIES it onto the new revision row (so a later rerun of the
        # revision still re-expands) and re-expands from the SAME
        # record — the args come from the metadata, never re-parsed
        # from the edited text. A missing/unresolvable record degrades
        # to today's behavior (the typed text alone). Carried BEFORE
        # the save below, so the row on disk has it from the start.
        rerun_command = (target.metadata or {}).get("command")
        if edited and rerun_command is not None:
            rerun_user_msg.metadata["command"] = rerun_command
        # History rewrite path: the supersede flags mutated already-
        # persisted rows, so the log needs a full rewrite (rare) plus
        # the meta bump save_messages carries.
        self.project_manager.save_messages(session)

        delegation_id = f"chat-{uuid.uuid4().hex[:12]}"
        rerun_skill_prompt = self._reexpand_skill_command(
            rerun_command,
            self.project_dir_resolver(session.project_name),
        )
        try:
            task = asyncio.create_task(
                self._turn_owner_runner(
                    session_id=session_id,
                    user_content=rerun_user_msg.content,
                    delegation_id=delegation_id,
                    existing_user_msg=rerun_user_msg,
                    rerun_info={
                        "from_message_id": from_message_id,
                        "edited": edited,
                        "revision": edited,
                        "fork_from": from_message_id if edited else None,
                        "new_message_id": new_message_id,
                        "history_rewrite": history_rewrite,
                        "superseded_count": superseded,
                    },
                    requested_mode=rerun_mode,
                    operation_id=operation_id,
                    skill_prompt=rerun_skill_prompt,
                )
            )
            self._turn_tasks[session_id] = task
            self._turn_delegations[session_id] = delegation_id
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            logger.info(
                "ChatLoop: client abandoned the rerun POST; turn %s for "
                "session %s continues detached",
                delegation_id,
                session_id,
            )
            raise

    async def _turn_owner_runner(
        self,
        *,
        session_id: str,
        user_content: str,
        delegation_id: str,
        existing_user_msg: Any | None = None,
        rerun_info: dict[str, Any] | None = None,
        requested_mode: str | None = None,
        operation_id: str | None = None,
        skill_prompt: str | None = None,
        command: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """The turn task: lock + register + body + crash cleanup.

        Registered in the loop's turn-activity registry (the
        refresh-recovery surface) and unregistered in the finally on
        every exit path. A mid-body crash -- before ``_finalise_turn``
        could ever mark the delegation -- is caught here and the chat
        delegation is marked ``failed`` explicitly (no phantom
        ``running`` record).
        """
        lock = await self._lock_for(session_id)
        async with lock:
            self._register_active_turn(session_id, delegation_id)
            entry = self._active_turns.get(session_id)
            if entry is not None:
                entry.task = asyncio.current_task()

            async def _capture_after() -> None:
                try:
                    session = self.project_manager.get_session(session_id)
                    effective_mode = requested_mode or getattr(
                        session, "mode", "orchestrate"
                    ) if session is not None else "orchestrate"
                    if session is None or effective_mode != "direct":
                        return
                    from sweave.runtime.trace_log import TraceLog

                    with TraceLog(delegation_id) as snapshot_trace:
                        await self._capture_chat_snapshot(
                            session=session,
                            project_dir=self.project_dir_resolver(
                                session.project_name
                            ),
                            turn_id=delegation_id,
                            phase="after",
                            trace=snapshot_trace,
                            mode=effective_mode,
                        )
                except Exception:  # noqa: BLE001
                    pass

            # M1.8: streaming coalescers are created once per turn
            # and closed on every exit path via try/finally. The
            # coalescers' close_and_flush is idempotent.
            coalescer_box: list = [None]
            thinking_box: list = [None]
            try:
                result = await self._run_turn_body(
                    session_id=session_id,
                    user_content=user_content,
                    delegation_id=delegation_id,
                    coalescer_box=coalescer_box,
                    thinking_box=thinking_box,
                    existing_user_msg=existing_user_msg,
                    rerun_info=rerun_info,
                    requested_mode=requested_mode,
                    skill_prompt=skill_prompt,
                    command=command,
                )
                await _capture_after()
                if operation_id is not None:
                    self.project_manager.complete_session_operation(
                        session_id,
                        operation_id,
                        result_id=result.get("id") if isinstance(result, dict) else None,
                    )
            except asyncio.CancelledError:
                if delegation_id in self._cancel_requested:
                    # User Stop (single writer: cancel_turn owns the
                    # subtree + engine abort; this branch only
                    # persists the stopped bubble).
                    self._cancel_requested.discard(delegation_id)
                    await _capture_after()
                    try:
                        result = await self._cancel_finalise(
                            session_id=session_id,
                            delegation_id=delegation_id,
                        )
                    except Exception as finalise_err:  # noqa: BLE001
                        logger.warning(
                            "ChatLoop: cancel finalise failed for %s: %s",
                            delegation_id, finalise_err,
                        )
                        raise
                    self._cancel_results[delegation_id] = result
                    if operation_id is not None:
                        self.project_manager.complete_session_operation(
                            session_id,
                            operation_id,
                            result_id=result.get("id") if isinstance(result, dict) else None,
                        )
                    raise
                # Server shutdown / task cancel: mark the delegation
                # cleanly failed (no phantom running record), then
                # propagate.
                await self._crash_finalise(
                    session_id, delegation_id, "cancelled"
                )
                if operation_id is not None:
                    self.project_manager.complete_session_operation(
                        session_id, operation_id, error="turn cancelled"
                    )
                raise
            except Exception as e:  # noqa: BLE001
                await _capture_after()
                await self._crash_finalise(session_id, delegation_id, e)
                if operation_id is not None:
                    self.project_manager.complete_session_operation(
                        session_id, operation_id, error=str(e)
                    )
                raise
            finally:
                # The change log records its boundary HERE, in the finally,
                # rather than at a fourth call site beside the existing three.
                # The copy store's after-capture is reached from success, a
                # user Stop, and a crash -- and NOT from a cancel the user did
                # not initiate (server shutdown, an external task.cancel()),
                # which is the one interruption with no boundary. A finally
                # covers every exit path by construction, so the gap cannot
                # reopen when someone adds a fifth. Ordering: before
                # _unregister_active_turn, so the session is still ours.
                #
                # Guarded because a raise in a finally REPLACES whatever was
                # propagating -- a log hiccup must not be able to convert a
                # provider error into an unrelated one.
                try:
                    await self._capture_change_log_after(
                        session_id=session_id,
                        turn_id=delegation_id,
                        requested_mode=requested_mode,
                    )
                except Exception:  # noqa: BLE001
                    pass
                if coalescer_box[0] is not None:
                    await coalescer_box[0].close_and_flush()
                if thinking_box[0] is not None:
                    await thinking_box[0].close_and_flush()
                self._unregister_active_turn(session_id)
            # Reached on normal completion AND on a Stop-race return
            # (the body's gates return the stopped bubble); the
            # backstop itself skips a stopped turn. Best-effort — the
            # turn already finalized, so this never fails it.
            await self._backstop_uncovered_reviews(session_id, delegation_id)
            return result

    async def _capture_change_log_after(
        self,
        *,
        session_id: str,
        turn_id: str,
        requested_mode: str | None,
    ) -> None:
        """Record the turn's ``after`` boundary in the change log.

        A sibling of the ``_capture_after`` closure, resolving the session the
        same way. Split out as a method because the ``finally`` block needs it
        and a closure defined inside the try body is not in scope there in a
        way worth reading. Never raises.

        Picks up the turn's attributor off the active-turn entry (published by
        ``_run_turn_body``) and rides it on the ``after`` record, which is the
        turn's outcome. The reconciler is NOT run here: the ``after`` tree
        does not exist until this capture has written it, and reconciliation
        is a query over two recorded rows rather than something to do at write
        time -- which is also why the diff is not stored on the record. Both
        tree shas are, and the diff is derivable from them, so persisting it
        would be a second copy of something the log can already answer.
        """
        try:
            session = self.project_manager.get_session(session_id)
            if session is None:
                return
            effective_mode = requested_mode or getattr(
                session, "mode", "orchestrate"
            )
            attribution = None
            entry = self._active_turns.get(session_id)
            if entry is not None and entry.attributor is not None:
                try:
                    attribution = entry.attributor.result()
                except Exception:  # noqa: BLE001
                    attribution = None
            await self._capture_change_log(
                session=session,
                project_dir=self.project_dir_resolver(session.project_name),
                turn_id=turn_id,
                phase="after",
                mode=effective_mode,
                attribution=attribution,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _capture_change_log(
        self,
        *,
        session: Any,
        project_dir: Path | None,
        turn_id: str,
        phase: str,
        mode: str,
        attribution: Any = None,
    ) -> bool:
        """Record this turn boundary in the per-session change log.

        Sits BESIDE ``_capture_chat_snapshot``, not instead of it: this is
        Phase A of ``docs/SESSION_CHANGE_LOG_PLAN.md``, where the copy store
        still answers every undo and the log only records. A record nothing
        writes is not a record, so the call sites are wired now; nothing
        reads from this log until a project flips its phase switch.

        Never raises and never returns a manifest. The log costs ~3% of what
        the copy store costs for the same boundary (203 ms vs 5,871 ms at 548
        files, measured), which is what makes running both during the overlap
        affordable.

        A failure is recorded as an EXPLICITLY INCOMPLETE boundary rather than
        swallowed: the plan's requirement is that "we failed to record this"
        is a state the system can state, instead of a hole that surfaces later
        as a confusing conflict when the user tries to undo.
        """
        if mode != "direct":
            return False
        worktree = getattr(session, "direct_worktree_path", None)
        if not project_dir or not worktree:
            return False
        if phase == "before" and self._authoritative_change_log(project_dir):
            # Phase B: the guarding capture already wrote this boundary
            # (_capture_authoritative_change). The after row stays here, in
            # the finally, which is the one place every exit path reaches.
            return True
        try:
            from sweave.runtime.trace_log import TraceLog
            from sweave.workspace.changes import ChangeLog

            log = ChangeLog(
                session.project_name,
                project_dir,
                metadata_dir=self.project_manager.change_log_dir(
                    session.project_name
                ),
            )
            with TraceLog(turn_id) as change_trace:
                change = await asyncio.to_thread(
                    log.capture_or_incomplete,
                    session_id=session.id,
                    turn_id=turn_id,
                    worktree_path=Path(worktree),
                    phase=phase,
                    branch=getattr(session, "direct_branch", None),
                    attribution=attribution,
                )
                try:
                    change_trace.append(
                        "chat_worktree_change"
                        if change.complete
                        else "chat_worktree_change_incomplete",
                        {
                            "phase": phase,
                            "tree": change.tree_sha or None,
                            "worktree": str(worktree),
                            "attributed": len(change.attributed_paths),
                            "attributed_unresolved": change.attributed_unresolved,
                            "reason": change.incomplete_reason,
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass
            return bool(change.complete)
        except Exception:  # noqa: BLE001
            # Phase A reads nothing from the log, so this must not be able to
            # fail a turn. And a log that could not even be opened has nothing
            # to record the gap in -- so say so once, in the turn's own trace.
            try:
                from sweave.runtime.trace_log import TraceLog

                with TraceLog(turn_id) as change_trace:
                    change_trace.append(
                        "chat_worktree_change_failed",
                        {"phase": phase, "worktree": str(worktree)},
                    )
            except Exception:  # noqa: BLE001
                pass
            return False

    def _release_chat_chain(self, delegation_id: str, store: Any) -> None:
        """Tell the DelegationManager that the chat turn *delegation_id*
        settled, so its chain's reservations are freed.

        A chat turn carries ``chain_root_id=None`` and is its own chain
        root — the children's ``chain_root_id`` is the turn's delegation
        id — so this one call releases the whole chain. Three ChatLoop
        settle paths write the record directly instead of going through
        ``JobRunner._transition`` (the crash cleanup, the Stop
        backstop, and ``_finalise_turn`` — the normal path), and
        without this they left the chain resident for the life of the
        process.

        Callers must have persisted the settled status first: this
        reads the record back and ``record_settled`` no-ops unless the
        status is join-settled. Best-effort and never raises: a missing
        manager (no JobRunner wired, as in most tests) or an unreadable
        record just means there is nothing to release.
        """
        manager = getattr(self.job_runner, "delegation_manager", None)
        if manager is None:
            return
        try:
            record = store.get(delegation_id)
        except Exception:  # noqa: BLE001
            return
        if record is None:
            return
        try:
            manager.record_settled(record)
        except Exception:  # noqa: BLE001
            logger.warning(
                "ChatLoop: chain release failed for %s", delegation_id, exc_info=True
            )

    async def _crash_finalise(
        self,
        session_id: str,
        delegation_id: str,
        exc: Any,
    ) -> None:
        """Best-effort: mark the chat delegation ``failed`` when the
        turn body died before ``_finalise_turn`` ran (crash, cancel,
        compose error). Any storage failure is swallowed (this is the
        cleanup path; the trace log + delegation record stay as-is).
        """
        entry = self._active_turns.get(session_id)
        text = (
            f"[chat error: {exc}]" if isinstance(exc, str)
            else f"[chat error: {type(exc).__name__}: {exc}]"
        )
        partial = entry.stream_text if entry is not None else ""
        try:
            session = self.project_manager.get_session(session_id)
            project_dir = (
                self.project_dir_resolver(session.project_name)
                if session is not None
                else None
            )
            store = await self.delegation_stores.for_project(
                project_dir or Path.home() / ".sweave"
            )
            await store.update(
                delegation_id,
                status="failed",
                completed_at=datetime.now(),
                output=partial,
                error=text,
            )
            # A chat turn is its own chain root, so its settle is what
            # frees the chain's reservations. This path writes the store
            # directly (it runs after the turn body died, so
            # JobRunner._transition is not reachable) — without the
            # release every crashed turn left its chain resident for the
            # life of the process.
            self._release_chat_chain(delegation_id, store)
        except Exception as cleanup_err:  # noqa: BLE001
            logger.warning(
                "ChatLoop: crash cleanup for %s failed: %s",
                delegation_id, cleanup_err,
            )
        await self._emit(
            "delegation.status_changed",
            {
                "delegation_id": delegation_id,
                "status": "failed",
                "kind": "chat",
                "session_id": session_id,
                "error": text,
            },
        )

    async def _kill_parent_turn(
        self, session_id: str, delegation_id: str
    ) -> str:
        """Kill one turn's work, keep its session (never rotate).

        Resolves the turn's engine session id from its delegation
        record and kills via the runtime (sidecar abort, or serve
        abort with a serve-restart fallback on the opencode path).
        The outcome is traced as ``turn_killed``. Never raises.
        """
        from sweave.runtime.trace_log import TraceLog

        try:
            session = self.project_manager.get_session(session_id)
            if session is None:
                return "no_session"
            project_dir = (
                self.project_dir_resolver(session.project_name)
                if session.project_name
                else None
            )
            store_dir = project_dir or Path.home() / ".sweave"
            worktree = self._workspace_for_session(session, project_dir)
            store = await self.delegation_stores.for_project(store_dir)
            rec = store.get(delegation_id)
            engine_sid = (
                getattr(rec, "engine_session_id", None)
                if rec is not None
                else None
            )
            agent = (
                getattr(rec, "agent", None) or "orchestrator"
                if rec is not None
                else "orchestrator"
            )
            helper = getattr(self.runtime, "abort_live_turn", None)
            if helper is not None:
                outcome = await helper(
                    specialist_name=agent,
                    worktree_path=worktree,
                    engine_session_id=engine_sid,
                )
            else:
                # Legacy doubles (tests): engine-only abort, never spawn.
                try:
                    from sweave.harness.engine import abort_engine_session

                    ok = await abort_engine_session(engine_sid)
                    outcome = "acknowledged" if ok else "no_live_turn"
                except Exception as exc:  # noqa: BLE001
                    outcome = f"abort_failed:{type(exc).__name__}"
            try:
                TraceLog(delegation_id).append(
                    "turn_killed", {"outcome": outcome}
                )
            except Exception:  # noqa: BLE001
                pass
            return outcome
        except Exception as exc:  # noqa: BLE001
            return f"abort_failed:{type(exc).__name__}"

    async def _rewrite_superseded_history(
        self, *, session: Any, from_index: int
    ) -> str:
        """Rewrite provider history for a rerun (never rotate).

        Cuts the engine's view of history at the TARGET's own prompt and
        everything after it, so the re-run's prompt does not sit beside
        the turn it replaces. Both rerun flavours cut: a retry is a redo
        too. Incident 2026-09-27 (session TP-20260927-214744-66d0b7) —
        the cut was gated on ``edited``, so a retry re-posted its prompt
        into a session still holding the original prompt, the original
        answer and the rest of the thread, and the re-run continued from
        the state it was supposed to replace. The ``superseded`` flag is
        a RECORD annotation; context is conversational, so a record-only
        supersede changes nothing the model reads.

        The cut point used to be the superseded TAIL, which kept the
        target's prompt in engine history and put the replacement
        straight after the superseded ask. Dropping the target's prompt
        too is what makes it a redo.

        The target's prompt id belongs to the turn that CONSUMED it, and
        the store records that turn on the assistant row after the
        target (a user row carries no ``delegation_id``) — so the anchor
        is ``dep_ids[0]``, the first turn at or after the target. That
        turn's trace holds exactly the target's prompt, because its
        answer is an assistant message and traces no prompt id.

        If that first turn has no mapping there is no honest cut point
        and we do NOT degrade to cutting at the tail — that is the
        behaviour being fixed. We return the preamble fallback instead,
        which at least tells the model the re-run replaces those turns.
        Never raises.
        """
        from sweave.runtime.trace_log import read_trace

        def _engine_ids(did: str | None) -> list[str]:
            if not did:
                return []
            try:
                events = read_trace(did)
            except Exception:  # noqa: BLE001
                return []
            ids: list[str] = []
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                if ev.get("event") == "engine_user_message" and ev.get("id"):
                    ids.append(str(ev["id"]))
                elif ev.get("event") == "opencode_user_messages":
                    ids.extend(str(i) for i in (ev.get("ids") or []))
            return ids

        dep_ids: list[str] = []
        for later in session.messages[from_index + 1:]:
            meta = getattr(later, "metadata", None) or {}
            did = meta.get("delegation_id")
            if did and did not in dep_ids:
                dep_ids.append(did)
        if not dep_ids:
            return "preamble_fallback:no_mapping"
        # dep_ids[0] is the turn that consumed the target's prompt, so
        # its ids lead the cut and ``rewrite_history_before`` (which
        # drops the earliest id and everything after) makes this a redo.
        before_ids: list[str] = _engine_ids(dep_ids[0])
        if not before_ids:
            return "preamble_fallback:no_mapping"
        for did in dep_ids[1:]:
            for mid in _engine_ids(did):
                if mid not in before_ids:
                    before_ids.append(mid)
        try:
            project_dir = self.project_dir_resolver(session.project_name)
        except Exception:  # noqa: BLE001
            project_dir = None
        worktree = self._workspace_for_session(session, project_dir)
        helper = getattr(self.runtime, "rewrite_history_before", None)
        if helper is None:
            return "preamble_fallback:no_runtime"
        try:
            return await helper(
                specialist_name="orchestrator",
                worktree_path=worktree,
                session_id=session.orchestrator_session_id,
                before_ids=before_ids,
                trace=None,
            )
        except Exception as exc:  # noqa: BLE001
            return f"preamble_fallback:{type(exc).__name__}"

    def _review_target_covered(self, store: Any, target: Any) -> bool:
        """True when a review target already has reviewer coverage.

        Covered = a verdict on record, a fix-round child (review
        happened — it produced rework), or a reviewer child still
        live or settled well (queued/running/review/done). A
        FAILED reviewer child does NOT cover: the review never
        completed, so re-review is still owed.
        """
        if getattr(target, "verdict", None) is not None:
            return True
        target_id = getattr(target, "delegation_id", None)
        for rec in store.list():
            if getattr(rec, "parent_task_id", None) != target_id:
                continue
            if getattr(rec, "fix_of", None) == target_id:
                return True
            if _is_reviewer_agent(getattr(rec, "agent", None)):
                if getattr(rec, "status", None) in (
                    "queued", "running", "review", "done",
                ):
                    return True
        return False

    async def _backstop_uncovered_reviews(
        self, session_id: str, delegation_id: str
    ) -> None:
        """Dispatch reviewer coverage this turn left without any.

        Incident 2026-09-17 (session
        Sweave-20260916-215042-3dba3a): the orchestrator verbalized
        reviewer need in synthesis ("both need reviewer pass") and
        the turn closed with zero reviewer delegations — intent with
        no execution. Depending on a closing turn to remember a
        defer is the gap; this backstop closes it: every direct
        child of the finished turn still sitting in ``review`` with
        a review_request but no coverage gets a reviewer delegation
        parented to ITSELF (the review target, per the synthesis
        contract — never the chat turn), validated through the same
        chain rules as an MCP defer (depth/loop/budget rejections
        skip loudly in trace, never fail anything).

        Runs once per normally-completed turn; children that settle
        AFTER the turn ended are covered by :meth:`review_entered`
        (both go through :meth:`_backstop_review_target`). Crash paths raise
        before reaching it; a user Stop does NOT always raise (the
        Stop-race gates in the body return the stopped bubble), so
        the stop is checked here: every Stop path records its result
        in ``_cancel_results`` inside the turn task, and this runs in
        that same task before :meth:`_cancel_live_turn` pops it. A
        stopped turn spawns nothing (B2 dogfood run 2026-11-23: a
        reviewer spawned after the Stop belonged to no live turn,
        could not be cancelled, and blocked the next turn's reviewer
        on the shared engine session). Best-effort throughout: trace
        events only, never raises.
        """
        from sweave.runtime.trace_log import TraceLog

        if delegation_id in self._cancel_results:
            try:
                TraceLog(delegation_id).append(
                    "review_backstop_skipped", {"reason": "turn stopped"}
                )
            except Exception:  # noqa: BLE001
                pass
            return
        try:
            if self.job_runner is None:
                return
            session = self.project_manager.get_session(session_id)
            if session is None:
                return
            project_dir = (
                self.project_dir_resolver(session.project_name)
                if session.project_name
                else None
            )
            store = await self.delegation_stores.for_project(
                project_dir or Path.home() / ".sweave"
            )
            manager = getattr(self.job_runner, "delegation_manager", None)
            if manager is None:
                return
            for target in store.list():
                if getattr(target, "parent_task_id", None) == delegation_id:
                    await self._backstop_review_target(
                        store, manager, target,
                        session_id=session_id, turn_id=delegation_id,
                    )
        except Exception as backstop_err:  # noqa: BLE001 — never fail a finished turn
            logger.warning(
                "ChatLoop: review backstop failed for %s: %s",
                delegation_id, backstop_err,
            )

    async def _backstop_review_target(
        self,
        store: Any,
        manager: Any,
        target: Any,
        *,
        session_id: str,
        turn_id: str,
    ) -> None:
        """Give one finished child of a chat turn a reviewer, if it is
        owed one. The one place a backstop reviewer is spawned: both
        triggers (the turn's end, :meth:`_backstop_uncovered_reviews`,
        and a child entering ``review`` after its turn already ended,
        :meth:`review_entered`) come through here.

        Owed = the child sits in ``review`` with a review_request and no
        coverage (:meth:`_review_target_covered`). The claim set closes
        the window where both triggers see the same child at once (the
        turn finishes while the child settles): the check and the claim
        run with no await between them, and the claim is released once
        the reviewer's record exists -- from then on coverage answers.
        Trace events land on the turn's trace (``turn_id``).
        """
        from sweave.runtime.job_runner import REVIEWER_HINT
        from sweave.runtime.trace_log import TraceLog

        request = getattr(target, "review_request", None)
        if (
            getattr(target, "status", None) != "review"
            or not isinstance(request, dict)
            or not request
        ):
            return
        target_id = target.delegation_id
        # Review choice (v20, 2026-11-30 ruling): an explicit
        # ``review: false`` on the submit suppresses the AUTOMATIC
        # reviewer only. The record still landed in ``review`` (the
        # settle path attached review_request + bundle and set
        # needs_attention — the human needs the diff material to judge
        # an unreviewed skip), so the human promotes by hand; this
        # guard takes the task out of the backstop's "uncovered" set
        # instead. Both triggers (turn end via
        # _backstop_uncovered_reviews, review entry via review_entered)
        # come through here, so ONE guard covers every automatic
        # reviewer start; choice None/True behave exactly as before.
        choice = getattr(target, "review_choice", None)
        if choice is False:
            skip_reason = getattr(target, "review_choice_reason", None) or ""
            try:
                TraceLog(turn_id).append(
                    "review_skipped",
                    {"target": target_id, "reason": skip_reason[:200]},
                )
            except Exception:  # noqa: BLE001
                pass
            return
        if target_id in self._review_backstop_claims:
            return
        if self._review_target_covered(store, target):
            return
        self._review_backstop_claims.add(target_id)
        try:
            # Re-read: the review bundle pointer lands on the stored
            # record during the review transition.
            current = store.get(target_id) or target
            brief = _build_review_task(
                current, request, getattr(store, "project_dir", None)
            )
            reason = f"review backstop for {target_id} (uncovered review_request)"
            try:
                checked = manager.validate(
                    parent=target,
                    target=REVIEWER_HINT,
                    task=brief,
                    reason=reason,
                )
            except Exception as chain_err:  # noqa: BLE001
                try:
                    TraceLog(turn_id).append(
                        "review_backstop_rejected",
                        {"target": target_id, "error": str(chain_err)[:200]},
                    )
                except Exception:  # noqa: BLE001
                    pass
                return
            try:
                child = await self.job_runner.submit(
                    agent=REVIEWER_HINT,
                    task=brief,
                    parent_task_id=target_id,
                    parent_session_id=session_id,
                    project_name=getattr(target, "project_name", None),
                    reason=reason,
                    depth=checked.depth,
                    chain_root_id=checked.chain_root_id,
                    coordination_tokens=checked.coordination_tokens,
                )
            except Exception as submit_err:  # noqa: BLE001
                logger.warning(
                    "ChatLoop: review backstop submit failed for %s: %s",
                    target_id, submit_err,
                )
                return
            try:
                manager.commit(checked)
            except Exception as commit_err:  # noqa: BLE001
                logger.warning(
                    "ChatLoop: review backstop commit failed for %s: %s",
                    target_id, commit_err,
                )
            try:
                TraceLog(turn_id).append(
                    "review_backstop_spawned",
                    {"target": target_id, "reviewer": child.delegation_id},
                )
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._review_backstop_claims.discard(target_id)

    async def review_entered(self, delegation: Any, store: Any) -> None:
        """JobRunner hook: ``delegation`` just entered ``review``.

        Slash-commands run 1 (2026-11-24): the orchestrator dispatched
        and ended its turn while the children ran; the turn-end backstop
        found nothing in ``review`` yet, and nothing looked again when
        the children settled -- no reviewer ran. "Is this finished child
        owed a reviewer" is a question for the moment the child settles,
        so the runner calls this on every entry into ``review``.

        Only direct children of a chat turn are in scope (as at turn
        end). While the turn is still running nothing happens here: the
        orchestrator may still dispatch a reviewer itself, and the
        turn-end backstop covers whatever it does not. Once the turn is
        ``done`` the child is backstopped now. A turn that failed or was
        stopped gets no backstop (the turn-end rule). Never raises.
        """
        parent_id = getattr(delegation, "parent_task_id", None)
        if not parent_id:
            return
        try:
            manager = getattr(self.job_runner, "delegation_manager", None)
            parent = store.get(parent_id)
            if (
                manager is None
                or parent is None
                or getattr(parent, "kind", "task") != "chat"
                or parent.status != "done"
                or parent_id in self._cancel_results
            ):
                return
            target = store.get(delegation.delegation_id)
            if target is None:
                return
            await self._backstop_review_target(
                store, manager, target,
                session_id=parent.parent_session_id, turn_id=parent_id,
            )
        except Exception as err:  # noqa: BLE001 -- never fail the child's settle
            logger.warning(
                "ChatLoop: late review backstop failed for %s: %s",
                getattr(delegation, "delegation_id", "?"), err,
            )

    async def cancel_turn(
        self,
        session_id: str,
        operation_id: str | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Stop the live turn for *session_id* (Stop button).

        Cancels the whole subtree: live child delegations first
        (via the JobRunner — their tasks are cancelled and their
        records transition to failed/cancelled), then the parent
        turn task itself. The stopped turn persists a ``cancelled``
        assistant bubble carrying the already-streamed partial text,
        so unlike a server kill nothing is lost from the thread.
        Pending escalations of the stopped subtree resolve as
        skipped (the human stopped instead of answering).

        Raises ``ValueError`` when no turn is running for the
        session (the router maps it to 404), and
        ``SessionRevisionConflict`` when ``expected_revision`` is
        stale (the router maps it to a 409 the UI can refetch).

        Session state machine (Step 1): a Stop is a mutating
        command, so it takes an ``operation_id`` and an OPTIONAL
        ``expected_revision``. The check runs before the kill, so
        a double tap replays the recorded bubble instead of
        killing twice, and a stale client gets a conflict rather
        than an out-of-order stop. The revision is optional because
        a Stop is reactive — the live turn's own send already
        advanced it, so a client that always sent a revision could
        deadlock itself out of stopping a turn. The UI resolves
        that by refetching and retrying the same operation without a
        revision: a Stop destroys no conversation state, so the
        retry cannot lose work (unlike a retried undo).
        """
        entry = self._active_turns.get(session_id)
        task = self._turn_tasks.get(session_id)
        if task is None and entry is None and session_id not in self._turn_inflight:
            raise ValueError(f"No active turn for session '{session_id}'")
        if task is None:
            # Pre-registration window (guard passed, lock not yet
            # acquired): nothing cancellable exists yet.
            raise ValueError(
                f"Turn for session '{session_id}' is not yet running"
            )
        delegation_id = (
            entry.delegation_id
            if entry is not None and entry.delegation_id
            else self._turn_delegations.get(session_id)
        )
        if delegation_id is None:
            raise ValueError(f"No active turn for session '{session_id}'")

        operation_id = operation_id or f"cancel-op-{uuid.uuid4().hex}"
        operation = self.project_manager.begin_session_operation(
            session_id,
            operation_id,
            expected_revision=expected_revision,
            kind="chat.cancel",
        )
        if operation.duplicate:
            return self._resolve_duplicate_cancel(session_id, operation)
        try:
            result = await self._cancel_live_turn(
                session_id=session_id,
                delegation_id=delegation_id,
                task=task,
            )
        except Exception as exc:
            # The Stop did not complete, so nothing will consume the
            # flag _cancel_live_turn set. Drop it: a turn that keeps
            # running must report its own failures honestly rather than
            # as a stop the user never got. Delegation ids are unique
            # per turn, so a stale entry could never match a later
            # gate anyway — this is just not leaking a set entry.
            self._cancel_requested.discard(delegation_id)
            self.project_manager.complete_session_operation(
                session_id, operation_id, error=str(exc)
            )
            raise
        self.project_manager.complete_session_operation(
            session_id,
            operation_id,
            result_id=result.get("id") if isinstance(result, dict) else None,
        )
        return result

    def _resolve_duplicate_cancel(
        self, session_id: str, operation: Any
    ) -> dict[str, Any]:
        """Replay a recorded Stop instead of killing a second time.

        The receipt keeps only the stopped bubble's id (the bubble
        itself is persisted on the session), so a duplicate resolves
        it from the transcript. An ``accepted`` receipt means a Stop
        with this id is still in flight — never run the kill twice.
        """
        if operation.status == "completed" and operation.result:
            return operation.result
        if operation.status == "completed" and operation.result_id:
            session = self.project_manager.get_session(session_id)
            if session is not None:
                for message in session.messages:
                    if message.id == operation.result_id:
                        return message.to_dict()
        if operation.status == "failed":
            raise RuntimeError(operation.error or "The Stop already failed")
        raise TurnActiveError(
            f"Operation '{operation.operation_id}' is already running",
            snapshot=self.active_turn_snapshot(session_id) or {},
        )

    async def _cancel_live_turn(
        self,
        *,
        session_id: str,
        delegation_id: str,
        task: asyncio.Task,
    ) -> dict[str, Any]:
        """The kill half of :meth:`cancel_turn` (no operation state).

        Cancels the live subtree, skips its pending questions, kills
        the provider-side work, then awaits the turn task and returns
        the persisted ``cancelled`` bubble.
        """
        # Flag BEFORE anything that can kill (incidents 2026-09-17 and
        # 2026-09-25): the body must already know a Stop is in flight
        # so it routes to the cancel handshake instead of persisting a
        # loud error bubble. It has to be the FIRST statement, not
        # "before _kill_parent_turn": JobRunner.cancel_subtree also
        # aborts the ROOT chat record's engine session, and that abort
        # is what actually ends a live provider call. The live gate
        # (2026-09-25, chat-ab256c21e97b) stopped a turn inside the
        # first seconds of provider work and persisted
        # "[chat error: engine_failed_before_work: provider_error:
        # user-abort]" instead of the stopped bubble — the subtree
        # abort's ~20ms round trip let the body reach its routing gate
        # while the flag was still unset, so every gate missed and the
        # error text stood as the reply. Any failure under an active
        # cancel is post-stop noise by definition, so set the flag
        # first and let the gates decide.
        self._cancel_requested.add(delegation_id)
        cancelled_ids: list[str] = []
        if self.job_runner is not None:
            try:
                cancelled_ids = await self.job_runner.cancel_subtree(delegation_id)
            except Exception as subtree_err:  # noqa: BLE001
                logger.warning(
                    "ChatLoop: subtree cancel failed for %s: %s",
                    delegation_id, subtree_err,
                )
        # Pending questions on the stopped subtree resolve as
        # skipped (the human stopped instead of answering); without
        # this the attention flag would strand on dead delegations.
        if self.escalation_store is not None:
            for did in [delegation_id, *cancelled_ids]:
                try:
                    await self.escalation_store.skip(delegation_id=did)
                except Exception:  # noqa: BLE001
                    continue
        # Kill the work, keep the session (no-rotation invariant).
        # The asyncio cancel below is the waiting guarantee; this
        # owns stopping the provider-side work: engine turns die via
        # the sidecar abort, opencode turns via serve abort with a
        # serve-restart fallback. Best-effort per id, never raising.
        try:
            await self._kill_parent_turn(session_id, delegation_id)
        except Exception as kill_err:  # noqa: BLE001
            logger.warning(
                "ChatLoop: parent kill failed for %s: %s",
                delegation_id, kill_err,
            )
        if cancelled_ids:
            try:
                from sweave.harness.engine import abort_engine_session

                session = self.project_manager.get_session(session_id)
                project_dir = (
                    self.project_dir_resolver(session.project_name)
                    if session is not None and session.project_name
                    else None
                )
                store = await self.delegation_stores.for_project(
                    project_dir or Path.home() / ".sweave"
                )
                for did in cancelled_ids:
                    try:
                        rec = store.get(did)
                        sid = (
                            getattr(rec, "engine_session_id", None)
                            if rec is not None
                            else None
                        )
                        if sid and sid.startswith("eng_"):
                            await abort_engine_session(sid)
                    except Exception:  # noqa: BLE001
                        continue
            except Exception as child_kill_err:  # noqa: BLE001
                logger.warning(
                    "ChatLoop: child kill failed for %s: %s",
                    delegation_id, child_kill_err,
                )

        # (Flag already set above, before the kill.)
        task.cancel()
        try:
            await asyncio.wait_for(
                asyncio.gather(task, return_exceptions=True),
                timeout=30.0,
            )
        except TimeoutError:
            logger.warning(
                "ChatLoop: turn task did not settle after cancel of %s",
                delegation_id,
            )
        result = self._cancel_results.pop(delegation_id, None)
        if result is None:
            # The turn settled before the cancel handshake ran (its
            # bubble is already the thread's latest message) — return
            # it instead of 500ing a Stop the user legitimately hit
            # (incident 2026-09-17). Only when the settled bubble
            # demonstrably belongs to this turn; anything else is
            # still a loud internal error.
            result = self._already_settled_turn_bubble(
                session_id, delegation_id
            )
            if result is None:
                raise RuntimeError(
                    f"Turn for session '{session_id}' stopped but the "
                    "stopped bubble was not persisted"
                )
            logger.warning(
                "ChatLoop: turn %s settled before the cancel "
                "handshake; returning its bubble",
                delegation_id,
            )
        return result

    def _already_settled_turn_bubble(
        self, session_id: str, delegation_id: str
    ) -> dict[str, Any] | None:
        """Return this turn's already-persisted bubble, if any.

        Narrow fallback for the cancel race: the turn task finished
        (bubble persisted, delegation terminal) between the active
        check and the cancel handshake. Matches only when the
        thread's latest assistant message demonstrably belongs to
        this turn; never raises.
        """
        try:
            session = self.project_manager.get_session(session_id)
            if session is None or not session.messages:
                return None
            last = session.messages[-1]
            if getattr(last, "role", None) != "assistant":
                return None
            meta = getattr(last, "metadata", None) or {}
            if meta.get("delegation_id") != delegation_id:
                return None
            return last.to_dict()
        except Exception:  # noqa: BLE001
            return None

    async def _cancel_finalise(
        self,
        *,
        session_id: str,
        delegation_id: str,
    ) -> dict[str, Any]:
        """Persist a user-stopped turn (single writer).

        Runs inside the dying turn task (flag consumed by the
        caller): marks the chat delegation failed/cancelled, verifies
        the kill (the cancel path already attempted it; this is the
        backstop), and persists the already-streamed partial text as a
        ``cancelled`` assistant bubble so the thread shows the stop
        instead of a hole. The orchestrator binding is KEPT
        (no-rotation invariant) — the next turn continues the same
        session. Mirrors :meth:`_finalise_turn`'s event contract.
        """
        from sweave.runtime.trace_log import TraceLog

        entry = self._active_turns.get(session_id)
        partial = entry.stream_text if entry is not None else ""
        thinking = (
            entry.thinking_text if entry is not None and entry.thinking_text else None
        )
        round_no = entry.round if entry is not None else 0
        cancelled_tools = (
            list(entry.tools) if entry is not None and entry.tools else None
        )
        session = self.project_manager.get_session(session_id)
        if session is None:
            raise ValueError(f"Session '{session_id}' not found")
        store = await self.delegation_stores.for_project(
            session.project_name
            and self.project_dir_resolver(session.project_name)
            or Path.home() / ".sweave"
        )
        await store.update(
            delegation_id,
            status="failed",
            completed_at=datetime.now(),
            output=partial,
            error=CANCELLED_BY_USER_ERROR,
        )
        # Chain release for the same reason as _crash_finalise: the
        # Stop path settles the chat turn's record directly, and a chat
        # turn is its own chain root.
        self._release_chat_chain(delegation_id, store)
        await self._emit(
            "delegation.status_changed",
            {
                "delegation_id": delegation_id,
                "status": "failed",
                "kind": "chat",
                "session_id": session_id,
            },
        )
        try:
            TraceLog(delegation_id).append("turn_cancelled", {"by": "user"})
        except Exception:  # noqa: BLE001
            pass
        # No rotation: the kill was attempted on the cancel path;
        # verify it here (the dying task's backstop) and keep the
        # binding unconditionally.
        try:
            await self._kill_parent_turn(session_id, delegation_id)
        except Exception:  # noqa: BLE001
            pass
        stripped = partial.strip()
        content = (
            stripped + "\n\n[turn stopped by user — partial reply kept]"
            if stripped
            else "[turn stopped by user before any output]"
        )
        metadata: dict[str, Any] = {
            "delegation_id": delegation_id,
            "turn_round": round_no,
            "turn_final": True,
            "cancelled": True,
        }
        if thinking:
            metadata["thinking"] = thinking
        if cancelled_tools:
            metadata["tools"] = cancelled_tools
        assistant_msg = self.project_manager.append_message(
            session_id,
            role="assistant",
            content=content,
            agent="orchestrator",
            metadata=metadata,
        )
        await self._emit(
            "message.added",
            {
                "session_id": session_id,
                "message": assistant_msg.to_dict(),
            },
        )
        return assistant_msg.to_dict()

    async def _run_turn_body(
        self,
        *,
        session_id: str,
        user_content: str,
        delegation_id: str,
        coalescer_box: list,
        thinking_box: list,
        # Rerun path: reuse an already-persisted user message instead
        # of persisting a duplicate (the rerun endpoint owns the
        # edit + supersede bookkeeping before calling us).
        existing_user_msg: Any | None = None,
        rerun_info: dict[str, Any] | None = None,
        requested_mode: str | None = None,
        skill_prompt: str | None = None,  # see run_turn
        # Slash-command record (finding 5): persisted on a FRESH turn's
        # user message metadata so a rerun re-expands the body. A rerun
        # consumes the record (rerun_turn re-expands it itself) — never
        # re-persisted from here.
        command: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
            # 1) Persist the user message (fresh turns only; reruns
            # reuse the existing row and must NOT re-emit it — the UI
            # reconciles by id and a second add would duplicate).
            session = self.project_manager.get_session(session_id)
            if session is None:
                raise ValueError(f"Session '{session_id}' not found")
            fallback_mode = _normalise_turn_mode(
                None, getattr(session, "mode", "orchestrate")
            )
            if existing_user_msg is None:
                mode = _normalise_turn_mode(requested_mode, fallback_mode)
                user_msg = self.project_manager.append_message(
                    session_id,
                    role="user",
                    content=user_content,
                    metadata={
                        "mode": mode,
                        "turn_id": delegation_id,
                        # Finding 5: the command record lets a rerun
                        # re-expand the skill body (the typed text
                        # alone lost it).
                        **(
                            {"command": dict(command)}
                            if isinstance(command, dict) and command.get("name")
                            else {}
                        ),
                    },
                )
                await self._emit(
                    "message.added",
                    {
                        "session_id": session_id,
                        "message": user_msg.to_dict(),
                    },
                )
            else:
                user_msg = existing_user_msg
                message_mode = (user_msg.metadata or {}).get("mode")
                mode = _normalise_turn_mode(
                    requested_mode, message_mode or fallback_mode
                )
                user_msg.metadata["turn_id"] = delegation_id
                self.project_manager.save_messages(session)

            project_dir = self.project_dir_resolver(session.project_name)
            workspace_path = self._workspace_for_session(session, project_dir, mode)
            specialist = await self._resolve_orchestrator_specialist(
                project_dir, session.project_name
            )
            model_str = await self._resolve_model(session.project_name)
            turn_scope = self._turn_scope_for(session.project_name)
            store = await self.delegation_stores.for_project(
                project_dir or Path.home() / ".sweave"
            )

            # 2) Build + persist the chat Delegation record. The
            # delegation id is generated by run_turn/rerun_turn up
            # front so the turn-activity registry carries it from the
            # first moment (a refresh inside the first second still
            # gets a rescuable snapshot).
            delegation = Delegation(
                delegation_id=delegation_id,
                task_id=f"chat-{uuid.uuid4().hex[:12]}",
                agent="orchestrator",
                model=model_str or "",
                task=user_content,
                parent_session_id=session_id,
                project_name=session.project_name,
                parent_task_id=None,  # chat is top-level
                depth=0,
                chain_root_id=None,
                coordination_tokens=0,
                kind="chat",
                status="running",
                started_at=datetime.now(),
            )
            await store.add(delegation)
            await self._emit(
                "delegation.status_changed",
                {
                    "delegation_id": delegation.delegation_id,
                    "status": "running",
                    "kind": "chat",
                    "session_id": session_id,
                },
            )

            # 3) Build the runtime's composed prompt for the first
            # turn (M1.7 step 4). The composer is the runtime's view;
            # the LLM sees what the runtime built, not the bare user
            # message. On the first turn of a new session,
            # last_memory_recall_ts is None -> "what's new" is empty
            # (per the plan's inter-session rules). The Session's
            # last_memory_recall_ts is set after the turn.
            from sweave.runtime.trace_log import TraceLog

            trace = TraceLog(delegation_id=delegation.delegation_id)
            if rerun_info is not None:
                trace.append("rerun", dict(rerun_info))
            before_manifest: dict[str, Any] | bool = True
            if mode == "direct":
                try:
                    workspace_path = await self._ensure_direct_workspace(
                        session=session,
                        project_dir=project_dir,
                        delegation=delegation,
                        store=store,
                        trace=trace,
                    )
                except Exception as exc:  # noqa: BLE001
                    error = (
                        "[chat error: direct workspace unavailable: "
                        f"{type(exc).__name__}: {exc}]"
                    )
                    trace.append(
                        "direct_workspace_failed",
                        {"error": error},
                    )
                    return await self._finalise_turn(
                        session=session,
                        session_id=session_id,
                        user_msg=user_msg,
                        delegation_id=delegation.delegation_id,
                        error_text=error,
                    )
                try:
                    before_manifest = await self._capture_chat_snapshot(
                        session=session,
                        project_dir=project_dir,
                        turn_id=delegation.delegation_id,
                        phase="before",
                        trace=trace,
                        mode=mode,
                    )
                except SnapshotBudgetExceeded as budget_err:
                    # Retention ruling 2026-09-26: refuse the turn with
                    # the reason, BEFORE any provider work. Nothing is
                    # written, so nothing is lost -- and the thread never
                    # grows a Direct turn that quietly has no undo point.
                    return await self._finalise_turn(
                        session=session,
                        session_id=session_id,
                        user_msg=user_msg,
                        delegation_id=delegation.delegation_id,
                        error_text=f"[chat error: {budget_err}]",
                    )
                if not before_manifest:
                    error = "[chat error: worktree snapshot unavailable]"
                    return await self._finalise_turn(
                        session=session,
                        session_id=session_id,
                        user_msg=user_msg,
                        delegation_id=delegation.delegation_id,
                        error_text=error,
                    )

                # Change log, Phase A: record the same boundary beside the
                # copy store's, and only once the turn is definitely going
                # ahead -- after the budget refusal and the "snapshot
                # unavailable" bail-out above, since a turn that never reaches
                # the provider has no work worth a boundary.
                #
                # Guarded HERE as well as inside the helper, on purpose. The
                # guarantee is "a log failure can never fail a turn", and a
                # guarantee that lives only inside one method stops holding
                # the moment a test, a subclass, or a future edit calls it
                # directly. Phase A reads nothing from this log, so it is a
                # passenger; a passenger cannot break the flight.
                try:
                    await self._capture_change_log(
                        session=session,
                        project_dir=project_dir,
                        turn_id=delegation.delegation_id,
                        phase="before",
                        mode=mode,
                    )
                except Exception:  # noqa: BLE001
                    pass

            # The resolved envelope (plan §2): ONE place that knows what
            # this turn actually runs as — mode, profile, model, the cwd
            # it executes in, the base commit it starts from, the write
            # policy + permission roots, and the ids/revision that made
            # it durable. Recorded three ways so the server's truth is
            # readable: a `turn_envelope` trace event, the turn's own
            # user-message row (the record the UI and the transcript
            # read), and the session's `last_turn_envelope` (the
            # currently-authoritative envelope, ruling 3).
            project = self.project_manager.get_project(session.project_name)
            is_direct = mode == "direct"
            envelope = build_turn_envelope(
                turn_id=delegation.delegation_id,
                session_id=session_id,
                mode=mode,
                profile=getattr(specialist, "name", "orchestrator") or "orchestrator",
                harness=getattr(specialist, "harness", None),
                model=model_str or None,
                cwd=str(workspace_path),
                worktree=(
                    str(getattr(session, "direct_worktree_path", "") or "") or None
                    if is_direct
                    else None
                ),
                branch=(
                    getattr(session, "direct_branch", None) if is_direct else None
                ),
                base_commit=(
                    str(before_manifest.get("base_commit") or "")
                    if isinstance(before_manifest, dict)
                    else None
                ) or None,
                # Direct-only by construction: an Orchestrate turn runs
                # in the main checkout, which is not a rollback target
                # (ruling 9), so it carries no write scope.
                write_scope=(
                    str(getattr(session, "direct_worktree_path", "") or "") or None
                    if is_direct
                    else None
                ),
                write_policy=write_policy_for_mode(mode),
                permission_roots=list(
                    getattr(project, "permission_roots", None) or []
                ),
                session_revision=int(getattr(session, "revision", 0) or 0),
                engine_session_id=getattr(session, "orchestrator_session_id", None),
            )
            try:
                trace.append("turn_envelope", dict(envelope))
            except Exception:  # noqa: BLE001
                pass
            # The message row is the per-turn record: persist it with
            # save_messages (save_session writes meta only, never
            # bodies) so the facts survive a restart.
            user_msg.metadata.update(envelope_facts(envelope))
            self.project_manager.save_messages(session)
            session.last_turn_envelope = envelope
            self.project_manager.save_session(session)

            def _get_orch_id() -> str | None:
                return session.orchestrator_session_id

            def _set_orch_id(new_id: str) -> None:
                session.orchestrator_session_id = new_id
                self.project_manager.save_session(session)

            composed = await self._compose_prompt(
                session=session,
                user_content=skill_prompt or user_content,  # see run_turn
                project_dir=workspace_path,
                children=None,
            )
            # The caller_delegation_id wrapper is prepended so the
            # LLM can pass it back to MCP defer. The composed body
            # is the runtime's view; the LLM never sees the bare
            # user content alone.
            first_turn_body = (
                f"[sweave: caller_delegation_id={delegation.delegation_id}]\n\n"
                + orchestrator_mode_notice(
                    mode,
                    worktree_path=str(workspace_path),
                    branch=session.direct_branch,
                )
                + "\n\n"
                + composed.to_body()
            )
            # Preamble fallback (a rerun with no id mapping): the
            # binding was kept but the redone prompt and its tail could
            # not be reverted — name the rewrite explicitly so the model
            # does not treat stale history as live intent. Reached by
            # retries too, not just edits (2026-09-27).
            if rerun_info is not None and str(
                rerun_info.get("history_rewrite", "")
            ).startswith("preamble_fallback"):
                first_turn_body = (
                    "[sweave: history rewrite — the user edited an "
                    "earlier message. Treat the user content below as "
                    "replacing the superseded turns; ignore any "
                    "contradicted instructions in the conversation "
                    "history.]\n\n" + first_turn_body
                )

            # M1.8: streaming coalescer. The chat loop wraps the
            # harness's on_chunk callback in a coalescer that
            # emits chat.delta events on the bus at most every
            # ``stream_coalesce_ms`` (or sooner if the buffer
            # crosses ``stream_char_threshold``). The chat.delta
            # payload carries the live turn's delegation_id so
            # the UI can scope updates to the right bubble.
            #
            # Refresh-recovery hook: each emit also appends to the
            # turn-activity registry's stream_text (so GET .../turn
            # serves the accumulated snapshot) and -- rate-limited to
            # ``stream_persist_interval`` -- persists the partial
            # reply onto the delegation record, so a hard server
            # death leaves the text on disk (boot recovery surfaces
            # it on the failed record).
            #
            # Multi-message turns (2026-09-11): every event carries
            # the live ``round`` (0 = first turn, 1 = synthesis) so
            # the UI scopes streaming bubbles per round instead of
            # merging both rounds into one bubble that the final
            # message then replaces. The registry resets its text on
            # a round change (the prior round is already persisted).
            last_persist = {"t": asyncio.get_running_loop().time()}
            round_box = {"round": 0}

            async def _emit_delta(text: str) -> None:
                entry = self._active_turns.get(session_id)
                if entry is not None:
                    if entry.round != round_box["round"]:
                        entry.round = round_box["round"]
                        entry.stream_text = ""
                    entry.stream_text += text
                    await self._emit(
                        "chat.delta",
                        {
                            "session_id": session_id,
                            "delegation_id": delegation_id,
                            "round": round_box["round"],
                            "text": text,
                        },
                    )
                    loop_t = asyncio.get_running_loop().time()
                    if (
                        self.stream_persist_interval > 0
                        and entry.stream_text
                        and loop_t - last_persist["t"]
                        >= self.stream_persist_interval
                    ):
                        last_persist["t"] = loop_t
                        try:
                            await store.update(
                                delegation_id,
                                output=entry.stream_text,
                            )
                        except Exception as persist_err:  # noqa: BLE001
                            logger.warning(
                                "ChatLoop: stream snapshot persist "
                                "failed for %s: %s",
                                delegation_id, persist_err,
                            )
                    return
                # No registry entry (pre-registration emit or a
                # non-registry turn): emit only.
                await self._emit(
                    "chat.delta",
                    {
                        "session_id": session_id,
                        "delegation_id": delegation_id,
                        "round": round_box["round"],
                        "text": text,
                    },
                )

            def _make_coalescer() -> ChatDeltaCoalescer:
                return ChatDeltaCoalescer(
                    emit=_emit_delta,
                    flush_interval_ms=self.stream_coalesce_ms,
                    char_threshold=self.stream_char_threshold,
                )

            coalescer = _make_coalescer()
            coalescer.start()
            # M1.8: stash the coalescer in the box so the
            # run_turn try/finally can close it on every exit
            # path. The box avoids the early-binding problem of
            # the coalescer not existing when run_turn sets up
            # the try/finally.
            coalescer_box[0] = coalescer

            def _on_chunk(text: str) -> None:
                segments.append(("text", text))
                coalescer.push(text)

            # Thinking capture: a second coalescer over the
            # runtime's on_reasoning callback emits chat.thinking
            # events (same shape as chat.delta) so the UI can
            # render a live Thinking block. An ordered segment log
            # records text/reasoning chunks in ARRIVAL order so the
            # persisted message keeps interleave fidelity (think, act,
            # think, answer renders in that order — never coalesced
            # into one Thinking blob + one answer). Only providers
            # that emit reasoning parts produce reasoning segments.
            segments: list[tuple[str, str]] = []

            async def _emit_thinking(text: str) -> None:
                entry = self._active_turns.get(session_id)
                if entry is not None:
                    if entry.round != round_box["round"]:
                        entry.round = round_box["round"]
                        entry.thinking_text = ""
                    entry.thinking_text += text
                await self._emit(
                    "chat.thinking",
                    {
                        "session_id": session_id,
                        "delegation_id": delegation_id,
                        "round": round_box["round"],
                        "text": text,
                    },
                )

            def _make_thinking_coalescer() -> ChatDeltaCoalescer:
                return ChatDeltaCoalescer(
                    emit=_emit_thinking,
                    flush_interval_ms=self.stream_coalesce_ms,
                    char_threshold=self.stream_char_threshold,
                )

            thinking_coalescer = _make_thinking_coalescer()
            thinking_coalescer.start()
            thinking_box[0] = thinking_coalescer

            def _on_reasoning(text: str) -> None:
                segments.append(("reasoning", text))
                thinking_coalescer.push(text)

            # Visible compaction (slash-commands Task 3): an automatic
            # compaction inside this normal turn streams the SAME
            # chat.compaction events and persists the SAME transcript
            # entry as a manual /compact (one writer,
            # _persist_compaction_entry). The entry's immediate persist
            # from the callback is what orders it BEFORE this turn's
            # assistant message (_finalise_turn runs after the run
            # settles). No focus: the auto trigger carries none.
            _auto_compaction_cb = await self._compaction_ws_events(
                session_id=session_id,
                trigger_fallback="auto",
                focus_override=None,
                persist_on_terminal=True,
            )

            # Change log, Step 2: the turn's attributor. Created here (Direct
            # turns only -- Orchestrate has no worktree, so there is nothing
            # to attribute against) and published on the active-turn entry,
            # because `_on_tool` lives in this scope while the `finally` that
            # records the after boundary lives in the CALLER's. The registry
            # entry is the one place both can reach; it is popped after that
            # `finally` runs, so the attributor is still there when needed.
            attributor: Any = None
            if mode == "direct":
                direct_wt = getattr(session, "direct_worktree_path", None)
                if direct_wt:
                    try:
                        from sweave.chat.attribution import TurnAttributor

                        attributor = TurnAttributor(direct_wt)
                        _entry = self._active_turns.get(session_id)
                        if _entry is not None:
                            _entry.attributor = attributor
                    except Exception:  # noqa: BLE001
                        attributor = None

            # Tool transparency: per-callID compact rows for the live
            # round. The harness reports every transition via on_tool;
            # latest-status-wins per callID (pending -> running ->
            # completed | error). Each transition emits a chat.tool WS
            # event (no coalescing: tool counts are tiny vs text) and
            # refreshes the registry snapshot so reconnects see them.
            # Delegation-generic: keyed by (delegation, round) so
            # future specialist chats reuse the pipeline unchanged.
            from sweave.chat.tools import (
                MAX_TOOLS_PER_MESSAGE,
                compact_tool_record,
            )

            tools_by_call: dict[str, dict[str, Any]] = {}
            tools_order: list[str] = []

            async def _on_tool(event: dict[str, Any]) -> None:
                # Change log, Step 2: the attributor reads the SAME event
                # stream that builds the tool rows, so there is exactly one
                # reader of the harness wire and no second place where a
                # tool's path could be parsed differently. Fed first and
                # unguarded-past-its-own-try because attribution must not
                # depend on the row cap below: a turn that runs out of
                # MAX_TOOLS_PER_MESSAGE rows has still changed files, and an
                # attribution that silently stopped would look like a turn
                # that touched nothing.
                if attributor is not None:
                    attributor.observe(event)
                try:
                    row = compact_tool_record(
                        event, round=round_box["round"]
                    )
                except Exception:  # noqa: BLE001 — never fail a turn
                    return
                call_id = str(row.get("callID") or "")
                if not call_id:
                    return
                if call_id not in tools_by_call:
                    if len(tools_order) >= MAX_TOOLS_PER_MESSAGE:
                        return
                    tools_order.append(call_id)
                    # First sighting takes a position in the arrival
                    # log so the persisted segments render tools
                    # interleaved with thinking/text (opencode-style
                    # timeline). Status updates only refresh the row.
                    segments.append(("tool", call_id))
                tools_by_call[call_id] = row
                current = [tools_by_call[c] for c in tools_order]
                entry = self._active_turns.get(session_id)
                if entry is not None:
                    if entry.round != round_box["round"]:
                        entry.round = round_box["round"]
                        entry.stream_text = ""
                        entry.thinking_text = ""
                        entry.tools = []
                    entry.tools = list(current)
                await self._emit(
                    "chat.tool",
                    {
                        "session_id": session_id,
                        "delegation_id": delegation_id,
                        "round": round_box["round"],
                        "tool": dict(row),
                    },
                )

            def _round_tools() -> list[dict[str, Any]]:
                return [dict(tools_by_call[c]) for c in tools_order]

            async def _finish(**kwargs: Any) -> dict[str, Any]:
                """Persist the final message, closing the stream first.

                The coalescer's final flush MUST precede the
                authoritative ``message.added``: deltas are partial
                snapshots and the persisted message replaces them.
                Flushing after finalise (the old run_turn-finally-only
                order) left a trailing ``chat.delta`` that the UI
                rendered as a second, never-finalized streaming
                bubble with the turn stuck in "running".
                """
                if coalescer_box[0] is not None:
                    await coalescer_box[0].close_and_flush()
                if thinking_box[0] is not None:
                    await thinking_box[0].close_and_flush()
                thinking_text = "".join(
                    t for kind, t in segments if kind == "reasoning"
                )
                # Segments persist when the turn has reasoning OR tool
                # markers: a text-only tool-less turn keeps the legacy
                # single-block shape (no redundant single-text segment
                # in payloads). Tool markers ride as {"kind": "tool",
                # "callID"} — the row lookup stays metadata.tools.
                has_tool_markers = any(kind == "tool" for kind, _ in segments)
                segments_payload = (
                    [
                        {"kind": "tool", "callID": t}
                        if kind == "tool"
                        else {"kind": kind, "text": t}
                        for kind, t in segments
                    ]
                    if thinking_text or has_tool_markers
                    else None
                )
                return await self._finalise_turn(
                    session=session,
                    session_id=session_id,
                    user_msg=user_msg,
                    thinking_text=thinking_text or None,
                    segments=segments_payload or None,
                    tools=_round_tools() or None,
                    **kwargs,
                )

            first_turn_text = await self._run_orchestrator_turn(
                specialist=specialist,
                delegation=delegation,
                worktree_path=workspace_path,
                project_dir=project_dir,
                message=first_turn_body,
                trace=trace,
                model_str=model_str,
                session_id_getter=_get_orch_id,
                session_id_setter=_set_orch_id,
                on_chunk=_on_chunk,
                on_reasoning=_on_reasoning,
                on_tool=_on_tool,
                on_compaction=_auto_compaction_cb,
                timeout=turn_scope["timeout"],
                max_retries=turn_scope["retries"],
                project_harness=turn_scope["project_harness"],
                orchestrator_mode=mode,
            )
            self._remember_engine_message_id(
                session, user_msg, delegation.delegation_id
            )

            # Update the Session's "what's new" anchors for the
            # next turn. ``now`` is the post-turn timestamp; this
            # becomes the lower bound for memory entries on the
            # NEXT turn (the user explicitly chose this behaviour:
            # "what's new" excludes entries seen on THIS turn).
            session.last_memory_recall_ts = datetime.now()
            if self.git_snapshotter is not None and workspace_path is not None:
                session.last_git_snapshot = self.git_snapshotter.snapshot(
                    workspace_path
                )
            self.project_manager.save_session(session)
            # Trace what was injected and what was dropped (M1.7
            # step 4 audit trail). Step 3 adds the session-stable
            # sections + the context.built audit event (same shape
            # the native engine emits — one source for both).
            trace.append(
                "composed_prompt",
                {
                    "memory_chars": len(composed.memory_section),
                    "whats_new_chars": len(composed.whats_new_section),
                    "synthesis_chars": len(composed.synthesis_section),
                    "handoff_owed_chars": len(composed.handoff_owed_section),
                    "transcript_ref_chars": len(composed.transcript_ref),
                    "instructions_chars": len(composed.instructions_section),
                    "skills_chars": len(composed.skills_section),
                    "user_chars": len(composed.user_message),
                    "dropped_memory": len(composed.dropped_memory),
                    "dropped_whats_new": len(composed.dropped_whats_new),
                    "dropped_synthesis": len(composed.dropped_synthesis),
                    "dropped_instructions": len(
                        composed.dropped_instructions
                    ),
                    "dropped_skills": len(composed.dropped_skills),
                },
            )
            if composed.context_audit is not None:
                trace.append("context.built", dict(composed.context_audit))
            if first_turn_text.startswith("[chat error:"):
                # Soft cap (2026-09-16): an iteration-ceiling trip
                # asks instead of failing. Keep runs a continuation
                # turn in the SAME session (resume note —
                # history intact, no restart) and the turn proceeds
                # below as if the first turn had succeeded; stop
                # keeps today's failure path.
                ceiling_verdict = await self._ceiling_hold(
                    delegation_id=delegation.delegation_id,
                    trace=trace,
                    error_text=first_turn_text,
                )
                if ceiling_verdict == "keep":
                    resume_note = read_resume_note(trace)
                    iterations = resume_note.get("iterations")
                    summary = (
                        f"after {iterations} iterations "
                        f"({resume_note.get('toolCalls')} tool calls)"
                        if isinstance(iterations, int)
                        else "at the iteration ceiling"
                    )
                    first_turn_text = await self._run_orchestrator_turn(
                        specialist=specialist,
                        delegation=delegation,
                        worktree_path=workspace_path,
                        project_dir=project_dir,
                        message=(
                            f"[sweave: caller_delegation_id={delegation.delegation_id}]\n\n"
                            "[sweave: continuation — the previous turn "
                            f"hit the iteration ceiling {summary} and "
                            "the human chose to keep going. The full "
                            "session history is intact: continue the "
                            "work from where it stands, do not restart "
                            "completed steps.]"
                        ),
                        trace=trace,
                        model_str=model_str,
                        session_id_getter=_get_orch_id,
                        session_id_setter=_set_orch_id,
                        on_chunk=_on_chunk,
                        on_reasoning=_on_reasoning,
                        on_tool=_on_tool,
                        on_compaction=_auto_compaction_cb,
                        timeout=turn_scope["timeout"],
                        max_retries=turn_scope["retries"],
                        project_harness=turn_scope["project_harness"],
                        orchestrator_mode=mode,
                    )
                    trace.append(
                        "turn_ceiling_keep_rerun",
                        {"iterations": resume_note.get("iterations")},
                    )
            if first_turn_text.startswith("[chat error:"):
                if delegation.delegation_id in self._cancel_requested:
                    # Stop landed while the turn was failing (the kill
                    # beat the cancel handshake, incident 2026-09-17):
                    # the user stopped, so persist the stopped bubble
                    # instead of the failure. Any failure under an
                    # active cancel is post-stop noise by definition.
                    self._cancel_requested.discard(delegation.delegation_id)
                    stopped = await self._cancel_finalise(
                        session_id=session_id,
                        delegation_id=delegation.delegation_id,
                    )
                    self._cancel_results[delegation.delegation_id] = stopped
                    return stopped
                # First turn hard-failed (timeout, exception, etc.).
                # No synthesis; the error is the assistant reply.
                if _is_stale_session_error(first_turn_text):
                    # Silence-class failure: the stall kill already ran
                    # inside the runtime — verify it here for the
                    # timeout path (whose task.cancel carries no abort)
                    # and KEEP the binding. No-rotation invariant: retry
                    # continues the same session.
                    try:
                        kill_outcome = await self._kill_parent_turn(
                            session_id, delegation.delegation_id
                        )
                    except Exception:  # noqa: BLE001
                        kill_outcome = "abort_failed:unverified"
                    trace.append(
                        "stall_killed",
                        {
                            "delegation_id": delegation.delegation_id,
                            "kill": kill_outcome,
                        },
                    )
                # Hygiene B6: persist the buffered round-0 partials
                # BEFORE the error bubble. A hard-failing first turn
                # with zero deferrals used to discard streamed text /
                # thinking / tool rows (the childless narration-loss
                # shape) — refresh showed a bare error with no record
                # of what ran before the stall. The partial persists
                # as a NON-final round-0 message (same shape as the
                # children path below); the error stays the final
                # bubble. Empty buffers change nothing.
                await coalescer.flush()
                await thinking_coalescer.flush()
                _partial_entry = self._active_turns.get(session_id)
                _partial_text = (
                    _partial_entry.stream_text or ""
                    if _partial_entry is not None
                    else ""
                )
                _partial_thinking = "".join(
                    t for kind, t in segments if kind == "reasoning"
                )
                _partial_has_tools = any(
                    kind == "tool" for kind, _ in segments
                )
                if _partial_text or _partial_thinking or _partial_has_tools:
                    await self._persist_round_message(
                        session=session,
                        session_id=session_id,
                        delegation_id=delegation.delegation_id,
                        round=0,
                        text=_partial_text,
                        thinking_text=_partial_thinking or None,
                        segments=[
                            {"kind": "tool", "callID": t}
                            if kind == "tool"
                            else {"kind": kind, "text": t}
                            for kind, t in segments
                        ] if _partial_thinking or _partial_has_tools else None,
                        tools=_round_tools() or None,
                    )
                    try:
                        trace.append(
                            "round_partial_persisted",
                            {"delegation_id": delegation.delegation_id},
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "ChatLoop: round_partial_persisted trace append failed for %s",
                            delegation.delegation_id,
                        )
                    # Mirror the children path: the buffers are spent.
                    # _finish() below recomputes thinking/segments/tools
                    # from these same live structures — without clearing,
                    # every row would render twice (once on the partial,
                    # once on the final error bubble).
                    del segments[:]
                    tools_by_call.clear()
                    tools_order.clear()
                    _live_entry = self._active_turns.get(session_id)
                    if _live_entry is not None:
                        _live_entry.stream_text = ""
                        _live_entry.thinking_text = ""
                        _live_entry.tools = []
                return await _finish(
                    delegation_id=delegation.delegation_id,
                    error_text=first_turn_text,
                )
            # 5) Blocking-question gate (M1.11). ask_human returns
            # immediately at the MCP layer, but the chat turn stays
            # open (no assistant persisted) until the human answers
            # or explicitly skips. No deadline by user ruling.
            escalation_note: str | None = None
            # A notice this turn sent itself has no reader, so nothing would
            # ever resolve it. Its text is in the reply: clear it, don't hold.
            await self._mark_child_notices_seen([delegation], trace)
            # Question flag on the turn registry BEFORE waiting: a
            # refresh during a blocking question must show that the
            # turn is asking the human, not "waiting for the model".
            if await self._peek_escalation(delegation.delegation_id):
                self._set_question_flag(session_id, True)
            esc_rec = await self._wait_for_escalation(delegation.delegation_id)
            if self._active_turns.get(session_id) is not None:
                self._set_question_flag(session_id, False)
            if esc_rec is not None and esc_rec.get("status") in {
                "answered",
                "skipped",
                "timeout",
            }:
                trace.append(
                    "escalation_resolved",
                    {
                        "delegation_id": delegation.delegation_id,
                        "status": esc_rec.get("status"),
                        "kind": esc_rec.get("kind", "question"),
                    },
                )
                if bool((esc_rec.get("metadata") or {}).get("ceiling")):
                    # Ceiling Q&A is turn management, not user
                    # content: traced above, never synthesized (the
                    # continuation turn already carries the handoff).
                    # Without this the answered hold would force a
                    # spurious synthesis turn on childless turns.
                    pass
                else:
                    escalation_note = self._escalation_note(esc_rec)

            # 6) Scan for children the orchestrator spawned via defer
            # (a handoff is a link to another session, never a child: it
            # owes this turn no wait, no synthesis round and no note).
            # Concurrent tools Step 2: a child whose result was already
            # delivered to its parent IN-TURN (the ``joined`` endpoint's
            # receipt) is not a child for THIS turn's flow at all — the
            # narrated defer + in-turn delivery IS the synthesis. Such a
            # turn behaves exactly like a no-child turn (fast path; the
            # narrated round persists via _finish's own persistence).
            children = [
                r for r in store.list()
                if r.parent_task_id == delegation.delegation_id
                and r.kind != HANDOFF_KIND
                and not was_delivered_in_turn(r)
            ]
            if children:
                # Transparency (2026-09-11): one persisted assistant
                # message per orchestrator round. The first-turn reply
                # lands NOW, before the (possibly long) child wait +
                # synthesis — a failed synthesis can no longer erase
                # it, and sequential deferral rounds keep their
                # narration instead of collapsing to the final step.
                # Flush both coalescers first so the buffered round-0
                # deltas attribute to round 0, not to whatever round
                # is live at the next timer tick.
                await coalescer.flush()
                await thinking_coalescer.flush()
                round_thinking = "".join(
                    t for kind, t in segments if kind == "reasoning"
                )
                round_has_tools = any(kind == "tool" for kind, _ in segments)
                await self._persist_round_message(
                    session=session,
                    session_id=session_id,
                    delegation_id=delegation.delegation_id,
                    round=0,
                    text=first_turn_text,
                    thinking_text=round_thinking or None,
                    segments=[
                        {"kind": "tool", "callID": t}
                        if kind == "tool"
                        else {"kind": kind, "text": t}
                        for kind, t in segments
                    ] if round_thinking or round_has_tools else None,
                    tools=_round_tools() or None,
                )
                del segments[:]
                tools_by_call.clear()
                tools_order.clear()
                round_box["round"] = 1
                entry = self._active_turns.get(session_id)
                if entry is not None:
                    entry.round = 1
                    entry.stream_text = ""
                    entry.thinking_text = ""
                    entry.tools = []
            if not children and escalation_note is None:
                # Fast path: no deferrals and no blocking question --
                # the first turn's reply is the final answer.
                return await _finish(
                    delegation_id=delegation.delegation_id,
                    assistant_text=first_turn_text,
                )

            # 7) Children and/or blocking question: wait for children,
            # then run a synthesis turn carrying both. Child waits
            # stay bounded by turn_timeout; the question wait above
            # is unbounded (M1.11). M2.1: the wait joins only
            # blocking children; the trace carries the
            # wait_set_scoped audit event naming the skipped set.
            children = await self._wait_for_children(
                store,
                delegation.delegation_id,
                trace,
                timeout=turn_scope["timeout"],
            )
            # M2.1 follow-up §A step 3 (backend half): empty join set
            # with still-running fire-and-forget children. The
            # synthesis turn would otherwise see an empty result set
            # that reads as a stall, so a server-built skip note
            # names the running children + the settle-time delivery
            # contract (the wait_set_scoped event above is the audit
            # record; this is the orchestrator-facing half).
            skip_note: str | None = None
            delivered_note: str | None = None
            if not children:
                from sweave.chat.synthesis import fire_and_forget_skip_note

                skipped = [
                    r for r in store.list()
                    if r.parent_task_id == delegation.delegation_id
                    and r.kind != HANDOFF_KIND
                    and not in_join_set(r)
                ]
                skip_note = fire_and_forget_skip_note(skipped)
                if skip_note is not None:
                    try:
                        trace.append(
                            "handoff_note",
                            {
                                "parent": delegation.delegation_id,
                                "running": len([
                                    r for r in skipped
                                    if r.status in {"queued", "running"}
                                ]),
                            },
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "ChatLoop: handoff_note trace append failed for %s",
                            delegation.delegation_id,
                        )
                # Concurrent tools Step 3 (the reviewer's follow-up):
                # a child marked delivered AFTER the round-0 scan but
                # BEFORE the wait settled leaves `children` empty —
                # the synthesis would read an empty Child Results
                # section as a stall. Name the delivered-in-turn
                # children so the orchestrator synthesises from the
                # tool results it already received this turn. The
                # /joined endpoint is the one writer of the receipt;
                # this note is a consumer of it.
                from sweave.chat.synthesis import delivered_in_turn_note

                delivered = [
                    r for r in store.list()
                    if r.parent_task_id == delegation.delegation_id
                    and r.kind != HANDOFF_KIND
                    and was_delivered_in_turn(r)
                ]
                delivered_note = delivered_in_turn_note(delivered)
                if delivered_note is not None:
                    try:
                        trace.append(
                            "delivered_in_turn_note",
                            {
                                "parent": delegation.delegation_id,
                                "children": [r.delegation_id for r in delivered],
                            },
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "ChatLoop: delivered_in_turn_note trace append"
                            " failed for %s",
                            delegation.delegation_id,
                        )
            # Re-compose the prompt for the synthesis turn; the
            # synthesis section is now populated from the children's
            # results, the "what's new" anchors haven't moved yet
            # (we set them after the synthesis turn).
            composed_synth = await self._compose_prompt(
                session=session,
                user_content=user_content,
                project_dir=workspace_path,
                children=children,
            )
            # M1.11: append resolved Q&A + child escalation notices
            # to the synthesis body (server-built, not LLM-composed).
            extra_sections: list[str] = []
            if escalation_note is not None:
                extra_sections.append(escalation_note)
            if skip_note is not None:
                extra_sections.append(skip_note)
            if delivered_note is not None:
                extra_sections.append(delivered_note)
            if self.escalation_store is not None and children:
                for child in children:
                    try:
                        child_esc = await self.escalation_store.get(
                            delegation_id=child.delegation_id
                        )
                    except Exception:  # noqa: BLE001
                        child_esc = None
                    extra_sections.extend(
                        child_escalation_lines(child.agent, child_esc)
                    )
            synthesis_body = composed_synth.to_body()
            # Hygiene B6: partial-join honesty. The wait above returns
            # whatever is terminal at the deadline — name the unsettled
            # remainder server-side so synthesis (and the user) never
            # mistakes partial coverage for complete. The
            # child_wait_timeout trace event is the audit record.
            unsettled = [
                c for c in children if not is_join_settled(c.status)
            ]
            if unsettled:
                names = ", ".join(
                    f"{c.agent} ({c.delegation_id}, {c.status})" for c in unsettled
                )
                extra_sections.append(
                    f"Join coverage PARTIAL: {len(children) - len(unsettled)} of "
                    f"{len(children)} joined children settled at the wait "
                    f"timeout; unsettled: {names}. Synthesize from settled "
                    f"results only; do not present the missing children "
                    f"as complete."
                )
            if extra_sections:
                # 2026-10-02 security pass: provenance-accurate
                # heading — questions below are child-authored, only
                # the answers are human. The old "Human Q&A" heading
                # made agent text read as human instruction.
                synthesis_body += (
                    "\n\nEscalations and Q&A (questions authored by "
                    "child agents; answers supplied by the human):\n"
                    + "\n".join(f"- {s}" for s in extra_sections)
                )
            synthesis_message = (
                f"[sweave: caller_delegation_id={delegation.delegation_id}]\n\n"
                + orchestrator_mode_notice(
                    mode,
                    worktree_path=str(workspace_path),
                    branch=session.direct_branch,
                )
                + "\n\n"
                + synthesis_body
            )
            synthesis_turn_text = await self._run_orchestrator_turn(
                specialist=specialist,
                delegation=delegation,
                worktree_path=workspace_path,
                project_dir=project_dir,
                message=synthesis_message,
                trace=trace,
                model_str=model_str,
                session_id_getter=_get_orch_id,
                session_id_setter=_set_orch_id,
                on_chunk=_on_chunk,
                on_reasoning=_on_reasoning,
                on_tool=_on_tool,
                on_compaction=_auto_compaction_cb,
                timeout=turn_scope["timeout"],
                max_retries=turn_scope["retries"],
                project_harness=turn_scope["project_harness"],
                orchestrator_mode=mode,
            )
            if synthesis_turn_text.startswith("[chat error:"):
                # Soft cap (2026-09-16): same keep/stop conversion
                # as the first turn — keep re-runs the synthesis in
                # the same session, then falls through below.
                ceiling_verdict = await self._ceiling_hold(
                    delegation_id=delegation.delegation_id,
                    trace=trace,
                    error_text=synthesis_turn_text,
                )
                if ceiling_verdict == "keep":
                    synthesis_turn_text = await self._run_orchestrator_turn(
                        specialist=specialist,
                        delegation=delegation,
                        worktree_path=workspace_path,
                        project_dir=project_dir,
                        message=synthesis_message,
                        trace=trace,
                        model_str=model_str,
                        session_id_getter=_get_orch_id,
                        session_id_setter=_set_orch_id,
                        on_chunk=_on_chunk,
                        on_reasoning=_on_reasoning,
                        on_tool=_on_tool,
                        on_compaction=_auto_compaction_cb,
                        timeout=turn_scope["timeout"],
                        max_retries=turn_scope["retries"],
                        project_harness=turn_scope["project_harness"],
                        orchestrator_mode=mode,
                    )
                    trace.append("turn_ceiling_keep_rerun", {})
            if synthesis_turn_text.startswith("[chat error:"):
                if delegation.delegation_id in self._cancel_requested:
                    # Same Stop-race routing as the first turn above.
                    self._cancel_requested.discard(delegation.delegation_id)
                    stopped = await self._cancel_finalise(
                        session_id=session_id,
                        delegation_id=delegation.delegation_id,
                    )
                    self._cancel_results[delegation.delegation_id] = stopped
                    return stopped
                # Synthesis turn hard-failed. Return the explicit
                # error; the children are still visible via the
                # Children tab, so the user can pick up the
                # conversation. The round-0 message is already
                # persisted above, so unlike before, the failure no
                # longer erases the turn's narration.
                return await _finish(
                    delegation_id=delegation.delegation_id,
                    error_text=synthesis_turn_text,
                    round=1,
                )

            # Mailbox rule: the synthesis body incorporated every
            # pending child notice, so the orchestrator has consumed
            # its mail — resolve those records as seen (questions and
            # permission asks are never touched).
            await self._mark_child_notices_seen(children, trace)

            return await _finish(
                delegation_id=delegation.delegation_id,
                assistant_text=synthesis_turn_text,
                round=1,
            )

    async def _mark_child_notices_seen(
        self, children: list, trace: Any
    ) -> list[str]:
        """Resolve the orchestrator's consumed mail (mailbox rule).

        After a SUCCESSFUL synthesis turn, every child record that is
        still a pending specialist notice (kind ``escalation``,
        audience ``orchestrator``) resolves as ``seen``: the synthesis
        body already incorporated the notice text, so no human ack was
        ever its audience. Question/permission records are never
        touched (human decisions), nor are already-resolved records.
        Failed synthesis never reaches here — the notices stay pending
        for the human fallback. Returns the marked delegation ids.
        Never raises.
        """
        seen: list[str] = []
        store = self.escalation_store
        if store is None:
            return seen
        mark = getattr(store, "mark_seen", None)
        if mark is None:
            return seen
        for child in children or []:
            child_id = getattr(child, "delegation_id", None)
            if not child_id:
                continue
            try:
                rec = await store.get(delegation_id=child_id)
            except Exception:  # noqa: BLE001
                continue
            if (
                rec is None
                or rec.get("status") != "pending"
                or rec.get("kind") != "escalation"
                or rec.get("audience") != "orchestrator"
            ):
                continue
            try:
                result = mark(delegation_id=child_id)
                if hasattr(result, "__await__"):
                    await result
                seen.append(child_id)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "ChatLoop: mark_seen failed for %s", child_id
                )
        if seen and trace is not None:
            try:
                trace.append(
                    "escalation_auto_seen",
                    {"delegation_ids": seen},
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "ChatLoop: escalation_auto_seen trace append failed"
                )
        return seen

    async def _run_orchestrator_turn(
        self,
        *,
        specialist: Specialist,
        delegation: Delegation,
        worktree_path: Path,
        project_dir: Path | None = None,
        message: str,
        trace: Any,
        model_str: str | None,
        session_id_getter: Any,
        session_id_setter: Any,
        # M1.8: optional streaming callback. The chat loop wraps
        # this in a ChatDeltaCoalescer so the WS publishes
        # coalesced chat.delta events. None = no streaming (the
        # pre-M1.8 path: full text arrives on message.added).
        on_chunk: Callable[[str], Any] | None = None,
        # Thinking capture: mirrors on_chunk for reasoning parts.
        # The chat loop wraps this in a second coalescer emitting
        # chat.thinking events; the full text is persisted on the
        # assistant message metadata (see _finalise_turn).
        on_reasoning: Callable[[str], Any] | None = None,
        # Tool transparency: one normalized event per tool transition;
        # the loop forwards these as chat.tool WS events + persists
        # them on the assistant message metadata (see _finalise_turn).
        on_tool: Callable[[dict[str, Any]], Any] | None = None,
        # Visible compaction (slash-commands Task 3): mirrors on_tool
        # for the phased `compaction` SSE — an AUTOMATIC compaction
        # inside this turn (the engine's own threshold trigger; a
        # manual /compact never goes through here). Forwarded to the
        # runtime verbatim.
        on_compaction: Callable[[dict[str, Any]], Any] | None = None,
        # Per-turn scope (two-file config ruling): timeout bound,
        # retry budget, and project harness tier for THIS turn's
        # project. None = the loop singletons (legacy/tests).
        timeout: float | None = None,
        max_retries: int | None = None,
        project_harness: str | None = None,
        orchestrator_mode: str = "orchestrate",
    ) -> str:
        """Run one orchestrator turn via SpecialistRuntime.

        Returns the agent's text output, or an error string of the
        form ``[chat error: ...]`` on timeout/exception. The caller
        decides whether the result is a real reply or a failure
        based on this prefix.
        """
        from sweave.runtime.specialist_store import ModelRef, parse_model_ref

        model_ref: ModelRef | None = None
        if model_str:
            model_ref = parse_model_ref(model_str)
        # Step 4: engine-turn context for the permission map. The
        # chat turn runs in the project dir or its Direct session
        # workspace; user roots come from the project record (fail-safe
        # None when unresolvable).
        permission_roots = None
        try:
            proj = (
                self.project_manager.get_project(delegation.project_name)
                if delegation.project_name
                else None
            )
            if proj is not None:
                permission_roots = list(proj.permission_roots or [])
        except Exception:  # noqa: BLE001
            permission_roots = None
        turn_timeout = float(timeout) if timeout else float(self.turn_timeout)
        turn_retries = self.turn_retries if max_retries is None else max_retries

        async def _persist_session_binding(sid: str) -> None:
            # Stop-button fix (incident 2026-09-17): same bind-time
            # persist as the JobRunner path — _kill_parent_turn
            # reads the chat record mid-run.
            try:
                binding_dir = (
                    self.project_dir_resolver(delegation.project_name)
                    if delegation.project_name
                    else None
                ) or Path.home() / ".sweave"
                bound_store = await self.delegation_stores.for_project(binding_dir)
                await bound_store.update(
                    delegation.delegation_id,
                    engine_session_id=sid,
                )
            except Exception as _bind_err:  # noqa: BLE001 — best-effort
                # Hygiene B6: trace the failure (same
                # session_bind_failed vocabulary as the runtime and
                # runner sites) — a silent drop here is the next
                # Stop-button incident.
                try:
                    trace.append(
                        "session_bind_failed",
                        {
                            "error": (
                                f"{type(_bind_err).__name__}: {_bind_err}"
                            ),
                            "delegation_id": delegation.delegation_id,
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass

        inner = self.runtime.run(
            specialist=specialist,
            delegation=delegation,
            worktree_path=worktree_path,
            message=message,
            trace=trace,
            model_ref=model_ref,
            session_id_getter=session_id_getter,
            session_id_setter=session_id_setter,
            on_chunk=on_chunk,
            on_reasoning=on_reasoning,
            on_tool=on_tool,
            on_compaction=on_compaction,
            project_dir=project_dir or worktree_path,
            permission_roots=permission_roots,
            orchestrator_mode=orchestrator_mode,
            max_retries=turn_retries,
            project_harness_default=project_harness,
            # One clock owner (supervisor step 1, chat path): the
            # loop's own wait budget rides down too — same nested
            # clocks as the runner path (incident f774d84b).
            turn_timeout=turn_timeout,
            # Bind-time session persist (Stop fix).
            on_session_bound=_persist_session_binding,
        )
        task = asyncio.ensure_future(inner)
        remaining = turn_timeout
        try:
            # M1.12: the turn timer SUSPENDS while a human question
            # for this turn is unresolved (user ruling 2026-09-10:
            # no-timeout questions; timers suspended). The shielded
            # task keeps running across re-arms; on a real timeout
            # (no pending question) we cancel with the old contract.
            while True:
                try:
                    return await asyncio.wait_for(
                        asyncio.shield(task), timeout=remaining
                    )
                except TimeoutError:
                    # Corpse guard (supervisor step 1, incident
                    # f774d84b — same nested clocks on the chat path):
                    # collect a finished task instead of cancelling
                    # it as timed out.
                    if task.done():
                        try:
                            return task.result()
                        except BaseException:
                            raise
                    pending_q, pending_q_err = await self._pending_human_question(
                        delegation.delegation_id
                    )
                    if pending_q is None:
                        if pending_q_err is not None:
                            # The store was unreadable at the timeout
                            # instant: we cannot know whether a human
                            # question was pending. Kill bounded (the
                            # fuse must still win over unknown), but
                            # attribute it honestly — a plain timeout
                            # here used to masquerade as "no question".
                            try:
                                trace.append(
                                    "escalation_store_unreadable",
                                    {
                                        "delegation_id": delegation.delegation_id,
                                        "error": (
                                            f"{type(pending_q_err).__name__}: "
                                            f"{pending_q_err}"
                                        ),
                                    },
                                )
                            except Exception:  # noqa: BLE001
                                logger.warning(
                                    "ChatLoop: escalation_store_unreadable trace "
                                    "append failed for %s",
                                    delegation.delegation_id,
                                )
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                        return (
                            f"[chat error: orchestrator turn exceeded "
                            f"{turn_timeout:.0f}s timeout]"
                        )
                    # Permission question outstanding: re-arm with the
                    # FULL budget (the countdown suspends, not shrinks)
                    # and hold until answered; then the post-answer
                    # stretch gets a fresh full budget.
                    trace.append(
                        "turn_timer_suspended",
                        {
                            "delegation_id": delegation.delegation_id,
                            "kind": pending_q.get("kind", "permission"),
                        },
                    )
                    remaining = turn_timeout
        except asyncio.CancelledError:
            # The turn task is being cancelled (user Stop, server
            # shutdown): the shield above protected the inner runtime
            # task from the outer cancel, so cancel it explicitly —
            # otherwise the provider stream leaks orphaned. The
            # caller's CancelledError branch (crash vs user-cancel
            # finalise) still owns the record + bubble.
            if not task.done():
                task.cancel()
            raise
        except Exception as e:  # noqa: BLE001
            return f"[chat error: {type(e).__name__}: {e}]"

    async def _pending_human_question(
        self, delegation_id: str
    ) -> tuple[dict | None, BaseException | None]:
        """The delegation's pending escalation (kind question or
        permission), or (None, error?) — used by the turn-timer
        suspension. Hygiene B6: a store error is returned distinctly
        (not conflated with "no question") so the timeout path can
        attribute the kill honestly instead of timing out a turn
        that was correctly awaiting the human."""
        store = self.escalation_store
        if store is None:
            return None, None
        from sweave.runtime.escalation import read_record_resilient

        rec, err = await read_record_resilient(store, delegation_id)
        if rec is None or rec.get("status") != "pending":
            return None, err
        kind = str(rec.get("kind", "question"))
        # "spend": the run's keep/stop question at its spending limit
        # (spend limits) — the turn waits on the human like any ask.
        if kind in ("permission", "question", "spend"):
            return rec, None
        return None, None

    async def _persist_round_message(
        self,
        *,
        session: Any,
        session_id: str,
        delegation_id: str,
        round: int,
        text: str,
        thinking_text: str | None = None,
        segments: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Persist one intermediate round's assistant message.

        Unlike :meth:`_finalise_turn` this touches nothing else: no
        delegation status change, no delegation output rewrite, no
        turn close. The round carries ``turn_round`` + ``turn_final:
        False`` metadata so the UI renders it collapsible and the
        streaming runtime scopes bubbles per round. ``segments`` is
        the arrival-ordered text/reasoning log for interleave
        fidelity; ``thinking`` stays as the joined back-compat copy.
        ``tools`` is the round's compact tool rows (chat
        transparency); omitted when empty.
        """
        metadata: dict[str, Any] = {
            "delegation_id": delegation_id,
            "turn_round": round,
            "turn_final": False,
        }
        if thinking_text:
            metadata["thinking"] = thinking_text
        if segments:
            metadata["segments"] = segments
        if tools:
            metadata["tools"] = tools
        msg = self.project_manager.append_message(
            session.id,
            role="assistant",
            content=text,
            agent="orchestrator",
            metadata=metadata,
        )
        await self._emit(
            "message.added",
            {"session_id": session_id, "message": msg.to_dict()},
        )
        return msg.to_dict()

    async def _finalise_turn(
        self,
        *,
        session: Any,
        session_id: str,
        user_msg: Any,
        delegation_id: str,
        assistant_text: str | None = None,
        error_text: str | None = None,
        thinking_text: str | None = None,
        segments: list[dict[str, Any]] | None = None,
        tools: list[dict[str, Any]] | None = None,
        round: int = 0,
        turn_final: bool = True,
    ) -> dict[str, Any]:
        """Persist the final assistant message and mark the chat
        delegation ``done`` (auto-done per the M1.7 ruling).

        ``round`` / ``turn_final`` (multi-message turns, 2026-09-11):
        the synthesis result lands as round 1 / final; every other
        call site keeps the fast-path shape (round 0, final).
        ``tools`` is the round's compact tool rows (chat
        transparency); omitted when empty. UI-only: the composer
        never reads it, so it cannot leak into the model context."""
        store = await self.delegation_stores.for_project(
            session.project_name
            and self.project_dir_resolver(session.project_name)
            or Path.home() / ".sweave"
        )
        final_status = "failed" if error_text else "done"
        # M1.7 step 3: chat turns auto-``done`` on success. The
        # ``review`` state is reserved for implementation
        # delegations (M1.4+M1.5 ruling). Implementation children
        # of a chat turn still stop at ``review`` independently.
        await store.update(
            delegation_id,
            status=final_status,
            completed_at=datetime.now(),
            output=assistant_text or "",
            error=error_text,
        )
        # The third direct-settle path (with _crash_finalise and the
        # Stop backstop): a chat turn never goes through
        # JobRunner._transition, so its chain release must be explicit
        # here — without it every normally-completed turn left its
        # chain resident in the DelegationManager for the life of the
        # process (2026-10-06 audit).
        self._release_chat_chain(delegation_id, store)
        if turn_final:
            await self._consume_handoff_reports(session_id, success=final_status == "done")
            await self._consume_review_verdicts(session_id, success=final_status == "done")
            await self._refresh_handoff_cost(session_id)
        await self._emit(
            "delegation.status_changed",
            {
                "delegation_id": delegation_id,
                "status": final_status,
                "kind": "chat",
                "session_id": session_id,
            },
        )
        assistant_content = error_text or (assistant_text or "")
        # Thinking capture: the accumulated reasoning text rides
        # on the assistant message metadata (omitted when empty)
        # so reloads + the detail view keep it. The live
        # chat.thinking deltas already painted the Thinking block;
        # this is the durable copy with the same content.
        # ``segments`` is the arrival-ordered text/reasoning log
        # (interleave fidelity: think, act, think, answer renders in
        # that order); ``thinking`` stays as the joined back-compat
        # copy for older readers.
        metadata: dict[str, Any] = {
            "delegation_id": delegation_id,
            "turn_round": round,
            "turn_final": turn_final,
        }
        if thinking_text:
            metadata["thinking"] = thinking_text
        if segments:
            metadata["segments"] = segments
        if tools:
            metadata["tools"] = tools
        assistant_msg = self.project_manager.append_message(
            session.id,
            role="assistant",
            content=assistant_content,
            agent="orchestrator",
            # M1.8: tag the assistant message with the chat
            # delegation's id so the UI can match it against
            # the streaming bubble (keyed by the same id). The
            # message.added event replaces the partial; the
            # delegation_id is the join key.
            metadata=metadata,
        )
        await self._emit(
            "message.added",
            {
                "session_id": session_id,
                "message": assistant_msg.to_dict(),
            },
        )
        return assistant_msg.to_dict()
