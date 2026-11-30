"""In-process asyncio job runner for delegations.

The :class:`JobRunner` is the queue. There is no broker: each call to
:meth:`submit` creates a :class:`~sweave.runtime.delegation_store.Delegation`
record (the durable artefact), then schedules the actual delegation on the
event loop. Multiple delegations can be in flight at once; the runner
doesn't enforce a specialist pool (that's M1.3's job).

M1.1 step 2: the runner no longer holds a single ``DelegationStore``; it
holds a :class:`PerProjectDelegationStores` registry. Each delegation
is written to the store for its project (resolved via the injected
``project_dir_resolver`` callable). The runner doesn't import the
``ProjectManager`` directly — that's the AppState's job — so the
dependency stays one-way (runner → state).

What the runner does:

* holds the delegation record lifecycle (queued → running → review → done/failed)
* writes every transition to the per-delegation :class:`TraceLog`
* publishes a ``delegation.status_changed`` event on the :class:`WSEventBus`
* returns the ``delegation_id`` synchronously so HTTP handlers can answer
  ``POST /api/v2/tasks`` immediately

What the runner does **not** do (deferred to later milestones):

* lifecycle completion detection from the harness (M1.4)
* per-specialist active-task tracking (M1.3)
* deferral depth / specialist-busy / chain budget (M1.6)
* streaming output (M1.8)
* cost budgets (M1.5/6)
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sweave.runtime.delegation_store import (
    CANCELLED_BY_USER_ERROR,
    Delegation,
    Estimate,
    PerProjectDelegationStores,
    ceiling_question_text,
    in_join_set,
    is_ceiling_trip_error,
    is_join_settled,
    read_resume_note,
)
from sweave.runtime.handoff_types import HANDOFF_KIND
from sweave.runtime.review_bundle import (
    build_review_bundle,
    head_commit,
    write_bundle_artifact,
)
from sweave.runtime.trace_log import TraceLog
from sweave.stats.run_watch import shorten_command
from sweave.timestamps import parse_stamp, stamp
from sweave.workspace.snapshots import WorktreeSnapshotStore

if TYPE_CHECKING:
    from sweave.runtime.delegation_manager import DelegationManager
    from sweave.runtime.specialist_runtime import SpecialistRuntime
    from sweave.runtime.specialist_store import Specialist
    from sweave.tools import DelegateTaskTool
    from sweave.web.events import WSEventBus

logger = logging.getLogger(__name__)


#: Reviewer-role hint attached to every review-request (M2.1). The
#: orchestrator resolves the request explicitly via
#: ``defer(target=reviewer)``; the constant names the role the
#: reviewer pool is known by (M2.3 may refine this per project).
REVIEWER_HINT = "reviewer"


def build_review_request(delegation: Delegation) -> dict[str, Any]:
    """Build the M2.1 review-request record for a finished delegation.

    Pure function (producer seam, tested directly): reviewer hint is
    the ``reviewer`` role; the diff pointer comes from the
    delegation's own ``worktree_path``/``branch``/``pr_url``; the
    specialist's self-rated confidence rides along when it reported
    one. No verdict payload (ruling 4 — M2.2 owns the contract +
    conformance check). No ``manifest_summary`` (v17): it copied
    ``manifest.intent``, which held the delegator's reason; the review
    brief reads ``task`` / ``output`` / ``reason`` off the record.
    """
    manifest = delegation.manifest
    manifest = manifest if isinstance(manifest, dict) else {}
    return {
        "reviewer_hint": REVIEWER_HINT,
        "diff_ref": {
            "worktree_path": delegation.worktree_path,
            "branch": delegation.branch,
            "pr_url": delegation.pr_url,
        },
        "confidence": manifest.get("confidence"),
        "requested_at": stamp(),
    }


#: Detail value returned by :meth:`JobRunner._bounded_turn` when the
#: human stops the turn at the soft-limit question (slice 3,
#: incident 2026-09-11). Callers map it to a ``turn_stopped_by_user``
#: error instead of the ``turn_timeout_exceeded_*`` text.
USER_STOPPED = "user_stopped"

#: Poll cadence (seconds) while awaiting a filed soft-limit verdict
#: on a dead turn (supervisor step 2). Holds are unbounded by
#: ruling (no-timeout questions); cancellation propagates.
SOFT_VERDICT_POLL_SECONDS = 2.0

#: Supervisor step 3: pulse-watch slice. The bound loop waits in
#: slices this long, then evaluates (corpse → holds → fuse →
#: soft → rearm → beacon → pulse/quiet). Short enough to notice
#: death promptly, long enough to never hot-loop (negligible vs
#: model latencies).
SUPERVISOR_SLICE_SECONDS = 60.0

#: Supervisor step 3: quiet window (P4 starting point, 2026-09-15
#: ruling — retunable per role at execution). This many seconds
#: with no trace pulse moves a turn from QUIET-WATCH to
#: VERIFYING (serve probe, then wait-with-progress or trip).
QUIET_WINDOW_SECONDS = 300.0

#: Pulse events: trace evidence a turn is alive (supervisor step 2).
#: Starts/completions both count — a started tool is forward motion
#: even before it lands; doom/identical-call noise still advances
#: the model, so it counts too (stuckness is the iteration layer's
#: job, not the pulse layer's).
PULSE_EVENTS = frozenset({
    "tool.started", "tool.completed", "tool.failed",
    "reasoning", "tokens_used",
})

#: Options on the soft-limit question (existing inline Question card
#: renders them as buttons; free text also maps: keep iff it starts
#: with "keep").
SOFT_LIMIT_OPTIONS = ["Keep waiting", "Stop it"]


def _is_soft_limit_record(rec: dict[str, Any] | None) -> bool:
    """True iff an escalation record is a soft-limit question."""
    if not rec:
        return False
    return bool((rec.get("metadata") or {}).get("soft_limit"))


def _soft_keep_answer(rec: dict[str, Any] | None) -> bool:
    """True iff a resolved soft-limit record says keep waiting."""
    if not rec or rec.get("status") != "answered":
        return False
    return str(rec.get("response", "") or "").strip().lower().startswith("keep")


class JobRunner:
    """Owns the delegation lifecycle for one process.

    Construct once in the FastAPI lifespan. The runner is event-loop-bound;
    the underlying ``DelegateTaskTool`` already exposes ``async`` methods,
    so the runner just calls them in background tasks.
    """

    # Runaway fuse per turn (supervisor P3, 2026-09-15 ruling: was
    # 30 min execution bound pre-supervisor). Configurable via
    # ``routing.turn_timeout_s`` (sweave/config/schemas.py); hot-reloaded
    # through the ConfigManager reload callback wired in server.py.
    DEFAULT_TURN_TIMEOUT = 4 * 3600
    DEFAULT_TURN_RETRIES = 3

    # Provider-call retries per engine turn (retries AFTER the first
    # attempt). Mirrors ``routing.turn_retries`` (default 3, 0 disables);
    # hot-reloaded alongside turn_timeout. The per-delegation overlay
    # wins when a project_config_resolver is wired.

    def __init__(
        self,
        delegate_tool: DelegateTaskTool,
        delegation_stores: PerProjectDelegationStores,
        event_bus: WSEventBus | None = None,
        traces_dir: Any = None,
        project_dir_resolver: Callable[[str | None], Path | None] | None = None,
        child_session_adder: Callable[[Any], None] | None = None,
        specialist_runtime: SpecialistRuntime | None = None,
        specialist_factory: Callable[[str, str | None], Specialist | None] | None = None,
        turn_timeout: float | None = None,
        turn_retries: int | None = None,
        specialist_saver: Callable[[Specialist, str | None], None] | None = None,
        delegation_manager: DelegationManager | None = None,
        # Step 4: resolves a project name to its human-declared
        # permission roots (for the engine-turn permission map).
        # The AppState supplies a closure over the ProjectManager,
        # mirroring project_dir_resolver. None = engine turns render
        # the map without user roots (fail-safe: ask, never allow).
        permission_roots_resolver: Callable[[str | None], Any | None] | None = None,
        # Two-file config ruling: resolves a project name to its
        # EFFECTIVE config (global + project overlay file). Drives the
        # per-delegation turn budget + project harness tier below.
        # None = global singletons (legacy/tests).
        project_config_resolver: Callable[[str | None], Any | None] | None = None,
        # Worktree isolation (DESIGN principle #2): resolves a project
        # name to its worktree-base override (or None). The effective
        # base is the override when absolute, the override anchored at
        # the project dir when relative, else {project}/.worktrees.
        # The AppState supplies a closure over the ProjectManager +
        # global config. None = every project uses .worktrees.
        worktree_base_resolver: Callable[[str | None], str | None] | None = None,
        # Test seam for worktree lifecycle: (base, git_dir) ->
        # manager with async_create_worktree / async_remove_worktree.
        # None = the real WorktreeManager (git CLI).
        worktree_manager_factory: Callable[[str, Path], Any] | None = None,
        # (session_id, specialist_name) -> (getter, setter) for a
        # SPECIALIST's durable engine session, backed by
        # Session.specialist_sessions[name] (the owner, same unit as
        # orchestrator_session_id). The AppState supplies a closure
        # over the ProjectManager; the runner owns only the
        # delegation->Session resolution, because that needs the
        # DelegationStore. None = no specialist session is ever reused
        # (every delegation gets a fresh conversation), which is the
        # safe direction: a wrong resume hands an agent another
        # project's transcript (incident 2026-09-27, delegation
        # 79031df02e7b).
        session_bindings: Callable[
            [str, str],
            tuple[Callable[[], str | None], Callable[[str], None]] | None,
        ]
        | None = None,
        # Change-log Step 3b.1: project name -> the project's change-log
        # dir (``ProjectManager.change_log_dir``, the one owner of that
        # path). A child worktree's boundaries are written there beside the
        # copy store. None = no change-log rows for children, never a guess
        # at a home-anchored path (a test runner would write the user's).
        change_log_dir_resolver: Callable[[str], Path] | None = None,
    ) -> None:
        self.delegate_tool = delegate_tool
        self.stores = delegation_stores
        self.event_bus = event_bus
        self.traces_dir = traces_dir  # Path or None (defaults to ~/.sweave/traces)
        # Resolves a project name (or None) to a filesystem path. The
        # AppState supplies a closure over the ProjectManager. When the
        # resolver returns None (e.g. unknown project), the delegation
        # is recorded in the "global" project — a per-process store
        # rooted at ~/.sweave — so it is never lost, just un-scoped.
        self.project_dir_resolver = project_dir_resolver
        # M1.1 step 4: UI v1 compat bridge. On every delegation submit
        # we add a ChildSession entry to the parent session so the
        # Children tab keeps rendering. The AppState itself supplies a
        # closure that knows about Session + project_manager; the
        # runner stays domain-agnostic.
        self.child_session_adder = child_session_adder
        # Called with (delegation, store) each time a delegation enters
        # ``review``. The ChatLoop owns what that means (its review
        # backstop for children whose chat turn already ended); the
        # server wires it after both exist. Best-effort: a raising hook
        # never fails the transition.
        self.review_entered: Callable[[Delegation, Any], Awaitable[None]] | None = None
        # M1.3 step 3: when a SpecialistRuntime is wired in, the runner
        # delegates to it for the actual work (per-specialist
        # ServeRunner, session resume, ModelRef routing, worktree
        # re-injection). When absent, the runner falls back to the
        # legacy ``delegate_tool.execute`` path so existing tests +
        # non-runtime callers keep working.
        self.specialist_runtime = specialist_runtime
        # Resolves an agent name to a Specialist record (M1.2 store,
        # project to global to seed). Signature (agent_name,
        # project_name): the factory MUST resolve against the
        # delegation's own project, never the UI-focused active
        # project (two-file config ruling: task scope, not focus
        # scope). The AppState supplies a closure over the resolver
        # + ProjectManager.
        # When None, the runtime path is bypassed and the legacy
        # delegate_tool path runs.
        self.specialist_factory = specialist_factory
        # M1.3 step 4: per-turn timeout. The agent's streaming response
        # is wrapped in ``asyncio.wait_for(self.turn_timeout, ...)``; on
        # expiry the delegation is marked failed with an explicit
        # error and the serve is recycled on next use. M1.3 step 4.
        self.turn_timeout = turn_timeout if turn_timeout is not None else self.DEFAULT_TURN_TIMEOUT
        # Retry budget (routing.turn_retries): retries AFTER the first
        # provider attempt on engine turns (0 disables). Explicit None
        # keeps the schema default so legacy/tests without a resolver
        # behave like the chat path.
        self.turn_retries = turn_retries if turn_retries is not None else self.DEFAULT_TURN_RETRIES
        # M1.3 step 5: persists the Specialist CONFIG record back to
        # its store after a delegation. The session id it used to carry
        # is gone (it lives on Session.specialist_sessions now); what
        # remains is the record's own ``updated_at`` refresh.
        # Signature: (specialist, project_name) -> None. The AppState
        # supplies a closure over the SpecialistResolver; best-effort
        # (failures logged, never raised).
        self.specialist_saver = specialist_saver
        # (session_id) -> (getter, setter) over
        # Session.specialist_sessions. See __init__.
        self.session_bindings = session_bindings
        # M1.6 step 2: per-process DelegationManager. On settle we call
        # ``record_settled`` to release the per-chain reservations (so
        # the same specialist can be deferred to again once its
        # delegation settles) and (for the root) drop the chain
        # entirely (the chain is over). Best-effort: failures are
        # logged, never raised -- the delegation result stands on its
        # own.
        self.delegation_manager = delegation_manager
        self.permission_roots_resolver = permission_roots_resolver
        self.project_config_resolver = project_config_resolver
        self.worktree_base_resolver = worktree_base_resolver
        self.worktree_manager_factory = worktree_manager_factory
        self.change_log_dir_resolver = change_log_dir_resolver
        # Step 4: transient per-task harness overrides
        # (submit(harness=...) -> _run pops). In-memory only: a
        # restart mid-flight loses the override and the recovered
        # turn resolves via the specialist record (documented, never
        # persisted — no Delegation schema change).
        self._harness_overrides: dict[str, str] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        # User-cancel ownership (Stop button): ids being cancelled by
        # cancel_subtree. The _run CancelledError branch skips its own
        # transition for these (the subtree pass is the single
        # writer, so the error text + events stay uniform).
        self._user_cancelled: set[str] = set()

    def _fix_base_branch(
        self, delegation: Delegation, store: Any, manager: Any, trace: Any
    ) -> str | None:
        """Branch a fix-round child starts from (fix lineage, 2026-09-18).

        A fix child reworks a reviewed branch; cutting its tree from
        HEAD leaves it blind to the code under review (the review
        branch is unmerged by definition while its record sits in
        ``review``). When the delegation carries ``fix_of``, resolve
        the reviewed record's branch and verify it still exists
        locally. Anything missing/unverifiable falls back to None
        (HEAD behavior) with a ``worktree_base_fallback`` trace —
        lineage never fails a turn. Non-fix delegations always get
        None (fresh work starts at HEAD by design).
        """
        fix_of = getattr(delegation, "fix_of", None)
        if not fix_of:
            return None
        try:
            reviewed = store.get(fix_of)
        except Exception:  # noqa: BLE001
            reviewed = None
        branch = getattr(reviewed, "branch", None) if reviewed is not None else None
        if not branch:
            try:
                trace.append(
                    "worktree_base_fallback",
                    {"fix_of": fix_of, "reason": "reviewed_has_no_branch"},
                )
            except Exception:  # noqa: BLE001
                pass
            return None
        try:
            exists = manager.branch_exists(branch)
        except Exception:  # noqa: BLE001 — doubles without the seam
            exists = True
        if not exists:
            try:
                trace.append(
                    "worktree_base_fallback",
                    {"fix_of": fix_of, "branch": branch, "reason": "branch_gone"},
                )
            except Exception:  # noqa: BLE001
                pass
            return None
        try:
            trace.append(
                "worktree_based_on_review",
                {"fix_of": fix_of, "base": branch},
            )
        except Exception:  # noqa: BLE001
            pass
        return branch

    async def _store_for(self, delegation: Delegation) -> Any:
        """Return the :class:`DelegationStore` for *delegation*'s project."""
        return await self.stores.for_project(self._project_dir_for(delegation))

    def _project_dir_for(self, delegation: Delegation) -> Path:
        """Resolve the project dir for *delegation* (same fallback as
        the store: unknown project pins to the global
        ``~/.sweave`` dir so the record — and the review artifact —
        is never lost)."""
        project_dir: Path | None = None
        if self.project_dir_resolver is not None:
            project_dir = self.project_dir_resolver(delegation.project_name)
        if project_dir is None:
            # No project context (or unknown project name): pin to the
            # global store at ~/.sweave/delegations-global.json so the
            # record is never lost.
            project_dir = Path.home() / ".sweave"
        return project_dir

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def _owning_session_id(self, delegation: Delegation) -> str | None:
        """The chat Session that owns *delegation*'s specialist context.

        Anchored on ``chain_root_id``, which the store pins to the ROOT
        chat delegation at every depth (verified on the one live
        depth-2 chain: ``chain_root_id != parent_task_id`` there, so
        keying on the parent task would answer a different question).
        A root chat delegation carries ``parent_session_id`` directly;
        a task carries none, so the chain root is looked up. Returns
        None when there is no chain to follow (a task submitted
        straight through the API with no parent), which means "no
        owner" -> the caller must not reuse a session.
        """
        if delegation.parent_session_id:
            return delegation.parent_session_id
        root_id = delegation.chain_root_id
        if not root_id or root_id == delegation.delegation_id:
            return None
        try:
            store = await self._store_for(delegation)
            root = store.get(root_id)
        except Exception:  # noqa: BLE001
            return None
        if root is None or root.delegation_id == delegation.delegation_id:
            return None
        return root.parent_session_id or None

    async def _session_binding(
        self, delegation: Delegation, specialist_name: str
    ) -> tuple[Callable[[], str | None], Callable[[str], None]] | None:
        """(getter, setter) for this delegation's specialist session.

        None whenever the owner can't be named — no session_bindings
        wiring, no chain root, an unknown Session, or a binding
        factory that declines. Every one of those means "do not
        resume": a fresh conversation is always correct, a wrong
        resume is not (incident 2026-09-27).
        """
        if self.session_bindings is None:
            return None
        session_id = await self._owning_session_id(delegation)
        if not session_id:
            return None
        try:
            binding = self.session_bindings(session_id, specialist_name)
        except Exception:  # noqa: BLE001
            return None
        if binding is None:
            return None
        getter, setter = binding
        return getter, setter


    def _effective_config_for(self, delegation: Delegation) -> Any | None:
        """Effective config for delegation's own project (two-file
        ruling: global + project overlay), or None when no resolver
        is wired (legacy/tests keep the global singletons)."""
        if self.project_config_resolver is None:
            return None
        try:
            return self.project_config_resolver(delegation.project_name)
        except Exception:  # noqa: BLE001
            logger.warning(
                "JobRunner: project config resolve failed for %s",
                delegation.project_name,
            )
            return None

    def _turn_budget_raw_for(self, delegation: Delegation) -> Any:
        """Raw budget value: the project overlay routing timeout when
        present and positive, else the runner turn_timeout VERBATIM
        (type preserved: legacy pins like 900s and trace payloads must
        never change shape for the non-overlay path)."""
        effective = self._effective_config_for(delegation)
        try:
            if effective is not None:
                value = effective.routing.turn_timeout_s
                if value and float(value) > 0:
                    return value
        except Exception:  # noqa: BLE001
            pass
        return self.turn_timeout

    def _turn_budget_for(self, delegation: Delegation) -> float:
        """Per-delegation turn budget in seconds for the wait math."""
        try:
            return float(
                self._turn_budget_raw_for(delegation)
                or self.DEFAULT_TURN_TIMEOUT
            )
        except Exception:  # noqa: BLE001
            return float(self.DEFAULT_TURN_TIMEOUT)

    def _turn_budget_label_for(self, delegation: Delegation) -> str:
        """Display form for turn_timeout_exceeded_* (900, never 900.0)."""
        raw = self._turn_budget_raw_for(delegation)
        return f"{raw:g}" if isinstance(raw, float) else str(raw)

    def _turn_retries_for(self, delegation: Delegation) -> int:
        """Per-delegation retry budget (retries AFTER the first attempt).

        The delegation's own project overlay wins; without a resolver
        (legacy/tests) the runner singleton applies. Explicit 0 is
        preserved (0 disables retry) — hence the ``is not None`` check,
        never a falsy ``or`` (which would turn a deliberate 0 back
        into the default and make "set to zero" unchangeable).
        """
        effective = self._effective_config_for(delegation)
        try:
            if effective is not None:
                value = effective.routing.turn_retries
                if value is not None and int(value) >= 0:
                    return int(value)
        except Exception:  # noqa: BLE001
            pass
        try:
            if self.turn_retries is not None and int(self.turn_retries) >= 0:
                return int(self.turn_retries)
        except Exception:  # noqa: BLE001
            pass
        return int(self.DEFAULT_TURN_RETRIES)

    def _project_harness_for(self, delegation: Delegation) -> str | None:
        """Project overlay ``harness.default`` for the harness tier."""
        effective = self._effective_config_for(delegation)
        try:
            if effective is not None:
                value = (effective.harness.default or "").strip()
                return value or None
        except Exception:  # noqa: BLE001
            pass
        return None

    def _worktree_manager_for(
        self, project_dir: Path, project_name: str | None
    ) -> Any:
        """WorktreeManager scoped to one project (base + git dir).

        Effective base: the project override when absolute, the
        override anchored at the project dir when relative, else
        ``{project}/.worktrees`` (the permission map's built-in
        assumption). The git dir is always the project dir, so
        creation/removal run in the right repo whatever the process
        CWD is. Uses the injected factory in tests, else the real
        WorktreeManager.
        """
        base_raw: str | None = None
        if self.worktree_base_resolver is not None:
            try:
                base_raw = self.worktree_base_resolver(project_name)
            except Exception:  # noqa: BLE001
                base_raw = None
        if base_raw:
            base = Path(base_raw)
            if not base.is_absolute():
                base = project_dir / base
        else:
            base = project_dir / ".worktrees"
        base = base.resolve()
        base.mkdir(parents=True, exist_ok=True)
        if self.worktree_manager_factory is not None:
            return self.worktree_manager_factory(str(base), project_dir)
        from sweave.workspace.manager import WorktreeManager

        return WorktreeManager(str(base), git_dir=str(project_dir))

    async def _capture_task_snapshot(
        self,
        delegation: Delegation,
        trace: TraceLog,
        phase: str,
        created: bool = False,
    ) -> bool:
        if delegation.kind == "chat" or not delegation.worktree_owned:
            return True
        tree = delegation.worktree_path
        if not tree:
            return True
        project_dir = self._project_dir_for(delegation)
        if project_dir is None:
            return False
        change, authoritative = await self._capture_task_change_log(
            delegation, trace, phase, created, Path(project_dir), Path(tree)
        )
        if authoritative:
            # Phase B (3b.4): the log is the record and the copy store is
            # read-only legacy, so nothing writes it. A row the log could not
            # make fails the step exactly as a copy-store failure does today.
            return change is not None and change.is_restorable
        try:
            store = WorktreeSnapshotStore(project_dir)
            manifest = await store.acapture(
                session_id=delegation.parent_session_id or "",
                turn_id=delegation.chain_root_id
                or delegation.parent_task_id
                or delegation.delegation_id,
                worktree_path=Path(tree),
                phase=phase,
                branch=delegation.branch,
                created=created,
            )
        except Exception as exc:  # noqa: BLE001
            if not (Path(project_dir) / ".git").exists():
                return True
            try:
                trace.append(
                    "worktree_snapshot_failed",
                    {"phase": phase, "error": str(exc)},
                )
            except Exception:  # noqa: BLE001
                pass
            return False
        try:
            trace.append(
                "worktree_snapshot",
                {
                    "phase": phase,
                    "snapshot_id": manifest["snapshot_id"],
                    "worktree": tree,
                },
            )
        except Exception:  # noqa: BLE001
            pass
        return True

    async def _capture_task_change_log(
        self,
        delegation: Delegation,
        trace: TraceLog,
        phase: str,
        created: bool,
        project_dir: Path,
        tree: Path,
    ) -> tuple[Any, bool]:
        """Write the child worktree's boundary into the session's change log.

        Returns ``(row or None, authoritative)``: whether the project's phase
        switch makes this row THE record (Phase B) or a passenger beside the
        copy store (Phase A).

        Beside the copy store, not instead of it (Phase A): the copy store
        still answers undo for every project until its phase is flipped. The
        turn id is the copy store's own expression, which equals the chat
        turn's id -- the user message carries the turn's delegation id -- so
        the log groups a child's rows under the turn that delegated it.
        Never raises and never fails the delegation; a failed capture is an
        incomplete row, as for chat turns.
        """
        if self.change_log_dir_resolver is None:
            return None, False
        session_id = delegation.parent_session_id
        project_name = delegation.project_name
        if not session_id or not project_name:
            return None, False
        authoritative = False
        try:
            from sweave.workspace.changes import ChangeLog

            log = ChangeLog(
                project_name,
                project_dir,
                metadata_dir=self.change_log_dir_resolver(project_name),
            )
            authoritative = log.is_authoritative()
            change = await asyncio.to_thread(
                log.capture_or_incomplete,
                session_id=session_id,
                turn_id=delegation.chain_root_id
                or delegation.parent_task_id
                or delegation.delegation_id,
                worktree_path=tree,
                phase=phase,
                branch=delegation.branch,
                created=created,
            )
            try:
                trace.append(
                    "worktree_change" if change.complete
                    else "worktree_change_incomplete",
                    {
                        "phase": phase,
                        "tree": change.tree_sha or None,
                        "worktree": str(tree),
                        "created": created,
                        "authoritative": authoritative,
                        "reason": change.incomplete_reason,
                    },
                )
            except Exception:  # noqa: BLE001 - a trace never fails a capture
                pass
            return change, authoritative
        except Exception:  # noqa: BLE001 - reported, never raised
            try:
                trace.append(
                    "worktree_change_failed",
                    {"phase": phase, "worktree": str(tree)},
                )
            except Exception:  # noqa: BLE001
                pass
            return None, authoritative

    async def _remove_task_worktree(
        self, delegation: Delegation, trace: TraceLog
    ) -> None:
        """Best-effort removal of the task worktree at settle.

        Runs on ``done``/``failed`` (centralized in :meth:`_transition`,
        so normal, timeout and cancel paths all converge here). The
        branch is KEPT (review forensics + future PR flow); ``review``
        keeps its tree (humans may still inspect). Chat turns never
        own trees. Only the creator retires a tree: an ``inherit``
        child or treeless run records ``worktree_owned=False`` and is
        skipped here — removing a shared tree would pull the worktree
        out from under its owner. Stray WIP is committed first (the
        branch keeps it) so dirty trees still retire. Never raises.
        """
        try:
            if delegation.kind == "chat":
                return
            if getattr(delegation, "worktree_owned", True) is False:
                try:
                    trace.append(
                        "worktree_not_owned",
                        {
                            "worktree": str(
                                getattr(delegation, "worktree_path", None)
                            ),
                        },
                    )
                except Exception:  # noqa: BLE001
                    pass
                return
            tree = getattr(delegation, "worktree_path", None)
            if not tree:
                return
            project_dir = self._project_dir_for(delegation)
            manager = self._worktree_manager_for(
                project_dir, delegation.project_name
            )
            # Review-hardening step 4 (2026-09-15): commit stray WIP
            # first — a plain remove refuses dirty trees (the
            # ``a5884977`` leak). The branch is kept by design, so
            # the commit preserves the work. Never force-removes
            # uncommitted work; a commit failure degrades to the old
            # remove-and-trace behavior.
            committed = False
            committer = getattr(manager, "async_commit_wip", None)
            if callable(committer):
                try:
                    committed = bool(
                        await committer(delegation.task_id, delegation.agent)
                    )
                except Exception:  # noqa: BLE001
                    committed = False
            try:
                trace.append(
                    "worktree_wip_committed",
                    {"worktree": str(tree), "committed": committed},
                )
            except Exception:  # noqa: BLE001
                pass
            removed = await manager.async_remove_worktree(
                delegation.task_id, delegation.agent
            )
            try:
                trace.append(
                    "worktree_removed",
                    {
                        "worktree": str(tree),
                        "branch": getattr(delegation, "branch", None),
                        "branch_kept": True,
                        "removed": bool(removed),
                    },
                )
            except Exception:  # noqa: BLE001
                pass
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "JobRunner: worktree removal failed for %s: %s",
                delegation.delegation_id, exc,
            )

    async def submit(
        self,
        agent: str,
        task: str,
        *,
        model: str | None = None,
        variant: str | None = None,
        parent_session_id: str | None = None,
        project_name: str | None = None,
        manifest: Any = None,
        reason: str | None = None,
        parent_task_id: str | None = None,
        depth: int = 0,
        chain_root_id: str | None = None,
        coordination_tokens: int = 0,
        kind: str = "task",
        estimate: Estimate | None = None,
        blocking: bool = False,
        # M2.2 follow-up: fix-round lineage. A fix child spawned
        # from a ``request_changes`` verdict carries the reviewed
        # delegation's id + its round number (the
        # ``review_fix_max_rounds`` bound counts these).
        fix_of: str | None = None,
        fix_round: int = 0,
        # Step 4: per-task harness override (transient — see
        # _harness_overrides; validated by the caller when it comes
        # from HTTP).
        harness: str | None = None,
        # Review choice (v20, 2026-11-30): the orchestrator's
        # submit-time decision on the automatic reviewer. None = not
        # stated (reviewed as today); False = the automatic reviewer
        # is suppressed (the record still lands in review for the
        # human). One writer: the v2 submit path; the backstop reads
        # the record. The pair is validated by the caller (HTTP 400)
        # — submit itself trusts it like any other mint field.
        review_choice: bool | None = None,
        review_choice_reason: str | None = None,
    ) -> Delegation:
        """Submit *task* to *agent*. Returns the freshly-created delegation.

        The delegation is in status ``queued``; the actual work happens on
        a background asyncio task. Use :meth:`wait` or poll the store /
        WebSocket for completion.

        M1.1 step 4:
        * ``parent_task_id`` plumbs the deferral chain (M1.6 will use
          this to detect loops). None means orchestrator-initiated.
        * ``manifest`` is a self-report the specialist fills in via
          prompt convention. Stored as-is; M1.1 does not generate.
        * ``reason`` is the delegator's reason for handing the work off
          (v17; it used to ride in ``manifest.intent``).
        * A ``ChildSession`` entry is written to the parent session
          (bridge) so the UI v1 Children tab keeps rendering.

        M1.6 step 2:
        * ``depth`` is the chain depth (0 for the orchestrator's own
          delegation, +1 per defer; max ``routing.max_depth``).
        * ``chain_root_id`` is the root of the deferral chain (or None
          for top-level user tasks; these don't participate in
          chain caches).
        * ``coordination_tokens`` is the tiktoken estimate of this
          delegation's coordination traffic (orchestrator turn + defer
          payload + result summaries; specialist internal work is
          *not* counted by design).

        M1.7 step 2:
        * ``kind`` is "task" (implementation delegation, the M1.1-M1.6
          default) or "chat" (orchestrator conversation turn; created
          by the chat loop). Additive; pre-M1.7 records carry no
          ``kind`` and load with "task".

        M2.0:
        * ``estimate`` is the caller-supplied ``{tokens, seconds}``
          (or None). Record only — nothing reads it for decisions in
          M2.0; the estimate-vs-actual projection joins it against the
          trace. Chat turns never carry one (non-goal).

        M2.1:
        * ``blocking`` is the wait-set opt-in (default False —
          fire-and-forget). True puts the child in the synthesis join
          set (ChatLoop + parent gate wait on it). Task delegations
          only; chat turns never carry one.

        M2.2 follow-up:
        * ``fix_of`` / ``fix_round`` mark a fix-round child (None /
          0 = original work). The verdict/fix-round endpoints set
          these; ordinary submits leave them alone.
        """
        delegation = Delegation(
            agent=agent,
            model=model or "",
            variant=variant,
            task=task,
            parent_session_id=parent_session_id,
            project_name=project_name,
            parent_task_id=parent_task_id,
            manifest=manifest,
            reason=(reason or None),
            depth=depth,
            chain_root_id=chain_root_id,
            coordination_tokens=coordination_tokens,
            kind=kind,
            estimate=estimate,
            blocking=blocking,
            fix_of=fix_of,
            fix_round=fix_round,
            review_choice=review_choice,
            review_choice_reason=review_choice_reason,
            status="queued",
        )
        store = await self._store_for(delegation)
        await store.add(delegation)
        if harness:
            self._harness_overrides[delegation.delegation_id] = harness

        # UI v1 compat bridge: write a ChildSession entry into the
        # parent session so the Children tab keeps rendering without
        # any UI change. The bridge write is best-effort: if the parent
        # session can't be resolved (test fixtures, edge cases) the
        # delegation still stands on its own.
        if self.child_session_adder is not None and parent_session_id:
            try:
                from sweave.projects import ChildSession

                self.child_session_adder(
                    ChildSession(
                        id=delegation.task_id,  # match v1 child id shape
                        parent_session_id=parent_session_id,
                        agent_name=agent,
                        task=task,
                        worktree_path=None,  # filled by the runtime when set
                        status="running",
                        delegation_id=delegation.delegation_id,
                    )
                )
            except Exception as e:  # noqa: BLE001
                # Never let a bridge failure kill a delegation.
                logger.warning(
                    "JobRunner: child-session bridge write failed for %s: %s",
                    delegation.delegation_id, e,
                )

        trace = TraceLog(delegation.delegation_id, base_dir=self.traces_dir)
        trace.append("status_changed", {"status": "queued", "agent": agent})

        await self._publish(
            "delegation.status_changed",
            {
                "delegation_id": delegation.delegation_id,
                "status": "queued",
                "agent": agent,
                "task_id": delegation.task_id,
            },
        )

        # Schedule the work
        task_obj = asyncio.create_task(
            self._run(delegation, trace),
            name=f"delegation-{delegation.delegation_id}",
        )
        self._tasks[delegation.delegation_id] = task_obj
        task_obj.add_done_callback(lambda t, did=delegation.delegation_id: self._tasks.pop(did, None))
        return delegation

    async def wait(self, delegation_id: str, timeout: float | None = None) -> Delegation | None:
        """Block until *delegation_id* reaches a terminal status, or timeout.

        First waits on the in-process task (if any), then falls back to a
        cross-store lookup. The cross-store scan walks this runner's
        known stores AND, as a last resort, the project_dir_resolver for
        any project name we know about via the active project. The
        resolver covers the case where a *different* runner (or a
        freshly-restarted process) is asking about a delegation filed by
        a previous process — its per-project store will be re-loaded
        from disk on first access.
        """
        task = self._tasks.get(delegation_id)
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            except TimeoutError:
                return await self._find(delegation_id)
        return await self._find(delegation_id)

    async def _find(self, delegation_id: str) -> Delegation | None:
        """Look up a delegation across all known per-project stores.

        Walks this runner's known stores, then falls through to
        per-project stores created on demand from the
        ``project_dir_resolver`` (e.g. a process that just restarted
        and needs to recover state from disk).
        """
        for store in self.stores.known_projects_stores():
            rec = store.get(delegation_id)
            if rec is not None:
                return rec
        # Last-resort: try resolving common project names against the
        # resolver. The first runner pinned the record under a specific
        # project; if this runner is fresh, the resolver can still
        # materialise the right store from disk. We don't enumerate all
        # project names here (the AppState would have to expose them);
        # the fast path above covers the same-process case.
        return None

    # Canonical user-cancel error (Stop button). Distinct from the
    # crash-recovery "interrupted by ..." text so forensics can tell
    # a deliberate stop from a server death; the status stays
    # "failed" (the closed VALID_STATUSES set is untouched — no
    # schema, join, or recovery change required).
    USER_CANCEL_ERROR = CANCELLED_BY_USER_ERROR

    # Live statuses a user-cancel may claim. ``review`` is excluded
    # on purpose: it is user-facing promotion state (a human owns
    # the next move), not in-flight work.
    CANCELABLE_STATUSES = frozenset({"queued", "running"})

    async def cancel_subtree(
        self, root_delegation_id: str, reason: str = USER_CANCEL_ERROR
    ) -> list[str]:
        """Cancel a delegation and its live descendants (user Stop).

        Collects the root + every ``queued``/``running`` descendant
        (by ``parent_task_id`` walk across known stores), best-effort
        aborts their engine turns, cancels their asyncio tasks, and
        transitions each to ``failed`` with the cancel error (single
        writer: the tasks' own CancelledError branches stand down
        via ``_user_cancelled``). Pending escalations are NOT
        resolved here — the caller (ChatLoop, which owns the
        EscalationStore) skips them so attention flags clear.

        Returns the cancelled delegation ids (root first). Unknown
        or already-terminal roots return [].
        """
        # 1) Collect the live subtree across known stores.
        hits: list[tuple[Any, Any]] = []  # (store, record)
        seen: set[str] = set()
        queue = [root_delegation_id]
        while queue:
            did = queue.pop(0)
            if did in seen:
                continue
            seen.add(did)
            for store in self.stores.known_projects_stores():
                rec = store.get(did)
                if rec is None:
                    continue
                if rec.status in self.CANCELABLE_STATUSES:
                    hits.append((store, rec))
                # Descend regardless of the parent's own status (a
                # terminal parent may still own live children). A handoff
                # is a link to another session, not subtree work: Stop on
                # the turn that started it must not sever the link.
                for child in store.list():
                    if (
                        child.parent_task_id == did
                        and child.delegation_id not in seen
                        and child.kind != HANDOFF_KIND
                    ):
                        queue.append(child.delegation_id)
                break
        if not hits:
            return []
        ids = [rec.delegation_id for _, rec in hits]
        self._user_cancelled.update(ids)
        try:
            # 2) Best-effort engine abort per live engine session.
            try:
                from sweave.harness.engine import abort_engine_session
            except Exception:  # noqa: BLE001
                abort_engine_session = None  # type: ignore[assignment]
            if abort_engine_session is not None:
                for _, rec in hits:
                    try:
                        await abort_engine_session(
                            getattr(rec, "engine_session_id", None)
                        )
                    except Exception:  # noqa: BLE001
                        continue
            # 3) Cancel the driving tasks; their CancelledError
            # branches stand down (single writer: step 4 below).
            live_tasks = [
                t for did in ids
                if (t := self._tasks.get(did)) is not None and not t.done()
            ]
            for t in live_tasks:
                t.cancel()
            if live_tasks:
                try:
                    await asyncio.wait_for(
                        asyncio.gather(*live_tasks, return_exceptions=True),
                        timeout=10.0,
                    )
                except TimeoutError:
                    logger.warning(
                        "JobRunner: %d task(s) did not settle after cancel of %s",
                        len(live_tasks), root_delegation_id,
                    )
            # 4) Transition whatever is still live (a settled task's
            # branch already stood down; a taskless record — e.g. a
            # queued delegation whose worker never started — lands
            # here directly).
            cancelled: list[str] = []
            for store, rec in hits:
                try:
                    fresh = store.get(rec.delegation_id)
                except Exception:  # noqa: BLE001
                    fresh = None
                if fresh is not None and fresh.status not in self.CANCELABLE_STATUSES:
                    # Task branch already terminal (or raced us):
                    # normalise the error text to the canonical one.
                    if fresh.status == "failed" and fresh.error == "cancelled":
                        try:
                            await store.update(rec.delegation_id, error=reason)
                        except Exception:  # noqa: BLE001
                            pass
                    cancelled.append(rec.delegation_id)
                    continue
                trace = TraceLog(rec.delegation_id, base_dir=self.traces_dir)
                try:
                    trace.append(
                        "turn_cancelled",
                        {"by": "user", "agent": rec.agent},
                    )
                except Exception:  # noqa: BLE001
                    pass
                try:
                    await self._transition(
                        rec,
                        store,
                        trace,
                        "failed",
                        completed_at=datetime.now(),
                        error=reason,
                    )
                except Exception as transition_err:  # noqa: BLE001
                    logger.warning(
                        "JobRunner: cancel transition failed for %s: %s",
                        rec.delegation_id, transition_err,
                    )
                    continue
                cancelled.append(rec.delegation_id)
            # Root first for the caller's convenience.
            cancelled.sort(key=lambda did: (did != root_delegation_id, did))
            return cancelled
        finally:
            self._user_cancelled.difference_update(ids)

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------

    MAX_TURN_EXTENSIONS = 3
    BEACON_WINDOW_SECONDS = 300.0

    def _beacon_file(self, delegation_id: str) -> Path | None:
        """The delegation's own trace file (beacon + turn activity)."""
        base = self.traces_dir or (
            Path.home() / ".sweave" / "traces"
        )
        p = Path(base) / f"{delegation_id}.jsonl"
        return p if p.exists() else None

    def _beacon_recent(self, delegation: Delegation, window: float) -> bool:
        """True iff the delegation's trace got a fresh defer beacon.

        opencode gives us NO streaming liveness for a running turn,
        but a `defer` call from THAT turn is an observable mid-turn
        heartbeat (submission writes `child_deferred` to the caller's
        trace — see the /api/v2/tasks beacon). Persistent-file mtime;
        no Delegation schema change."""
        p = self._beacon_file(delegation.delegation_id)
        if p is None:
            return False
        try:
            age = time.time() - p.stat().st_mtime
            return age <= window
        except OSError:
            return False

    async def _bounded_turn(
        self,
        coro,
        delegation: Delegation,
        trace: TraceLog,
        budget_override: float | None = None,
    ) -> tuple[bool, str | object]:
        """Run one agent turn under ``turn_timeout`` with a shielded
        re-arm: a turn exceeding the cap is NOT silently killed —
        when a fresh defer beacon proves it alive, a full fresh
        budget arms again (bounded by ``MAX_TURN_EXTENSIONS``);
        only an unwitnessed cap fails loud.

        M1.12 fix (2026-09-10, user ruling "full budget re-armed"):
        while THIS delegation has a pending escalation (blocking
        human question, e.g. a ``permission`` ask), the countdown
        suspends — every expiry re-arms a full budget for as long
        as the question is open (unbounded: permission questions
        have no deadline). When a held question has resolved, one
        final full re-arm fires on the next expiry so the
        post-answer work never resumes on a sliver of leftover
        budget. Mirrors the ChatLoop suspension semantics on the
        child path (the M1.12 step-3 build covered chat turns
        only; the reviewer child ``020e3ebb8d1b`` was killed by
        the 900s bound with its question still pending)."""
        import asyncio as _aio

        task = _aio.ensure_future(coro)
        # Two-file config ruling: the caller passes the delegation's
        # own project budget; without it the runner singleton applies.
        base_budget = float(
            budget_override
            if budget_override
            else (self.turn_timeout or self.DEFAULT_TURN_TIMEOUT)
        )
        # Supervisor step 3: the budget is now the RUNAWAY FUSE (P3),
        # not the execution bound. Pulses govern healthy turns (they
        # extend the fuse indefinitely); the fuse bounds uncertain
        # silence only. ``budget`` stays for question text + legacy
        # trace shapes; ``deadline`` is the live trip line, suspended
        # by holds and reset by keep/beacon re-arms.
        budget = base_budget
        fuse_budget = base_budget
        clock = _aio.get_running_loop().time()
        start = clock
        deadline = start + fuse_budget
        last_check = start
        quiet_accum = 0.0
        extensions = 0
        holds = 0
        rearm = False
        # Soft total limit (slice 3): one keep/stop question per turn,
        # one keep-extension. ``soft_open`` marks the question asked;
        # ``soft_extended`` marks the keep consumed.
        soft_open = False
        soft_extended = False
        try:
            while True:
                now = _aio.get_running_loop().time()
                # Wait at most to the fuse line (overshoot is harmless:
                # the fuse is evaluated on the next expiry).
                slice_s = max(
                    min(SUPERVISOR_SLICE_SECONDS, deadline - now), 1.0
                )
                try:
                    output = await _aio.wait_for(
                        _aio.shield(task), timeout=slice_s
                    )
                    return True, output
                except TimeoutError:
                    now = _aio.get_running_loop().time()
                    # Corpse guard (supervisor step 1, incident
                    # f774d84b): the inner attempt can die on its own
                    # clock exactly as the outer expires. If the task
                    # is already done, collect it immediately — never
                    # consume an extension, ask, or re-arm over a
                    # corpse.
                    if task.done():
                        trace.append(
                            "turn_corpse_collected",
                            {"extensions": extensions, "holds": holds},
                        )
                        # Collect directly (exceptions propagate to
                        # the outer handler like a live failure).
                        return True, task.result()
                    waited = now - last_check
                    last_check = now
                    pending = await self._soft_record(delegation)
                    if pending is None or pending.get("status") != "pending":
                        # A child of a run waiting at its spending limit
                        # waits on the ROOT's question (one per run).
                        pending = await self._run_spend_hold(delegation) or pending
                    if pending is not None and pending.get("status") == "pending":
                        # A recorded question holds the turn (existing
                        # semantics). Held time suspends the fuse: the
                        # deadline slides by exactly what we waited.
                        # Soft-limit questions report their own reason
                        # so the trace shows who is being waited on.
                        holds += 1
                        rearm = True
                        deadline += waited
                        budget = base_budget
                        trace.append(
                            "turn_extended",
                            {
                                "n": holds,
                                "budget": budget,
                                "reason": (
                                    "soft_limit_pending"
                                    if _is_soft_limit_record(pending)
                                    else "spend_pending"
                                    if pending.get("kind") == "spend"
                                    else "escalation_pending"
                                ),
                            },
                        )
                        continue
                    if soft_open:
                        # Our soft question resolved (or vanished) while
                        # we waited. Keep (once) or stop now — never ask
                        # twice in one turn.
                        rec = await self._soft_record(delegation)
                        if (
                            _soft_keep_answer(rec)
                            and not soft_extended
                        ):
                            soft_extended = True
                            # Release the latch: the keep bought a full
                            # supervised window (deadline pushed
                            # below), not 60 more seconds. Later
                            # expiries re-enter pulse evaluation;
                            # the answered record blocks any re-ask
                            # (one-question-per-turn is global).
                            soft_open = False
                            budget = base_budget
                            deadline = now + fuse_budget
                            trace.append(
                                "turn_soft_limit_extended",
                                {"budget": budget},
                            )
                            continue
                        stopped = (
                            rec is not None
                            and _is_soft_limit_record(rec)
                            and rec.get("status") in {"answered", "skipped"}
                            and not _soft_keep_answer(rec)
                        )
                        task.cancel()
                        await _aio.gather(task, return_exceptions=True)
                        if stopped:
                            trace.append(
                                "turn_soft_limit_stop", {"timeout": budget}
                            )
                            return False, USER_STOPPED
                        trace.append(
                            "turn_timeout",
                            {"timeout": budget, "extensions": extensions},
                        )
                        return False, None
                    if rearm:
                        # A non-soft question resolved mid-window: re-arm
                        # a FULL budget once so post-answer work is not
                        # capped by leftover time (user ruling).
                        rearm = False
                        budget = base_budget
                        deadline = now + fuse_budget
                        trace.append(
                            "turn_extended",
                            {
                                "n": holds,
                                "budget": budget,
                                "reason": "escalation_resolved_rearm",
                            },
                        )
                        continue
                    if (
                        extensions < self.MAX_TURN_EXTENSIONS
                        and self._beacon_recent(
                            delegation, self.BEACON_WINDOW_SECONDS
                        )
                    ):
                        extensions += 1
                        budget = base_budget
                        deadline = now + fuse_budget
                        trace.append(
                            "turn_extended",
                            {
                                "n": extensions,
                                "budget": budget,
                                "reason": "defer_beacon_recent",
                            },
                        )
                        continue
                    # Pulse / quiet evaluation (supervisor step 3):
                    # HEALTHY turns (a pulse inside the quiet window)
                    # reset silently — no per-slice trace spam. Past
                    # the window, VERIFYING probes the serve: certain
                    # death trips loud; uncertain silence asks the
                    # human once (the soft question, existing shape)
                    # or waits with progress when there is no one to
                    # ask (the fuse bounds the wait). The quiet window
                    # never outwaits the fuse (tiny test budgets keep
                    # their ask-at-first-expiry timing; production
                    # gets the full 300s).
                    window = min(QUIET_WINDOW_SECONDS, fuse_budget)
                    pulsed = self._last_pulse(trace)
                    if pulsed is not None and pulsed[0] <= window:
                        quiet_accum = 0.0
                        continue
                    quiet_accum += waited
                    if quiet_accum < window:
                        continue
                    alive = self._serve_alive_for(delegation)
                    if alive is False:
                        task.cancel()
                        await _aio.gather(task, return_exceptions=True)
                        trace.append(
                            "turn_no_progress",
                            {
                                "reason": "serve_dead",
                                "quiet_s": round(quiet_accum, 1),
                                "extensions": extensions,
                                "holds": holds,
                            },
                        )
                        trace.append(
                            "turn_timeout",
                            {
                                "timeout": base_budget,
                                "extensions": extensions,
                                "reason": "verified_dead",
                            },
                        )
                        return False, None
                    if await self._ask_soft_limit(delegation, trace, budget):
                        # First quiet window with no certain death:
                        # ask the human (keep/stop) instead of
                        # waiting blind. The answer window suspends
                        # via the hold branch; the outcome is
                        # consumed once, above.
                        soft_open = True
                        budget = base_budget
                        quiet_accum = 0.0
                        continue
                    # No one to ask: the fuse is the only remaining
                    # bound. Past it with no pulses, trip (the old
                    # fail-fast, preserved for store-less paths);
                    # pulsed or early, wait with progress and roll
                    # the window so the next VERIFYING re-probes.
                    if now >= deadline:
                        fused = self._last_pulse(trace)
                        if fused is not None and fused[0] <= window:
                            deadline = now + fuse_budget
                            trace.append(
                                "fuse_extended",
                                {
                                    "fuse_budget": fuse_budget,
                                    "last_pulse_age_s": fused[0],
                                },
                            )
                            quiet_accum = 0.0
                            continue
                        task.cancel()
                        await _aio.gather(task, return_exceptions=True)
                        trace.append(
                            "turn_timeout",
                            {
                                "timeout": base_budget,
                                "extensions": extensions,
                                "reason": "fuse_pulseless",
                            },
                        )
                        return False, None
                    _age, _desc = (
                        pulsed if pulsed is not None
                        else (quiet_accum, "no pulses yet")
                    )
                    trace.append(
                        "waiting_with_progress",
                        {
                            "quiet_s": round(quiet_accum, 1),
                            "last_pulse_age_s": round(_age, 1),
                            "last_pulse": _desc,
                            "extensions": extensions,
                            "holds": holds,
                        },
                    )
                    quiet_accum = 0.0
                    continue
        except Exception:  # noqa: BLE001
            # Re-raise after cleanup so _run's outer handler sees it.
            if not task.done():
                task.cancel()
            raise

    async def _escalation_pending(self, delegation: Delegation) -> bool:
        """True when this delegation has a PENDING blocking question.

        Reads the SpecialistRuntime's escalation store (the same
        store the permission bridge + stall branch create records
        in). Best-effort: no runtime / no store mean "not held".
        Store errors are retried boundedly inside the read (transient
        lock contention) and logged distinctly — a persistent break
        still reads False (the bound behaves as before), but the
        warning separates "store unreadable" from "no question" in
        forensics (hygiene B6).

        Kept for its test pin (test_m1_12_turn_hold); ``_bounded_turn``
        now reads via :meth:`_soft_record` (same store, record-level
        so the trace can name soft-limit holds).
        """
        store = getattr(
            getattr(self, "specialist_runtime", None),
            "escalation_store",
            None,
        )
        if store is None:
            return False
        from sweave.runtime.escalation import read_record_resilient

        rec, _err = await read_record_resilient(
            store, delegation.delegation_id
        )
        return bool(rec) and rec.get("status") == "pending"

    def _soft_store(self) -> Any | None:
        """The escalation store, if a runtime wires one in."""
        return getattr(
            getattr(self, "specialist_runtime", None),
            "escalation_store",
            None,
        )

    def _serve_alive_for(self, delegation: Delegation) -> bool | None:
        """Serve liveness for VERIFYING (supervisor step 3).

        False = certain death (the supervisor trips); True/None =
        keep watching. Never raises. Opencode: per-worktree runner
        peek (a dead serve means the in-flight turn is gone).
        Engine: shared-sidecar process check. Anything
        unresolvable (legacy path, no runtime, exotic doubles) is
        None — unknown, never death. A live process is NOT proof
        of a live turn (the wedged-serve class), so True only
        extends watching; only False kills.
        """
        try:
            rt = getattr(self, "specialist_runtime", None)
            runners = getattr(rt, "runners", None)
            peek = getattr(runners, "peek", None)
            tree = getattr(delegation, "worktree_path", None)
            if callable(peek) and tree:
                try:
                    runner = peek(
                        getattr(delegation, "agent", ""), Path(tree)
                    )
                except Exception:  # noqa: BLE001
                    runner = None
                if runner is not None:
                    try:
                        return bool(runner.is_alive())
                    except Exception:  # noqa: BLE001
                        return None
            try:
                from sweave.harness.engine import sidecar_alive
            except Exception:  # noqa: BLE001
                return None
            try:
                return sidecar_alive()
            except Exception:  # noqa: BLE001
                return None
        except Exception:  # noqa: BLE001
            return None

    def _last_pulse(self, trace: TraceLog) -> tuple[float, str] | None:
        """Age (seconds) + description of the latest pulse, or None.

        Supervisor step 2: scans the trace tail for PULSE_EVENTS
        with ISO `ts` stamps. Best-effort (missing/unreadable trace,
        unparseable stamps → None = fail fast as before). Caps the
        read at the tail so long turns don't pay full-file scans.
        """
        try:
            path = getattr(trace, "path", None)
            if path is None:
                return None
            lines = Path(path).read_text(encoding="utf-8").splitlines()
        except Exception:  # noqa: BLE001
            return None
        best: tuple[float, str] | None = None
        now = datetime.now()
        for line in lines[-5000:]:
            try:
                ev = json.loads(line)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(ev, dict) or ev.get("event") not in PULSE_EVENTS:
                continue
            try:
                ts = parse_stamp(str(ev.get("ts", "")))
                age = (now - ts).total_seconds()
            except (ValueError, TypeError):
                continue
            if age < 0:
                continue
            desc = str(ev.get("event", ""))
            state = ev.get("state") or {}
            tool = ev.get("tool") or state.get("tool")
            if tool:
                desc = f"{ev.get('event')} {tool}"
                cmd = (state.get("input") or {}).get("command") if tool == "bash" else None
                if isinstance(cmd, str) and cmd.strip():
                    # The command in flight, shortened: a long test run
                    # and a hung agent must read differently.
                    desc += f" `{shorten_command(cmd)}`"
            text = str(ev.get("text") or "")[:80]
            if text and ev.get("event") == "reasoning":
                desc = f"reasoning: {text}"
            if best is None or age < best[0]:
                best = (age, desc)
        return best

    @staticmethod
    def _fmt_duration(seconds: float) -> str:
        """Human duration: "14 minutes", "1 hour 30 minutes", "45 seconds".

        For the soft-limit question text — minutes under an hour,
        hours+minutes above (the A4 run read "14400s" as a runtime).
        """
        def unit(n: int, word: str) -> str:
            return f"{n} {word}" if n == 1 else f"{n} {word}s"

        secs = max(0, int(seconds))
        if secs < 60:
            return unit(secs, "second")
        if secs < 3600:
            return unit(secs // 60, "minute")
        hours, mins = divmod(secs // 60, 60)
        if mins == 0:
            return unit(hours, "hour")
        return f"{unit(hours, 'hour')} {unit(mins, 'minute')}"

    @staticmethod
    def _turn_elapsed(delegation: Delegation) -> float | None:
        """Seconds since the turn started running, or None.

        The A4 small fix: the soft-limit question said how long the
        turn may run (the budget), not how long it HAS run. The owner
        of "when did this turn start" is the delegation record's
        ``started_at``, stamped at the running transition; elapsed is
        now minus that. Unset, unreadable (a tz-aware stamp against a
        naive clock) or in the future → None, and the question falls
        back to the pulse age rather than invent a number.
        """
        started = delegation.started_at
        if started is None:
            return None
        try:
            elapsed = (datetime.now() - started).total_seconds()
        except TypeError:
            return None
        return elapsed if elapsed >= 0 else None

    async def _ask_pulsed_rerun(
        self,
        delegation: Delegation,
        trace: TraceLog,
        failure_error: str,
        last_pulse_age: float,
        last_pulse_desc: str,
    ) -> bool:
        """File the keep/stop question for a pulsed-but-dead turn.

        Supervisor step 2 (incident f774d84b): the turn pulsed
        recently but still failed — the human decides between one
        fresh attempt (session resumes; worktree reused) and stop.
        Same options/audience/no-timeout shape as the soft limit;
        distinct question text (the turn ENDED — "keep waiting" for
        a corpse would be nonsense). False when there is no store
        or filing fails (caller fails fast as before).
        """
        store = self._soft_store()
        if store is None:
            return False
        short_err = (failure_error or "turn failed")[:200]
        question = (
            f"Specialist '{delegation.agent}'s turn ended "
            f"({short_err}) but showed progress "
            f"{last_pulse_age:.0f}s ago (last: {last_pulse_desc}). "
            f"Re-run, or stop it?"
        )
        # Slot guard (hygiene B4): one question per delegation. A
        # pending record of ANY family (permission ask, soft-limit,
        # ceiling) owns the slot — overwriting it would destroy a
        # live ask. Fail fast instead; the caller treats False as
        # "no one to ask".
        try:
            _existing = await self._soft_record(delegation)
        except Exception:  # noqa: BLE001
            _existing = None
        from sweave.runtime.escalation import is_pending_notice

        if (
            _existing is not None
            and _existing.get("status") == "pending"
            and not is_pending_notice(_existing)
        ):
            # A pending NOTICE (for the orchestrator) owns nothing
            # against a human ask: the store carries it into this
            # record as ``superseded_notice`` (A3b, same rule as the
            # ceiling's ce40462).
            return False
        try:
            await store.create(
                delegation_id=delegation.delegation_id,
                question=question,
                options=list(SOFT_LIMIT_OPTIONS),
                kind="question",
                audience="human",
                timeout_seconds=None,
                metadata={"soft_limit": True, "agent": delegation.agent,
                          "pulsed_dead_rerun": True},
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "JobRunner: pulsed-rerun question create failed for %s",
                delegation.delegation_id,
                exc_info=True,
            )
            return False
        trace.append(
            "turn_soft_limit_asked",
            {"reason": "pulsed_dead_rerun", "last_pulse_age_s": last_pulse_age},
        )
        return True

    async def _await_soft_verdict(self, delegation: Delegation) -> str:
        """Poll a filed soft question to keep/stop/gone.

        Returns "keep" (answered keep), "stop" (answered stop/skip/
        timeout), or "gone" (record vanished — caller degrades to
        its normal failure path). Unbounded poll (holds are
        unbounded by ruling); task cancellation propagates.
        """
        while True:
            rec = await self._soft_record(delegation)
            if rec is None or not _is_soft_limit_record(rec):
                return "gone"
            status = rec.get("status")
            if status == "answered":
                return "keep" if _soft_keep_answer(rec) else "stop"
            if status in ("skipped", "timeout"):
                return "stop"
            await asyncio.sleep(SOFT_VERDICT_POLL_SECONDS)

    async def _soft_record(self, delegation: Delegation) -> dict[str, Any] | None:
        """This delegation's escalation record at any status (or None).

        Best-effort like :meth:`_escalation_pending`: no runtime / no
        store mean "no record". Store errors are retried boundedly
        and logged distinctly by the shared read (hygiene B6) — a
        persistent break still reads None, but forensics can tell
        "unreadable" from "absent".
        """
        store = self._soft_store()
        if store is None:
            return None
        from sweave.runtime.escalation import read_record_resilient

        rec, _err = await read_record_resilient(store, delegation.delegation_id)
        return rec if isinstance(rec, dict) else None

    async def _run_spend_hold(self, delegation: Delegation) -> dict[str, Any] | None:
        """The run root's PENDING spend question, when this delegation is
        a child of a run paused at its spending limit (else None). The
        spend gate files one question per run on the root's slot."""
        root = getattr(delegation, "chain_root_id", None)
        store = self._soft_store()
        if not root or root == delegation.delegation_id or store is None:
            return None
        from sweave.runtime.escalation import read_record_resilient

        rec, _err = await read_record_resilient(store, root)
        if isinstance(rec, dict) and rec.get("status") == "pending" and rec.get("kind") == "spend":
            return rec
        return None

    async def _ask_soft_limit(
        self, delegation: Delegation, trace: TraceLog, budget: float
    ) -> bool:
        """File the one-per-turn keep/stop question. False when there
        is no store to ask through (caller falls back to fail-fast).

        One question per turn GLOBALLY (supervisor step 2): when a
        record already exists for this delegation — a pending ask of
        any family, or a resolved soft-limit one (e.g. a pulsed-rerun
        question filed after a first attempt died) — do not file a
        second: return False so the caller fails fast instead of
        stacking questions or destroying the live ask (hygiene B4).
        """
        store = self._soft_store()
        if store is None:
            return False
        try:
            existing = await self._soft_record(delegation)
        except Exception:  # noqa: BLE001
            existing = None
        from sweave.runtime.escalation import is_pending_notice

        if existing is not None and not is_pending_notice(existing) and (
            existing.get("status") == "pending"
            or _is_soft_limit_record(existing)
        ):
            # Hygiene B4: ANY pending record owns the slot (a
            # permission ask too, not just a soft one) — overwriting
            # would destroy the live ask. Resolved records keep the
            # old rule (soft → no re-ask; anything else → may file).
            return False
        question, meta, asked = self._soft_limit_facts(delegation, trace)
        try:
            await store.create(
                delegation_id=delegation.delegation_id,
                question=question,
                options=list(SOFT_LIMIT_OPTIONS),
                kind="question",
                audience="human",
                timeout_seconds=None,
                metadata={"soft_limit": True, "agent": delegation.agent, **meta},
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "JobRunner: soft-limit question create failed for %s",
                delegation.delegation_id,
                exc_info=True,
            )
            return False
        trace.append("turn_soft_limit_asked", {**asked, "budget": budget})
        return True

    def _soft_limit_facts(
        self, delegation: Delegation, trace: TraceLog
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        """Question text + measured facts for the keep/stop ask.

        The A4 small fix: the old text said "{budget:.0f}s with no new
        defer activity" — the budget (e.g. 14400s) is what the turn may
        run, not what it has run, and a specialist never defers, so the
        human had nothing to judge keep/stop on. Now the question names
        (a) the ACTUAL elapsed run time — the record's ``started_at``
        (:meth:`_turn_elapsed`) — or, when that is unreadable, an honest
        "quiet for {pulse age}" fallback, never an invented number; and
        (b) the last observable activity — :meth:`_last_pulse`'s
        (age, description) of the newest pulse event — or "no tool or
        reasoning activity recorded yet". The question never shows the
        budget. The measured facts also ride the escalation record's
        metadata (``elapsed_s`` / ``last_pulse``, free-form by the
        store's contract) and the ``turn_soft_limit_asked`` trace event
        (plus ``budget``, honest context, kept) so forensics can see
        them without re-parsing the question text.

        Returns ``(question, record_metadata, trace_payload)``; the
        metadata/payload carry a key only when its fact is known.
        """
        elapsed = self._turn_elapsed(delegation)
        pulsed = self._last_pulse(trace)
        meta: dict[str, Any] = {}
        if elapsed is not None:
            meta["elapsed_s"] = round(elapsed, 1)
        if pulsed is not None:
            pulse_age, pulse_desc = pulsed
            meta["last_pulse"] = pulse_desc
        asked: dict[str, Any] = dict(meta)
        if pulsed is not None:
            asked["last_pulse_age_s"] = round(pulse_age, 1)
        if elapsed is not None:
            running = (
                f"Specialist '{delegation.agent}' has been running about "
                f"{self._fmt_duration(elapsed)}"
            )
        elif pulsed is not None:
            running = (
                f"Specialist '{delegation.agent}' has been quiet for "
                f"{self._fmt_duration(pulse_age)}"
            )
        else:
            running = f"Specialist '{delegation.agent}' could not be timed"
        if pulsed is not None:
            activity = (
                f"last did: {pulse_desc} "
                f"({self._fmt_duration(pulse_age)} ago)"
            )
        else:
            activity = "no tool or reasoning activity recorded yet"
        question = f"{running}; {activity}. Keep waiting or stop it?"
        return question, meta, asked

    async def _ceiling_hold(
        self, delegation: Delegation, trace: TraceLog, wire_error: str
    ) -> str:
        """Keep/stop/bypass for an iteration-ceiling trip.

        Soft-cap ruling 2026-09-16: the ceiling no longer kills by
        count — a turn that ran the full window gets a human
        decision per hit (keep = another full window on the same
        tree + resumed session; stop = fail now as
        ``turn_stopped_by_user``). Health trips (doom / stuckness /
        volume) keep failing fast: they carry concrete proof of
        no-progress, the ceiling carries none.

        Returns "keep" (answered keep), "stop" (answered stop /
        skipped / timeout), or "bypass" (no store, not a ceiling
        error, record gone — caller falls through to the normal
        failure path). A pending NON-ceiling question is never
        touched: its own flow governs. The wait is unbounded
        (holds are unbounded by ruling); the next attempt's fuse
        slides under it via the hold branch.
        """
        if not is_ceiling_trip_error(wire_error):
            return "bypass"
        store = self._soft_store()
        if store is None:
            return "bypass"
        try:
            rec = await self._soft_record(delegation)
        except Exception:  # noqa: BLE001
            return "bypass"
        from sweave.runtime.escalation import is_pending_notice

        if (
            rec is not None
            and rec.get("status") == "pending"
            and not is_pending_notice(rec)
        ):
            if not bool((rec.get("metadata") or {}).get("ceiling")):
                # Another question owns this delegation; don't
                # overwrite a live ask. A pending NOTICE (for the
                # orchestrator) owns nothing against a human ask: the
                # store carries it into the ceiling record (A4 dogfood
                # run, 2026-11-23: a notice made the reviewer die at
                # the ceiling unasked).
                return "bypass"
        else:
            resume_note = read_resume_note(trace)
            try:
                await store.create(
                    delegation_id=delegation.delegation_id,
                    question=ceiling_question_text(
                        delegation.agent, resume_note
                    ),
                    options=list(SOFT_LIMIT_OPTIONS),
                    kind="question",
                    audience="human",
                    timeout_seconds=None,
                    metadata={
                        "soft_limit": True,
                        "ceiling": True,
                        "agent": delegation.agent,
                    },
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "JobRunner: ceiling question create failed for %s",
                    delegation.delegation_id,
                    exc_info=True,
                )
                return "bypass"
            trace.append(
                "turn_ceiling_asked",
                {
                    "reason": "max_steps",
                    "iterations": resume_note.get("iterations"),
                    "tool_calls": resume_note.get("toolCalls"),
                },
            )
        verdict = await self._await_soft_verdict(delegation)
        if verdict == "keep":
            return "keep"
        if verdict == "stop":
            return "stop"
        return "bypass"

    async def _join_hold_ids(self, join: list) -> list[str]:
        """Join children with a PENDING escalation (best-effort).

        A joined child awaiting a human answer holds the parent
        gate open (soft-cap ruling 2026-09-16: no timer ends an
        unanswered question — not by kill, not by abandoning the
        join). No store / store error / settled child all read as
        "no hold".
        """
        store = self._soft_store()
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

    async def _run(self, delegation: Delegation, trace: TraceLog) -> None:
        """Background worker: drive the delegation through the state machine.

        M1.3 step 4: the agent call is wrapped in ``asyncio.wait_for`` with
        ``self.turn_timeout`` (default 30 min, ruling 2026-09-10). On expiry the
        delegation is marked failed with an explicit error; the
        ServeRunner is recycled on next use (the runner's
        ``runners.get_or_create`` checks ``is_alive`` before reusing).
        Heartbeat / output-staleness detection is deferred to R6.
        """
        store = await self._store_for(delegation)
        try:
            await self._transition(delegation, store, trace, "running", started_at=datetime.now())
            trace.append("prompt_sent", {"prompt": delegation.task, "agent": delegation.agent})

            # The actual agent call. Either path is wrapped in the
            # turn timeout; on TimeoutError the beacons decide whether
            # the cap extends (M1.12 amendment 2) or the turn fails.
            if (
                self.specialist_runtime is not None
                and self.specialist_factory is not None
                and self.project_dir_resolver is not None
            ):
                project_dir = self.project_dir_resolver(delegation.project_name)
                if project_dir is None:
                    project_dir = Path.home() / ".sweave"
                worktree_path = project_dir
                # Task scope, not focus scope: resolve against the
                # delegation's own project (two-file config ruling).
                # Resolved BEFORE the tree so the specialist's
                # worktree policy (a per-specialist user toggle, never
                # an LLM parameter) steers isolation per task.
                specialist = self.specialist_factory(
                    delegation.agent, delegation.project_name
                )
                if specialist is None:
                    from sweave.runtime.specialist_store import Specialist as _Spec

                    specialist = _Spec(
                        name=delegation.agent,
                        scope="project" if delegation.project_name else "global",
                        is_orchestrator=False,
                        system_prompt="",
                        harness="sweave-engine",
                        current_model=delegation.model or None,
                    )
                # Worktree isolation (DESIGN principle #2) with a
                # per-specialist policy: ``isolated`` runs in its own
                # git worktree + branch (sweave/{task}/{agent}), never
                # in the live project tree; ``inherit`` runs in the
                # parent delegation's tree (reviewers — project root
                # when the parent has no tree); ``none`` runs in the
                # project root with no tree at all. Chat turns
                # (orchestrator) always stay in the project dir.
                # Only the creator owns (and retires) a tree: shared
                # or treeless runs record worktree_owned=False so
                # settle can never remove another delegation's tree.
                worktree_owned = True
                worktree_created = False
                if delegation.kind != "chat":
                    from sweave.runtime.specialist_store import (
                        WORKTREE_POLICIES,
                    )

                    policy = (
                        getattr(specialist, "worktree_policy", None) or "isolated"
                    )
                    if policy not in WORKTREE_POLICIES:
                        try:
                            trace.append(
                                "worktree_policy_unknown",
                                {
                                    "policy": str(policy),
                                    "agent": delegation.agent,
                                },
                            )
                        except Exception:  # noqa: BLE001
                            pass
                        policy = "isolated"
                    if policy == "none":
                        worktree_owned = False
                        try:
                            trace.append(
                                "worktree_skipped", {"policy": "none"}
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    elif policy == "inherit":
                        parent_tree = None
                        parent_branch = None
                        if delegation.parent_task_id:
                            try:
                                parent = store.get(delegation.parent_task_id)
                            except Exception:  # noqa: BLE001
                                parent = None
                            if parent is not None:
                                candidate = (
                                    getattr(parent, "worktree_path", None)
                                )
                                if candidate and Path(candidate).exists():
                                    parent_tree = candidate
                                    parent_branch = getattr(
                                        parent, "branch", None
                                    )
                        if parent_tree:
                            worktree_owned = False
                            worktree_path = Path(parent_tree)
                            delegation.worktree_path = str(worktree_path)
                            delegation.branch = parent_branch
                            await store.update(
                                delegation.delegation_id,
                                worktree_path=str(worktree_path),
                                branch=parent_branch,
                            )
                            try:
                                trace.append(
                                    "worktree_inherited",
                                    {
                                        "worktree": str(worktree_path),
                                        "branch": parent_branch,
                                        "from": delegation.parent_task_id,
                                    },
                                )
                            except Exception:  # noqa: BLE001
                                pass
                        else:
                            # Parentless, treeless parent (chat turns
                            # own no tree), or retired tree: project
                            # root, no tree. An empty isolated tree
                            # would be useless for review; the live
                            # tree at least has the bundle + repo.
                            worktree_owned = False
                            try:
                                trace.append(
                                    "worktree_inherited_fallback",
                                    {
                                        "reason": (
                                            "no_parent_tree"
                                            if delegation.parent_task_id
                                            else "parentless"
                                        ),
                                    },
                                )
                            except Exception:  # noqa: BLE001
                                pass
                    else:
                        try:
                            wt_manager = self._worktree_manager_for(
                                project_dir, delegation.project_name
                            )
                            worktree_info = await wt_manager.async_create_worktree(
                                delegation.task_id,
                                delegation.agent,
                                base=self._fix_base_branch(
                                    delegation, store, wt_manager, trace
                                ),
                            )
                        except Exception as exc:  # noqa: BLE001
                            err = (
                                "[worktree error: cannot isolate task "
                                f"({type(exc).__name__}: {exc}); refusing to "
                                "run in the live tree — is the project a "
                                "git repository?]"
                            )
                            logger.warning(
                                "JobRunner: worktree creation failed for %s: %s",
                                delegation.delegation_id, exc,
                            )
                            try:
                                trace.append("worktree_failed", {"error": err})
                            except Exception:  # noqa: BLE001
                                pass
                            await store.update(
                                delegation.delegation_id,
                                output="",
                                error=err,
                            )
                            await self._transition(
                                delegation, store, trace, "failed",
                                completed_at=datetime.now(), error=err,
                            )
                            return
                        worktree_path = Path(worktree_info.path)
                        worktree_created = True
                        delegation.worktree_path = str(worktree_path)
                        delegation.branch = worktree_info.branch
                        await store.update(
                            delegation.delegation_id,
                            worktree_path=str(worktree_path),
                            branch=worktree_info.branch,
                        )
                        trace.append(
                            "worktree_created",
                            {
                                "worktree": str(worktree_path),
                                "branch": worktree_info.branch,
                            },
                        )
                    delegation.worktree_owned = worktree_owned
                    try:
                        await store.update(
                            delegation.delegation_id,
                            worktree_owned=worktree_owned,
                        )
                    except Exception:  # noqa: BLE001
                        pass
                    await self._record_base_commit(
                        delegation, store, trace, project_dir
                    )
                    if not await self._capture_task_snapshot(
                        delegation,
                        trace,
                        "before",
                        created=worktree_created,
                    ):
                        await self._transition(
                            delegation,
                            store,
                            trace,
                            "failed",
                            completed_at=datetime.now(),
                            error="worktree snapshot unavailable",
                        )
                        return
                from sweave.runtime.specialist_store import ModelRef

                model_ref: ModelRef | None = None
                if delegation.model:
                    model_ref = delegation.model_ref()
                # Step 4: transient per-task harness override (popped —
                # each delegation consumes its own) + engine-turn
                # context for the permission map.
                harness_override = self._harness_overrides.pop(
                    delegation.delegation_id, None
                )
                permission_roots = None
                if self.permission_roots_resolver is not None:
                    try:
                        permission_roots = self.permission_roots_resolver(
                            delegation.project_name
                        )
                    except Exception:  # noqa: BLE001 — fail-safe map
                        permission_roots = None
                # The task's own tree is always an allowed root (its
                # designated work area, whatever the base). This also
                # covers override bases outside the project, which the
                # built-in worktrees glob would otherwise miss.
                if delegation.kind != "chat" and delegation.worktree_path:
                    permission_roots = [
                        str(delegation.worktree_path),
                        *(permission_roots or []),
                    ]
                # Live child forwarding (view plan Amendment
                # 2026-09-16, step 4c-backend): the runtime honors
                # on_chunk / on_reasoning / on_tool on BOTH harnesses
                # but JobRunner used to pass none, so nothing ticked
                # mid-turn (the specialist-card/Children freeze).
                # Additive WS names (locked): specialist.delta /
                # specialist.thinking / specialist.tool — same
                # shapes as the chat twins but keyed by the CHILD
                # delegation_id (no session_id: a child turn belongs
                # to its parent chat via the record, not a Session
                # bubble; chat consumers were never affected). Text/
                # thinking coalesce on child-keyed coalescers (same
                # doctrine as the chat loop); tool events ride one
                # per transition (tiny volume) with a 100-new-calls
                # cap. The poll fallback (UI, running/queued) is the
                # other live half — these events make mid-turn tails
                # fresher than the poll alone. Never fails the turn.
                _did = delegation.delegation_id
                _coalescers: list = []

                async def _pub(event: str, data: dict) -> None:
                    try:
                        await self._publish(event, data)
                    except Exception as pub_err:
                        logger.warning(
                            "JobRunner: %s publish failed for %s: %s",
                            event, _did, pub_err,
                        )

                from sweave.chat.streaming import ChatDeltaCoalescer

                async def _emit_delta(text: str) -> None:
                    await _pub(
                        "specialist.delta", {"delegation_id": _did, "text": text}
                    )

                async def _emit_thinking(text: str) -> None:
                    await _pub(
                        "specialist.thinking", {"delegation_id": _did, "text": text}
                    )

                text_coalescer = ChatDeltaCoalescer(
                    emit=_emit_delta, flush_interval_ms=200, char_threshold=64
                )
                text_coalescer.start()
                thinking_coalescer = ChatDeltaCoalescer(
                    emit=_emit_thinking, flush_interval_ms=200, char_threshold=64
                )
                thinking_coalescer.start()
                _coalescers.extend([text_coalescer, thinking_coalescer])

                _tool_order: list[str] = []

                async def _on_chunk(text: str) -> None:
                    text_coalescer.push(text)

                async def _on_reasoning(text: str) -> None:
                    thinking_coalescer.push(text)

                async def _on_tool(event: dict) -> None:
                    try:
                        from sweave.chat.tools import (
                            MAX_TOOLS_PER_MESSAGE,
                            compact_tool_record,
                        )

                        row = compact_tool_record(event, round=0)
                    except Exception:
                        return
                    call_id = str(row.get("callID") or "")
                    if not call_id:
                        return
                    if call_id not in _tool_order:
                        if len(_tool_order) >= MAX_TOOLS_PER_MESSAGE:
                            return
                        _tool_order.append(call_id)
                    # Seen rows re-publish (latest-status-wins per
                    # callID: the row carries the newest status); the
                    # cap only bounds NEW callIDs.
                    await _pub(
                        "specialist.tool",
                        {"delegation_id": _did, "tool": dict(row)},
                    )

                async def _close_forwarding() -> None:
                    for c in _coalescers:
                        try:
                            await c.close_and_flush()
                        except Exception:
                            pass

                async def _persist_session_binding(sid: str) -> None:
                    # Stop-button fix (incident 2026-09-17): the
                    # session id must reach the STORE at bind time,
                    # not settle — cancel reads the record mid-run.
                    # Field-only write under the store lock; status
                    # and result fields are untouched.
                    try:
                        bound_store = await self._store_for(delegation)
                        await bound_store.update(
                            delegation.delegation_id,
                            engine_session_id=sid,
                        )
                    except Exception as _bind_err:  # noqa: BLE001 — best-effort
                        # Hygiene B6: trace the failure (same
                        # session_bind_failed vocabulary as the
                        # runtime sites) — a silent drop here is the
                        # next Stop-button incident.
                        try:
                            trace.append(
                                "session_bind_failed",
                                {
                                    "error": (
                                        f"{type(_bind_err).__name__}: "
                                        f"{_bind_err}"
                                    ),
                                    "delegation_id": delegation.delegation_id,
                                },
                            )
                        except Exception:  # noqa: BLE001
                            pass

                # Specialist session binding: per (owning Session,
                # specialist), resolved through the seam the AppState
                # wires over Session.specialist_sessions. Chat turns
                # are excluded on purpose — the orchestrator's context
                # belongs to Session.orchestrator_session_id and is
                # bound by the ChatLoop, which drives those turns.
                _spec_binding: tuple[Callable[[], str | None], Callable[[str], None]] | None = None
                if delegation.kind != "chat":
                    _spec_binding = await self._session_binding(
                        delegation, specialist.name
                    )
                    try:
                        trace.append(
                            "session_binding_resolved"
                            if _spec_binding is not None
                            else "session_binding_absent",
                            {
                                "specialist": specialist.name,
                                "reason": (
                                    ""
                                    if _spec_binding is not None
                                    else "no_owning_session"
                                ),
                            },
                        )
                    except Exception:  # noqa: BLE001
                        pass

                # A task submitted without a model (the review backstop,
                # fix rounds) runs on the specialist's own model; record
                # it so the record names what ran and stats can price it
                # (slash-commands run 2: the backstop reviewer had no
                # model, so its cost read as unknown).
                if not delegation.model and model_ref is None:
                    from sweave.runtime.specialist_store import model_ref_string

                    _sref = getattr(specialist, "model_ref", None)
                    resolved = model_ref_string(_sref)
                    _svariant = (_sref or {}).get("variant")
                    if resolved:
                        try:
                            await store.update(
                                delegation.delegation_id, model=resolved, variant=_svariant
                            )
                            delegation.model = resolved
                            delegation.variant = _svariant
                        except Exception:  # noqa: BLE001 — a label, never fail the run
                            pass

                async def _attempt():
                    # One attempt: same tree, resumed session on
                    # re-runs (nothing is re-created — worktree +
                    # session binding happen once, above).
                    try:
                        return await self._bounded_turn(
                            self.specialist_runtime.run(
                                specialist=specialist,
                                delegation=delegation,
                                worktree_path=worktree_path,
                                message=delegation.task,
                                trace=trace,
                                model_ref=model_ref,
                                harness=harness_override,
                                project_dir=project_dir,
                                permission_roots=permission_roots,
                                max_retries=self._turn_retries_for(delegation),
                                project_harness_default=self._project_harness_for(
                                    delegation
                                ),
                                session_id_getter=(
                                    _spec_binding[0] if _spec_binding else None
                                ),
                                session_id_setter=(
                                    _spec_binding[1] if _spec_binding else None
                                ),
                                # One clock owner (supervisor step 1):
                                # the same budget the outer wait enforces
                                # rides into the engine attempt — the
                                # inner clocks must never hold an
                                # independent value.
                                turn_timeout=self._turn_budget_for(delegation),
                                # Live child forwarding (view step 4c):
                                # child-id keyed, additive events only.
                                on_chunk=_on_chunk,
                                on_reasoning=_on_reasoning,
                                on_tool=_on_tool,
                                # Bind-time session persist (Stop fix).
                                on_session_bound=_persist_session_binding,
                            ),
                            delegation,
                            trace,
                            budget_override=self._turn_budget_for(delegation),
                        )
                    finally:
                        await _close_forwarding()

                async def _pulsed_rerun_gate(failure_error: str) -> str | None:
                    """Keep/stop/gone for a pulsed-but-dead turn, or
                    None to fail fast as before.

                    Supervisor step 2 (incident f774d84b): a turn
                    that pulsed within the beacon window but still
                    failed gets a human decision (re-run on keep —
                    same tree, resumed session — or stop), never an
                    automatic retry. Every such death asks again
                    (A3b, user ruling 2026-11-23); a question still
                    PENDING (other than a notice) blocks a new one —
                    _ask_pulsed_rerun enforces the same slot guard.
                    """
                    if self._soft_store() is None:
                        return None
                    try:
                        existing = await self._soft_record(delegation)
                    except Exception:  # noqa: BLE001
                        existing = None
                    # Slot rule (A3b, ruling 4 "any trip resumes the
                    # same session"): only a LIVE human ask blocks.
                    # A pending notice for the orchestrator does not
                    # (it rides the new record), and an ANSWERED
                    # earlier question (a soft-limit keep, a ceiling
                    # keep) is history, not a slot: reading it as
                    # "already asked" made every later trip fail with
                    # nobody asked. One re-run per attempt loop is
                    # bounded by the human: every pulsed death asks.
                    from sweave.runtime.escalation import is_pending_notice

                    if (
                        existing is not None
                        and existing.get("status") == "pending"
                        and not is_pending_notice(existing)
                    ):
                        return None
                    pulsed = self._last_pulse(trace)
                    if pulsed is None or pulsed[0] > self.BEACON_WINDOW_SECONDS:
                        return None
                    age, desc = pulsed
                    filed = await self._ask_pulsed_rerun(
                        delegation, trace, failure_error, age, desc
                    )
                    if not filed:
                        return None
                    return await self._await_soft_verdict(delegation)

                from sweave.tools import DelegationResult

                # Attempt loop (supervisor step 2, widened by A3b): one
                # normal attempt plus a human-approved re-run per keep
                # on a pulsed failure (incident f774d84b). Every pulsed
                # death asks again, like the ceiling (user ruling
                # 2026-11-23): the human, not a counter, is the bound;
                # only a still-pending question blocks a new one (the
                # slot guard in _pulsed_rerun_gate). The shared
                # tail below (saver + persist + transition +
                # review-request + bundle) runs exactly once with the
                # final result. The legacy path below keeps its own
                # single attempt (out of scope).
                pulsed_keeps = 0
                ceiling_keeps = 0
                result: Any = None
                while True:
                    ok, output = await _attempt()
                    if not ok:
                        stopped = output == USER_STOPPED
                        timeout_text = (
                            f"turn_timeout_exceeded_"
                            f"{self._turn_budget_label_for(delegation)}s"
                        )
                        if not stopped:
                            rerun_verdict = await _pulsed_rerun_gate(timeout_text)
                            if rerun_verdict == "keep":
                                # Keep = a fresh attempt on the same
                                # tree + resumed session (fail loud
                                # stands: the human explicitly re-ran,
                                # nothing auto-retried).
                                pulsed_keeps += 1
                                trace.append(
                                    "turn_soft_keep_rerun",
                                    {"attempt": pulsed_keeps + 1},
                                )
                                continue
                            if rerun_verdict == "stop":
                                # Human stopped it: the existing
                                # stopped taxonomy (not timeout text).
                                output = USER_STOPPED
                                stopped = True
                        turn_timeout_raw = self._turn_budget_raw_for(delegation)
                        result = DelegationResult(
                            success=False,
                            agent=delegation.agent,
                            task_id=delegation.task_id,
                            output="",
                            error=(
                                "turn_stopped_by_user"
                                if stopped
                                else timeout_text
                            ),
                        )
                        trace.append("turn_timeout", {"timeout": turn_timeout_raw})
                        break
                    result = DelegationResult(
                        success=True,
                        agent=delegation.agent,
                        task_id=delegation.task_id,
                        output=output,
                        error=None,
                    )
                    # Honest failure states (2026-09-10 ruling: failed children
                    # must not masquerade as review). The SpecialistRuntime's
                    # in-band error contract returns a wire death as a
                    # "[chat error: ...]" string with no exception; the chat
                    # loop knows that prefix, but a CHILD delegation arriving
                    # through this runner was stored as output with success ->
                    # review / error=None (the APIError only ever visible in
                    # the trace file). Detect the sentinel HERE, at the single
                    # convergence point of both agent paths, and convert it to
                    # a truthful failed record: error text on the row, status
                    # failed, empty output.
                    _sentinel_output = (
                        (result.output or "") if isinstance(result.output, str) else ""
                    )
                    if result.success and _sentinel_output.lstrip().startswith(
                        "[chat error:"
                    ):
                        wire_error = _sentinel_output.strip()
                        ceiling_verdict = await self._ceiling_hold(
                            delegation, trace, wire_error
                        )
                        if ceiling_verdict == "keep":
                            # Human-approved continuation: another full
                            # window on the same tree + resumed
                            # session. Unlike the pulsed one-shot,
                            # every ceiling hit re-asks — the human,
                            # not a counter, is the bound.
                            ceiling_keeps += 1
                            trace.append(
                                "turn_ceiling_keep_rerun",
                                {"keep_n": ceiling_keeps},
                            )
                            continue
                        if ceiling_verdict == "stop":
                            # Already asked: skip the pulsed gate
                            # (never ask twice) and fail stopped.
                            result = DelegationResult(
                                success=False,
                                agent=delegation.agent,
                                task_id=delegation.task_id,
                                output="",
                                error="turn_stopped_by_user",
                            )
                            trace.append(
                                "wire_death_recorded",
                                {"error": "turn_stopped_by_user"},
                            )
                            break
                        rerun_verdict = await _pulsed_rerun_gate(wire_error)
                        if rerun_verdict == "keep":
                            pulsed_keeps += 1
                            trace.append(
                                "turn_soft_keep_rerun",
                                {"attempt": pulsed_keeps + 1},
                            )
                            continue
                        if rerun_verdict == "stop":
                            wire_error = "turn_stopped_by_user"
                        result = DelegationResult(
                            success=False,
                            agent=delegation.agent,
                            task_id=delegation.task_id,
                            output="",
                            error=wire_error,
                        )
                        trace.append(
                            "wire_death_recorded",
                            {"error": wire_error},
                        )
                    break
                # Persist the Specialist CONFIG record (the runtime
                # no longer mutates it — the session id it used to
                # carry now lives on Session.specialist_sessions, bound
                # at dispatch time, so nothing here is load-bearing for
                # context any more). Best-effort: a saver failure is
                # logged, never raised -- the delegation result stands
                # on its own.
                #
                # Seed-scope views are NEVER persisted: writing one
                # would materialise a global/project shadow copy
                # that hides the seed via resolution shadowing
                # (2026-09-09: seed `backend-specialist` vanished
                # behind an auto-saved global of the same name).
                if self.specialist_saver is not None and specialist.scope != "seed":
                    try:
                        self.specialist_saver(specialist, delegation.project_name)
                    except Exception as saver_err:  # noqa: BLE001
                        logger.warning(
                            "JobRunner: specialist_saver failed for %s: %s",
                            specialist.name, saver_err,
                        )
                from sweave.tools import DelegationResult

            else:
                # Legacy path: wrap the call in wait_for directly.
                # delegate_tool.execute is async (returns a
                # coroutine), so wait_for times the call. The
                # returned DelegationResult becomes the value of
                # the await expression.
                from sweave.tools import DelegationResult

                ok, legacy_result = await self._bounded_turn(
                    self.delegate_tool.execute(
                        agent=delegation.agent,
                        task=delegation.task,
                        model=delegation.model or None,
                        task_id=delegation.task_id,
                    ),
                    delegation,
                    trace,
                )
                if not ok:
                    stopped = legacy_result == USER_STOPPED
                    result = type("R", (), {
                        "success": False, "output": "",
                        "error": (
                            "turn_stopped_by_user"
                            if stopped
                            else f"turn_timeout_exceeded_{self.turn_timeout}s"
                        ),
                        "agent": delegation.agent,
                    })()
                else:
                    result = legacy_result

            # Honest failure states (2026-09-10 ruling: failed children
            # must not masquerade as review). Runtime-path sentinels
            # were already converted inside the attempt loop above
            # (with the pulsed-rerun gate); this block covers the
            # legacy path, which keeps its single attempt and fails
            # straight. The SpecialistRuntime's in-band error contract
            # returns a wire death as a "[chat error: ...]" string with
            # no exception; the chat loop knows that prefix, but a CHILD
            # delegation arriving through this runner was stored as
            # output with success -> review / error=None (the APIError
            # only ever visible in the trace file). Detect the sentinel
            # HERE, at the single convergence point of both agent paths,
            # and convert it to a truthful failed record: error text on
            # the row, status failed, empty output.
            _sentinel_output = (
                (result.output or "") if isinstance(result.output, str) else ""
            )
            if result.success and _sentinel_output.lstrip().startswith(
                "[chat error:"
            ):
                wire_error = _sentinel_output.strip()
                result = DelegationResult(
                    success=False,
                    agent=delegation.agent,
                    task_id=delegation.task_id,
                    output="",
                    error=wire_error,
                )
                trace.append(
                    "wire_death_recorded",
                    {"error": wire_error},
                )

            # Persist result + transition. The engine session id the
            # runtime resolved in run() rides the same write (M2.1
            # follow-up: per-delegation display + forensics).
            await store.update(
                delegation.delegation_id,
                output=result.output or "",
                error=result.error,
                engine_session_id=getattr(delegation, "engine_session_id", None),
            )
            # M1.3 step 4: on stream success the delegation enters
            # 'review' (not 'done') -- human / cross-review promotes to
            # 'done' in M1.4. Failure modes (turn timeout, error from
            # the agent) still go straight to 'failed'.
            #
            # M1.6 step 3: parent gating. A delegation with children
            # (any other delegation whose parent_task_id points at
            # it) cannot leave the running-equivalent state until
            # ALL its children reach a terminal state. The gate
            # blocks the transition; once the children settle, the
            # parent advances to the same outcome it would have hit
            # without children (review on success, failed on
            # failure). This is a non-blocking poll: we sleep a
            # short interval and re-check; the per-turn timeout
            # bounds the wait so a misbehaving child can't wedge
            # the parent forever.
            if result.success:
                final_status = "review"
            else:
                final_status = "failed"

            # Parent gating: if this delegation is a parent (i.e. some
            # other delegation's parent_task_id == this delegation's id),
            # wait for all children to reach a terminal state. The
            # wait is bounded by self.turn_timeout so a wedged child
            # can't stall the parent forever.
            if final_status != "failed":
                await self._wait_for_children(
                    delegation,
                    store,
                    trace,
                    budget=self._turn_budget_for(delegation),
                )
            # M2.1 step 4: on the success branch (landing in
            # ``review``), attach the review-request record + a
            # ``review_requested`` trace event. The failure branch
            # attaches nothing (failed work has nothing to review).
            # M2.1 follow-up §A step 1: entering ``review`` also sets
            # ``needs_attention`` (a review awaits human promotion, so
            # it joins the attention surfaces) + a sourced
            # ``attention_flag`` trace event.
            if final_status == "review":
                review_request = build_review_request(delegation)
                await store.update(
                    delegation.delegation_id,
                    review_request=review_request,
                    needs_attention=True,
                )
                trace.append(
                    "review_requested",
                    {
                        "delegation_id": delegation.delegation_id,
                        "reviewer_hint": review_request["reviewer_hint"],
                    },
                )
                trace.append(
                    "attention_flag",
                    {
                        "delegation_id": delegation.delegation_id,
                        "value": True,
                        "source": "review_entry",
                    },
                )
                # REVIEW Phase 1 step 1: capture the transition-time
                # review bundle synchronously (the worktree may move
                # on; later is never). Never fails the transition:
                # capture errors degrade to a pointer-less record +
                # a traced reason.
                await self._capture_review_bundle(
                    delegation, store, trace
                )
            trace.append(
                "output_chunk" if result.success else "error",
                {
                    "output_len": len(result.output or ""),
                    "agent": result.agent,
                },
            )
            await self._transition(
                delegation,
                store,
                trace,
                final_status,
                completed_at=datetime.now(),
            )
        except asyncio.CancelledError:
            if delegation.delegation_id in self._user_cancelled:
                # Owned by cancel_subtree (single writer): the subtree
                # pass already transitioned + traced; just propagate.
                raise
            await self._transition(
                delegation, store, trace, "failed", error="cancelled",
                completed_at=datetime.now(),
            )
            raise
        except Exception as e:  # noqa: BLE001
            logger.exception("Delegation %s failed", delegation.delegation_id)
            await store.update(
                delegation.delegation_id, error=f"{type(e).__name__}: {e}"
            )
            await self._transition(
                delegation,
                store,
                trace,
                "failed",
                error=str(e),
                completed_at=datetime.now(),
            )
        finally:
            trace.close()

    # ------------------------------------------------------------------
    # State transitions
    # ------------------------------------------------------------------

    async def _wait_for_children(
        self,
        delegation: Delegation,
        store: Any,
        trace: TraceLog,
        budget: float | None = None,
    ) -> None:
        """M1.6 step 3: parent gating (M2.1 step 5: wait-set-scoped).
        Wait until every JOIN-SET child (``blocking == True``) whose
        ``parent_task_id`` equals this delegation's id reaches a
        join-settled state — the shared ``JOIN_SETTLED_STATUSES``
        rule (``done``/``failed``/``review``), same as the ChatLoop
        synthesis join. ``blocking=false`` children are
        fire-and-forget: they never gate (named once in a
        ``wait_set_scoped`` trace event so the skip is auditable).
        An empty join set (leaf, or all fire-and-forget) returns
        immediately. ``review`` counts as settled: promotion is
        explicit and may lag, so a never-promoted child must not
        wedge its parent (the :898 fix — pre-M2.1 only
        ``done``/``failed`` settled, wedging the parent until
        ``turn_timeout``).

        The wait is bounded by the delegation's budget (explicit
        ``budget`` arg, else the per-delegation overlay, else the
        runner singleton as final fallback) so a stuck join-set child
        can't wedge the parent forever -- if the timeout hits we proceed and the
        parent transitions normally; the late-arriving child is
        silently absorbed (the parent's record is the audit
        source-of-truth for the chain). One exception (soft-cap
        ruling 2026-09-16): a join child with a PENDING escalation
        holds the gate open (deadline slides, ``wait_join_held``
        traced once) — no timer abandons an unanswered question.

        ``store`` is the per-project store that owns the parent's
        record. We use the same store's ``list()`` to enumerate
        children, then re-read the latest status. The polling
        interval is 250ms (responsive enough for the UI without
        hammering the disk).
        """
        # Hygiene B6: the gate honors the delegation's own budget
        # (project overlay via _turn_budget_for), not the runner
        # singleton — a 900s-budget project waited 4h here (apparent
        # wedge), a long-budget one timed out early with the blame on
        # the wrong budget. Invalid/absent falls back to the
        # singleton (legacy/tests).
        try:
            gate_budget = (
                float(budget)
                if budget is not None
                and not isinstance(budget, bool)
                and float(budget) > 0
                else self._turn_budget_for(delegation)
            )
        except Exception:  # noqa: BLE001
            gate_budget = self.turn_timeout
        deadline = asyncio.get_running_loop().time() + gate_budget
        poll_interval = 0.25
        children_found = False
        scoped_logged = False
        held_logged = False
        while True:
            all_children = [
                r for r in store.list()
                if r.parent_task_id == delegation.delegation_id
            ]
            join = [r for r in all_children if in_join_set(r)]
            skipped = [r for r in all_children if not in_join_set(r)]
            if join:
                children_found = True
            if skipped and not scoped_logged:
                # Audit the scoping once per wait (the skip is always
                # visible; never silently absorbed).
                trace.append(
                    "wait_set_scoped",
                    {
                        "parent": delegation.delegation_id,
                        "joined": [r.delegation_id for r in join],
                        "skipped": [r.delegation_id for r in skipped],
                    },
                )
                scoped_logged = True
            if not join and not children_found:
                # No join-set children ever existed (e.g. a leaf
                # delegation, or all fire-and-forget). No gate needed.
                return
            if children_found and all(is_join_settled(r.status) for r in join):
                # All join-set children settled -- parent can advance.
                trace.append(
                    "children_settled",
                    {
                        "parent": delegation.delegation_id,
                        "count": len(join),
                        "done": sum(1 for r in join if r.status == "done"),
                        "failed": sum(1 for r in join if r.status == "failed"),
                        "review": sum(1 for r in join if r.status == "review"),
                    },
                )
                return
            held = await self._join_hold_ids(join)
            if held:
                # A joined child awaits a human answer: hold the
                # gate open (the deadline slides by the slice just
                # waited — the same hold rule as _bounded_turn).
                # Never abandon a join over an unanswered question.
                if not held_logged:
                    trace.append(
                        "wait_join_held",
                        {
                            "parent": delegation.delegation_id,
                            "held": held,
                        },
                    )
                    held_logged = True
                deadline += poll_interval
            now = asyncio.get_running_loop().time()
            if now >= deadline:
                trace.append(
                    "children_settle_timeout",
                    {
                        "parent": delegation.delegation_id,
                        "count": len(join),
                        "timeout": gate_budget,
                    },
                )
                logger.warning(
                    "JobRunner: parent %s children-settle timeout after %ss",
                    delegation.delegation_id,
                    gate_budget,
                )
                return
            await asyncio.sleep(poll_interval)

    async def _record_base_commit(
        self,
        delegation: Delegation,
        store: Any,
        trace: TraceLog,
        project_dir: Path | None,
    ) -> None:
        """Record the commit the work starts from (v17 ``base_commit``).

        The one writer of the field: HEAD of the tree the delegation
        works in (its worktree, else the project dir), taken once, when
        the tree is resolved and before the specialist runs. A retry
        keeps the first value, so the review covers every attempt. The
        review bundle diffs against it, so work the specialist commits
        is reviewed too. Not a repo: stays None (the bundle keeps its
        older scopes). Never raises.
        """
        if delegation.kind == "chat" or delegation.base_commit:
            return
        tree = delegation.worktree_path or project_dir
        if not tree:
            return
        try:
            sha = await asyncio.to_thread(head_commit, Path(tree))
        except Exception:  # noqa: BLE001
            sha = None
        if not sha:
            return
        delegation.base_commit = sha
        try:
            await store.update(delegation.delegation_id, base_commit=sha)
            trace.append("base_commit", {"commit": sha, "tree": str(tree)})
        except Exception:  # noqa: BLE001
            pass

    async def _capture_review_bundle(
        self, delegation: Delegation, store: Any, trace: TraceLog
    ) -> None:
        """Capture the transition-time review bundle (Phase 1 step 1).

        Builds the diff material, persists
        ``{project}/.sweave/reviews/{id}.diff``, and stores the
        ``review_bundle`` pointer on the record. Degraded captures
        (worktree gone, not a repo, no base) store a pointer WITHOUT
        a file (``path`` None, ``scope`` ``missing:<reason>``) so the
        detail surface can say why. Never raises — a capture error
        degrades the same way with ``scope`` ``missing:capture_error``.
        """
        try:
            manifest = delegation.manifest
            manifest = manifest if isinstance(manifest, dict) else {}
            touched = manifest.get("files_touched")
            project_dir = self._project_dir_for(delegation)
            bundle = build_review_bundle(
                delegation_id=delegation.delegation_id,
                worktree_path=delegation.worktree_path,
                manifest_files=(
                    list(touched)
                    if isinstance(touched, list)
                    else None
                ),
                project_dir=project_dir,
                base_commit=delegation.base_commit,
            )
            if bundle["scope"].startswith("missing"):
                await store.update(
                    delegation.delegation_id,
                    review_bundle={
                        "path": None,
                        "bytes": 0,
                        "truncated": False,
                        "scope": bundle["scope"],
                    },
                )
                trace.append(
                    "review_bundle_degraded",
                    {
                        "delegation_id": delegation.delegation_id,
                        "scope": bundle["scope"],
                    },
                )
                return
            art_path, nbytes = write_bundle_artifact(
                project_dir=project_dir,
                delegation_id=delegation.delegation_id,
                agent=delegation.agent,
                bundle=bundle,
            )
            try:
                rel = art_path.relative_to(project_dir).as_posix()
            except ValueError:
                rel = str(art_path)
            await store.update(
                delegation.delegation_id,
                review_bundle={
                    "path": rel,
                    "bytes": nbytes,
                    "truncated": bool(bundle["truncated"]),
                    "scope": bundle["scope"],
                },
            )
            trace.append(
                "review_bundled",
                {
                    "delegation_id": delegation.delegation_id,
                    "scope": bundle["scope"],
                    "bytes": nbytes,
                    "truncated": bool(bundle["truncated"]),
                    "files": len(bundle.get("files", [])),
                    "redactions": bundle.get("redactions", 0),
                },
            )
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "JobRunner: review bundle capture failed for %s: %s",
                delegation.delegation_id, e,
            )
            try:
                await store.update(
                    delegation.delegation_id,
                    review_bundle={
                        "path": None,
                        "bytes": 0,
                        "truncated": False,
                        "scope": "missing:capture_error",
                    },
                )
                trace.append(
                    "review_bundle_degraded",
                    {
                        "delegation_id": delegation.delegation_id,
                        "scope": "missing:capture_error",
                        "error": f"{type(e).__name__}: {e}",
                    },
                )
            except Exception:  # noqa: BLE001
                pass

    async def _transition(
        self,
        delegation: Delegation,
        store: Any,
        trace: TraceLog,
        new_status: str,
        *,
        started_at: Any = None,
        completed_at: Any = None,
        error: str | None = None,
    ) -> None:
        updates: dict[str, Any] = {"status": new_status}
        if started_at is not None:
            updates["started_at"] = started_at
        if completed_at is not None:
            updates["completed_at"] = completed_at
        if error is not None:
            updates["error"] = error
        await store.update(delegation.delegation_id, **updates)
        trace.append("status_changed", {"status": new_status, "agent": delegation.agent})
        await self._publish(
            "delegation.status_changed",
            {
                "delegation_id": delegation.delegation_id,
                "status": new_status,
                "agent": delegation.agent,
                "task_id": delegation.task_id,
            },
        )
        # M1.6 step 2: notify the DelegationManager when the delegation
        # settles so the per-chain reservations free up. The predicate is
        # ``is_join_settled`` (done / failed / review), the SAME rule the
        # join and the parent gate use — a second, narrower vocabulary here
        # meant a *successful* delegation (which lands in review) never
        # released, so the orchestrator could defer to a specialist only
        # once per turn and the second attempt came back "loop detected"
        # while nothing was looping. Best-effort; the state is per-process,
        # so a missed call affects only this process's view of the chain
        # (the persisted record is the source of truth). The in-memory
        # status is set first so downstream readers (manager, worktree
        # removal) see the settled state even without a manager wired.
        if is_join_settled(new_status):
            try:
                delegation.status = new_status
            except Exception:  # noqa: BLE001
                pass
        if is_join_settled(new_status) and self.delegation_manager is not None:
            try:
                self.delegation_manager.record_settled(delegation)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "JobRunner: delegation_manager.record_settled failed for %s",
                    delegation.delegation_id,
                    exc_info=True,
                )
        if new_status == "review" and self.review_entered is not None:
            try:
                await self.review_entered(delegation, store)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "JobRunner: review_entered hook failed for %s",
                    delegation.delegation_id,
                    exc_info=True,
                )
        # Worktree isolation lifecycle: the task tree is removed at
        # settle (done/failed) — review keeps its tree for human
        # inspection; the branch is always kept. Centralized here so
        # normal, timeout and cancel paths converge (best-effort,
        # never fails the settled state).
        if new_status in {"done", "failed"}:
            if not await self._capture_task_snapshot(delegation, trace, "after"):
                await self._remove_task_worktree(delegation, trace)
                return
            await self._remove_task_worktree(delegation, trace)

    async def _publish(self, event: str, data: dict[str, Any]) -> None:
        if self.event_bus is not None:
            await self.event_bus.publish(event, data)
