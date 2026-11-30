"""Sweave web server entry point.

Top-level wiring only. Routes live in :mod:`sweave.web.routers`; the long-lived
service objects live on :class:`sweave.web.state.AppState` and are constructed
in the ``lifespan`` hook. This module owns:

* the FastAPI ``app`` instance (``build_app()``)
* the lifespan context (loads config, projects, dynamic agents)
* the SPA routes (index, /agents, /tasks, /worktrees, /memory, /settings)
* the static file mount
* the ``/ws`` WebSocket endpoint (broadcast on the unified event bus)

Route definitions were split out in M1.prep step 2; see ``sweave/web/routers``.
"""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import jinja2
from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from sweave.config.manager import ConfigManager
from sweave.projects import project_manager
from sweave.web.auth import SweaveAuthMiddleware
from sweave.web.deps import get_state as _get_state  # re-exported below as get_state
from sweave.web.state import AppState

logger = logging.getLogger(__name__)

# Re-export the dependency for routers that import ``sweave.web.server.get_state``.
get_state = _get_state


async def _recover_interrupted_delegations(
    delegation_stores, project_manager
) -> int:
    """Boot recovery for delegations orphaned by a previous run.

    A server crash/restart leaves every non-terminal delegation
    (``running``/``queued``) stale on disk: the coroutine driving it
    died with the process. Called from the lifespan BEFORE any turn
    can be accepted, so anything non-terminal in the persisted stores
    is by definition from a previous process. Chat delegations keep
    the partial ``output`` the streaming coalescer persisted, so the
    already-streamed text survives the restart (surfaced on the
    failed record; the UI shows a clear "interrupted" turn instead of
    a phantom active one).

    Returns the number of records recovered (for the boot log).
    """
    project_dirs: list[Path] = [
        Path(p.path) for p in project_manager.list_projects()
    ]
    # The fallback store (chat sessions created without a project) is
    # anchored at ~/.sweave, matching the loop's project_dir_resolver
    # fallback.
    project_dirs.append(Path.home() / ".sweave")
    recovered = 0
    for dir_path in project_dirs:
        try:
            store = await delegation_stores.for_project(dir_path)
            recovered += await store.recover_interrupted()
        except Exception as e:  # noqa: BLE001
            logger.warning(
                "Boot recovery: could not recover %s: %s", dir_path, e
            )
    return recovered


def _add_child_to_session(child, project_manager) -> None:
    """UI v1 compat bridge: add *child* to its parent session and persist.

    The JobRunner calls this on every delegation submit. If the
    parent session can't be resolved (e.g. an orchestrator that
    hasn't created a session yet) the bridge write is a no-op —
    the delegation still stands on its own in the per-project store
    and the UI's R4 children-reads-delegations path will surface it.

    Defined at module level (rather than inside the lifespan) so the
    closure is reusable and easy to mock in tests.
    """
    parent = project_manager.get_session_meta(child.parent_session_id)
    if parent is None:
        return
    # Re-attach the existing child if a re-submit happened (idempotency:
    # a duplicate bridge write shouldn't create a second ChildSession).
    for existing in parent.children:
        if existing.id == child.id:
            return
    parent.children.append(child)
    project_manager.save_session(parent)


# ============================================================================
# Jinja templates (kept for any server-rendered fallback pages)
# ============================================================================

_jinja_env = jinja2.Environment(
    loader=jinja2.FileSystemLoader("sweave/web/templates"),
    autoescape=True,
    enable_async=False,
    cache_size=-1,
)


def render_template(template_name: str, context: dict) -> str:
    template = _jinja_env.get_template(template_name)
    return template.render(context)


def _project_dir_for_config(project_manager: Any, project_name: str | None) -> Any:
    """Project name -> project dir for task-scoped resolution.

    Two-file config ruling: the delegation's/session's own project
    names the store; the UI-focused active project is only the
    fallback for un-scoped tasks (project_name None). Returns None
    when neither resolves (callers treat None as global scope).
    """
    try:
        if project_name:
            proj = project_manager.get_project(project_name)
            if proj is not None:
                return proj.path
        active = project_manager.get_active_project()
        if active is not None:
            proj = project_manager.get_project(active.name)
            if proj is not None:
                return proj.path
    except Exception:  # noqa: BLE001
        pass
    return None


def _project_dir_for_name(project_manager: Any, project_name: str | None) -> Any:
    """Strict variant: the named project's dir, or None (no active
    fallback). For config-layer resolution, where falling back to
    another project's overlay would be a scope leak."""
    try:
        if project_name:
            proj = project_manager.get_project(project_name)
            if proj is not None:
                return proj.path
    except Exception:  # noqa: BLE001
        pass
    return None


def _specialist_session_binding(
    project_manager: Any,
    session_id: str,
    specialist_name: str,
) -> tuple[Any, Any] | None:
    """(getter, setter) over ``Session.specialist_sessions[specialist]``.

    The owner of a specialist's durable conversation, mirroring the
    orchestrator's ``Session.orchestrator_session_id`` seam in
    ``chat/loop.py``: the getter reads the live Session object, the
    setter writes the key and persists the meta. Returns None for an
    unknown Session — the caller then runs a fresh conversation, which
    is the safe direction.

    Deliberately meta-only (``get_session_meta``): a specialist binding
    must not fault a transcript off disk, and a 200-turn chat
    transcript is the largest thing in the store.
    """
    try:
        session = project_manager.get_session_meta(session_id)
    except Exception:  # noqa: BLE001
        return None
    if session is None:
        return None

    def _get() -> str | None:
        return session.specialist_sessions.get(specialist_name) or None

    def _set(new_id: str) -> None:
        session.specialist_sessions[specialist_name] = new_id
        project_manager.save_session(session)

    return _get, _set


def _worktree_base_for_name(
    config_manager: Any, project_manager: Any, project_name: str | None
) -> str | None:
    """Worktree base for one project: the record override, else the
    global ``config.git.worktree_base``. None when neither resolves
    (the runner defaults to ``{project}/.worktrees``)."""
    try:
        override: str | None = None
        if project_name:
            proj = project_manager.get_project(project_name)
            if proj is not None:
                override = proj.worktree_base or None
        if override:
            return override
        cfg = config_manager.get()
        base = (cfg.git.worktree_base or "").strip()
        return base or None
    except Exception:  # noqa: BLE001
        return None


# ============================================================================
# Lifespan: build AppState and attach to the app
# ============================================================================


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialise services on startup, clean up on shutdown."""
    from sweave.runtime.delegation_store import PerProjectDelegationStores
    from sweave.runtime.job_runner import JobRunner
    from sweave.runtime.subagent_store import SubAgentRunStore
    from sweave.version import process_build_stamp
    from sweave.web.events import WSEventBus

    # Pin which build this process loaded before anything can stamp a
    # record or a trace (sweave.version.process_build_stamp, read once).
    process_build_stamp()

    config_manager = ConfigManager()
    config_manager.load()
    project_manager.load()

    state = AppState.build(config_manager)
    state.event_bus = WSEventBus()
    state.delegation_stores = PerProjectDelegationStores()
    # Chat-turn crash recovery (client-refresh / server-restart
    # contract): before any turn can be accepted, mark every
    # non-terminal delegation record orphaned by the previous
    # process run as cleanly failed (chat delegations keep their
    # partial streamed `output`). No phantom "running" turns for a
    # freshly loaded UI.
    _recovered = await _recover_interrupted_delegations(
        state.delegation_stores, project_manager
    )
    if _recovered:
        logger.info(
            "Boot recovery: marked %d orphaned non-terminal delegation(s) "
            "as failed (interrupted by server restart)",
            _recovered,
        )
    # M1.13 cleanup (ruling 2026-09-11, ARCHIVE-not-delete): dead-scope
    # delegation archive sweep. Runs alongside the recovery reaper,
    # BEFORE any turn can be accepted, so no live delegation can race
    # it. Records whose project is no longer registered (deleted /
    # unregistered) or whose workdir is gone are marked ``archived``
    # in place (status + stats preserved, never deleted); per-project
    # aggregates are persisted to ~/.sweave/archived so the Children
    # tab's compact Archived group keeps its counts even after cleanup.
    from sweave.runtime.delegation_archive import (
        ArchiveIndexStore,
        sweep_archive_delegations,
    )

    state.archive_index = ArchiveIndexStore()
    _swept = await sweep_archive_delegations(
        state.delegation_stores,
        state.archive_index,
        fallback_dir=Path.home() / ".sweave",
    )
    if _swept["archived_records"]:
        logger.info(
            "Boot sweep: archived %d delegation(s) of dead project "
            "scopes (unregistered or deleted workdir); %d index "
            "entries refreshed",
            _swept["archived_records"],
            _swept["index_entries"],
        )
    state.subagent_runs = SubAgentRunStore()

    # M1.6 step 2: build the DelegationManager from the loaded config
    # BEFORE the JobRunner that consumes it. The v2 task endpoint runs
    # ``validate`` before delegating to the runner when
    # ``parent_task_id`` is set; the MCP ``defer`` tool also goes
    # through this gate (via /api/v2/tasks); the runner uses the same
    # manager to RELEASE reservations on terminal transitions.
    # 2026-10-06 audit: this construction used to sit ~215 lines
    # below the JobRunner, so the production runner held ``None`` for
    # the life of the process — routes committed reservations and
    # nothing ever released them (specialist-busy 409s until
    # restart). The wiring test in
    # tests/test_delegation_chain_release.py pins the agreement.
    from sweave.runtime.delegation_manager import DelegationManager

    state.delegation_manager = DelegationManager.from_config(config_manager.get())

    # M1.2 step 2: build the specialist resolver first so the JobRunner
    # can be wired with the specialist factory + saver closures below.
    from sweave.runtime.specialist_store import SpecialistResolver

    state.specialist_resolver = SpecialistResolver()
    state.delegate_tool.specialist_resolver = state.specialist_resolver

    state.job_runner = JobRunner(
        delegate_tool=state.delegate_tool,
        # Change-log Step 3b.1: child worktrees write the session's change
        # log, at the path the ProjectManager owns.
        change_log_dir_resolver=project_manager.change_log_dir,
        # JobRunner uses the per-project store registry; it picks a store
        # for the project on each delegation. M1.1 step 2.
        delegation_stores=state.delegation_stores,
        event_bus=state.event_bus,
        # Resolve project_name -> project.path via the singleton
        # ProjectManager. Returns None for unknown names (delegation
        # falls through to the global store at ~/.sweave/).
        project_dir_resolver=lambda name: (
            project_manager.get_project(name).path
            if project_manager.get_project(name) is not None
            else None
        ),
        # UI v1 compat bridge (M1.1 step 4): the runner hands us a
        # ChildSession, we add it to the parent session and persist.
        # R4 removes the bridge; until then, the Children tab keeps
        # rendering without any UI change.
        child_session_adder=lambda child: _add_child_to_session(
            child, project_manager
        ),
        # M1.2: resolve an agent name to a Specialist record
        # (project -> global -> seed). None = unknown name (the runner
        # falls back to a transient Specialist). Task scope, not focus
        # scope (two-file config ruling): the delegation's own project
        # names the project store; the active project is only the
        # fallback for un-scoped tasks.
        specialist_factory=lambda agent_name, project_name=None: (
            state.specialist_resolver.resolve(
                agent_name,
                project_dir=_project_dir_for_config(
                    project_manager, project_name
                ),
            )
        ),
        # M1.3 step 5: persist the Specialist CONFIG record back to
        # its store after each delegation. Best-effort; the store's own
        # atomic write contract applies. (It no longer carries a
        # session id — see session_bindings below.)
        specialist_saver=lambda specialist, project_name: (
            state.specialist_resolver.update(specialist, project_dir=(
                project_manager.get_project(project_name).path
                if project_name and project_manager.get_project(project_name) is not None
                else None
            ))
        ),
        # A specialist's durable engine session is owned by the chat
        # Session that dispatched it, keyed by specialist name
        # (Session.specialist_sessions) — the same owner and the same
        # unit as orchestrator_session_id, and for the same reason: a
        # ``scope="global"`` Specialist CONFIG record can only name one
        # project's conversation and hands it to every other project
        # (incident 2026-09-27, delegation 79031df02e7b). The runner
        # resolves delegation -> owning Session (chain root); we
        # resolve Session -> (getter, setter) here, because only the
        # ProjectManager can load and persist one.
        #
        # get_session_meta, not get_session: binding a specialist must
        # never fault a transcript off disk. Declining (None) is safe —
        # the runner treats it as "do not resume" and the turn gets a
        # fresh conversation.
        session_bindings=lambda session_id, specialist_name: (
            _specialist_session_binding(project_manager, session_id, specialist_name)
        ),
        # M1.6 step 2: the DelegationManager is wired in so the
        # runner can notify it on terminal transitions. The v2 task
        # endpoint already calls ``validate`` directly; this hook is
        # the *release* side (frees the per-chain cache so a new defer
        # in the same chain can pick a target that was previously
        # busy).
        delegation_manager=state.delegation_manager,
        # Per-turn cap from config (routing.turn_timeout_s, default
        # 1800s). Hot-reloaded below via a ConfigManager reload
        # callback; the ChatLoop is constructed AFTER this from
        # state.job_runner.turn_timeout and shares the same value.
        turn_timeout=config_manager.get_routing().turn_timeout_s,
        # Retry budget (routing.turn_retries, default 3): retries AFTER
        # the first provider attempt on engine turns. Hot-reloaded
        # below alongside turn_timeout; the per-delegation project
        # overlay wins when present.
        turn_retries=config_manager.get_routing().turn_retries,
        # Step 4: human-declared permission roots per project (for
        # the engine-turn permission map). Mirrors the
        # project_dir_resolver pattern above.
        permission_roots_resolver=lambda name: (
            list(
                project_manager.get_project(name).permission_roots or []
            )
            if project_manager.get_project(name) is not None
            else None
        ),
        # Two-file config ruling: the delegation's own project names
        # its effective config (strict: no active-project fallback —
        # another project's overlay must never leak in).
        project_config_resolver=lambda name: (
            config_manager.get_for_project(
                _project_dir_for_name(project_manager, name)
            )
        ),
        # Worktree isolation (DESIGN principle #2): the delegation's
        # own project names its worktree base (record override, else
        # the global default; the runner anchors relatives at the
        # project dir and defaults to {project}/.worktrees).
        worktree_base_resolver=lambda name: _worktree_base_for_name(
            config_manager, project_manager, name
        ),
    )
    # The agreement, asserted where it is made: routes commit chain
    # reservations through ``state.delegation_manager`` and the runner
    # releases them through its own reference — these MUST be the one
    # manager. (2026-10-06 audit: the runner held ``None`` here for
    # the whole process because this construction preceded the
    # manager's assignment; tests construct JobRunner directly and
    # could not see the production wiring.)
    assert state.job_runner.delegation_manager is state.delegation_manager
    # One-time legacy import: if the anchored file is absent but the
    # in-memory dynamic_agents dict has entries (from the legacy CWD-
    # relative file), bring them into the new global store.
    await state.bootstrap_specialists()
    await state.load_dynamic_agents()

    # M1.3 step 3: build the SpecialistRuntime and wire it into the
    # JobRunner. From here on, delegations submitted through
    # POST /api/v2/tasks go through the runtime path (per-specialist
    # ServeRunner + session lifecycle + ModelRef routing + worktree
    # preamble). The legacy delegate_tool path remains available when
    # specialist_runtime is None (e.g. tests that stub it out).
    from sweave.runtime.serve_runner import (
        IDLE_SWEEP_INTERVAL_SECONDS,
        ServeRunnerRegistry,
        reclaim_tracked_serves,
    )
    from sweave.runtime.specialist_runtime import SpecialistRuntime

    serve_tracking = Path.home() / ".sweave" / "serves.json"
    serve_registry = ServeRunnerRegistry(
        event_bus=state.event_bus, tracking_path=serve_tracking
    )
    # Reclaim serves orphaned by a previous server run (crash /
    # force-stop) before this registry spawns anything. Entries owned
    # by a still-live server are left alone.
    reclaimed = reclaim_tracked_serves(serve_tracking)
    if reclaimed:
        logger.info(
            "Reclaimed %d orphaned opencode serve(s) from a previous run: %s",
            len(reclaimed), [e.get("pid") for e in reclaimed],
        )
    # Engine sidecar: adopt a surviving sidecar (crash/force-stop
    # orphan) or reap it when wedged, before the first engine turn
    # can spawn a second one. Entries owned by a still-live server
    # are left alone.
    from sweave.harness.engine import sweep_stale_sidecar

    adopted = sweep_stale_sidecar()
    if adopted:
        logger.info("Adopted live engine sidecar from a previous run: %s", adopted)
    specialist_runtime = SpecialistRuntime(
        runners=serve_registry,
        event_bus=state.event_bus,
        # Step 4: operator global harness default (selection tier
        # below the specialist record; the record wins when set).
        harness_default=config_manager.get().harness.default,
    )
    state.job_runner.specialist_runtime = specialist_runtime

    # M1.7 step 2: build the ChatLoop. The chat endpoint calls
    # ``run_turn`` for every user message; the loop drives the
    # orchestrator specialist through the same SpecialistRuntime the
    # JobRunner uses, with Session-bound session-id callbacks (the
    # step-1 fix). Step 4 wires the transcript system hooks so the
    # runtime owns the per-turn composed prompt. Built here so it
    # can be wired into the routers below.
    from sweave.chat.loop import ChatLoop
    from sweave.chat.transcript import GitSnapshotter

    state.chat_loop = ChatLoop(
        project_manager=project_manager,
        specialist_runtime=specialist_runtime,
        # Task scope, not focus scope (two-file config ruling): the
        # turn's own session project names the store.
        specialist_factory=lambda agent_name, project_name=None: (
            state.specialist_resolver.resolve(
                agent_name,
                project_dir=_project_dir_for_config(
                    project_manager, project_name
                ),
            )
        ),
        project_dir_resolver=lambda name: (
            project_manager.get_project(name).path
            if project_manager.get_project(name) is not None
            else None
        ),
        delegation_stores=state.delegation_stores,
        event_bus=state.event_bus,
        turn_timeout=state.job_runner.turn_timeout,
        # Project-aware model chain (two-file config ruling): the
        # turn's own project overlay selects the default.
        model_resolver=lambda agent, project=None: config_manager.resolve_model(
            agent,
            project_dir=_project_dir_for_name(project_manager, project),
        ),
        # Retry budget (routing.turn_retries, default 3): retries AFTER
        # the first provider attempt on engine turns. Hot-reloaded
        # below alongside turn_timeout.
        turn_retries=config_manager.get_routing().turn_retries,
        # Per-turn scope (two-file config ruling): strict, no
        # active-project fallback.
        project_config_resolver=lambda name: (
            config_manager.get_for_project(
                _project_dir_for_name(project_manager, name)
            )
        ),
        # Stop button (2026-09-14): subtree cancel routes through the
        # runner that owns the child tasks (built above, before us).
        job_runner=state.job_runner,
        direct_worktree_manager_factory=state.job_runner._worktree_manager_for,
        # M1.7 step 4: transcript system hooks
        memory_recall=state.memory_tool.memory,
        memory_bank_id_resolver=lambda name: (
            f"project-{name}" if name else "global"
        ),
        memory_whats_new_recall=state.memory_tool.memory,
        git_snapshotter=GitSnapshotter(),
    )
    # A child entering ``review`` after its chat turn ended still gets
    # the review backstop (slash-commands run 1: no reviewer ran).
    state.job_runner.review_entered = state.chat_loop.review_entered

    # Staged-rollback recovery (2026-09-27 ruling): a rollback that a
    # previous process died in the middle of left worktrees half
    # restored and a durable cursor naming how far it got. Finish those
    # here, before any request is served, so a restarted server never
    # sits on a half-applied undo. A session whose recovery is REFUSED
    # (a worktree drifted during the crash window) is reported, not
    # raised: one unwedged thread must not stop boot.
    try:
        _undo_recovered = await state.chat_loop.resume_undo_transactions()
    except Exception as exc:  # noqa: BLE001 — recovery never blocks boot
        logger.warning("Boot recovery: rollback recovery sweep failed: %s", exc)
        _undo_recovered = {"resumed": [], "blocked": []}
    if _undo_recovered["resumed"] or _undo_recovered["blocked"]:
        logger.info(
            "Boot recovery: finished %d interrupted rollback(s); %d refused",
            len(_undo_recovered["resumed"]),
            len(_undo_recovered["blocked"]),
        )

    # Hot-reload wiring for the per-turn cap (2026-09-10 ruling):
    # when the ConfigManager reloads (config.yaml watch), the fresh
    # ``routing.turn_timeout_s`` is pushed into both the JobRunner and
    # the ChatLoop so an edit takes effect without a server restart.
    # The reload callback arity is (old_config, new_config); the
    # callback consults get_routing() directly because rules.yaml is
    # merged back into config.routing on every load().
    def _apply_turn_timeout(old_cfg, new_cfg):
        try:
            value = config_manager.get_routing().turn_timeout_s
        except Exception:  # noqa: BLE001 — best-effort reload, never fatal
            return
        if value and value > 0:
            state.job_runner.turn_timeout = float(value)
            if state.chat_loop is not None:
                state.chat_loop.turn_timeout = float(value)
        try:
            retries = config_manager.get_routing().turn_retries
        except Exception:  # noqa: BLE001 — best-effort reload, never fatal
            return
        if retries is not None:
            if state.chat_loop is not None:
                state.chat_loop.turn_retries = int(retries)
            # The runner holds the non-chat (specialist delegation)
            # singleton; the per-delegation project overlay still wins
            # per turn via _turn_retries_for.
            state.job_runner.turn_retries = int(retries)
        try:
            harness_default = config_manager.get().harness.default
        except Exception:  # noqa: BLE001 — best-effort reload, never fatal
            return
        # The runtime holds the config-tier harness default (the
        # specialist record, project overlay, and per-task override
        # still win per turn in resolve_harness_name). Without this
        # push a global default change needs a server restart.
        runtime = getattr(state.job_runner, "specialist_runtime", None)
        if runtime is not None and harness_default:
            runtime.harness_default = harness_default

    config_manager.register_reload_callback(_apply_turn_timeout)
    config_manager.enable_hot_reload()

    # M1.9 step 3 (+ M1.11 no-timeout questions): build the
    # EscalationStore for ask_human / escalate. The store
    # bridges its callable emitter to the WSEventBus so escalation events
    # fan out to every connected WS client (the Children audit +
    # inline Question card patch in place). Persistence is per-delegation
    # JSON files under ``~/.sweave/escalations/`` (the same dir the
    # store module computes from its base_dir arg). timeout None =
    # questions wait indefinitely until answered or skipped.
    from sweave.runtime.escalation import EscalationStore
    from sweave.web.routers.delegations import (
        make_attention_flagger,
    )

    state.escalation_store = EscalationStore(
        base_dir=Path.home() / ".sweave",
        timeout_seconds=None,
        event_bus=state.event_bus,
        delegation_flagger=make_attention_flagger(state),
    )
    # M1.11: the chat turn holds open on blocking questions, so the
    # loop needs the store (constructed above, after the loop).
    if state.chat_loop is not None:
        state.chat_loop.escalation_store = state.escalation_store
    # The runner reads the same store through the runtime
    # (``JobRunner._soft_store``): ceiling keep/stop, pulsed re-run,
    # soft limit and the M1.12 stall/permission bridge. Unwired, every
    # one of them silently took its "no store" bypass in production
    # (Step 3 dogfood 2026-11-23: a specialist killed at 300 steps
    # with no question filed). One store, two projections.
    specialist_runtime.escalation_store = state.escalation_store
    # Step R: per-turn model context limit from the one registry
    # reader (pinned by tests/test_soft_store_wiring.py).
    specialist_runtime.model_meta = config_manager.get_model_meta
    # B2 (permissions): per-project permission knobs from the one
    # effective-config reader (global + project overlay), same
    # injected-reader pattern as model_meta above. The overlay owns
    # the knobs; the runtime resolves per turn and sends the decision
    # on the run body. Pinned by tests/test_soft_store_wiring.py.
    specialist_runtime.permissions_config = lambda project_dir: (  # noqa: E731
        config_manager.get_for_project(project_dir).permissions
    )
    # A3b: the per-project step ceiling (``limits.max_steps``; unset =
    # no ceiling), same reader pattern. Pinned by
    # tests/test_step_limit_a3b.py.
    specialist_runtime.limits_config = lambda project_dir: (  # noqa: E731
        config_manager.get_for_project(project_dir).limits
    )

    # Session handoff: built once the loop and escalation store exist.
    # The first turn of a handoff target runs through the normal chat path.
    from sweave.runtime.handoff import HandoffService

    state.handoff_service = HandoffService(
        project_manager=project_manager,
        delegation_stores=state.delegation_stores,
        escalation_store=state.escalation_store,
        config_manager=config_manager,
        start_turn=lambda sid, text: state.chat_loop.run_turn(
            session_id=sid, user_content=text
        ),
        publish=state.publish,
        traces_dir=state.traces_dir,
    )
    state.chat_loop.handoff_service = state.handoff_service

    # Spend limits: the meter is a projection of the trace events —
    # seeded from the traces once, then fed by the trace listener.
    import asyncio as _asyncio

    from sweave.spend.wiring import build_spend_meter

    try:
        state.spend_meter = await _asyncio.to_thread(
            build_spend_meter,
            delegation_stores=state.delegation_stores,
            config_manager=config_manager,
            traces_dir=state.traces_dir,
        )
    except Exception as meter_err:  # noqa: BLE001
        logger.warning("spend meter failed to start: %s", meter_err)
    if state.spend_meter is not None:
        from sweave.spend.gate import SpendGate

        state.spend_gate = SpendGate(
            meter=state.spend_meter,
            escalation_store=state.escalation_store,
            config_manager=config_manager,
            project_manager=project_manager,
            publish=state.publish,
        )
        from sweave.spend.wiring import make_backstop_abort, make_engine_session_lookup

        state.spend_gate.attach_backstop(
            abort=make_backstop_abort(state.delegation_stores, state.chat_loop),
            engine_session_of=make_engine_session_lookup(state.delegation_stores),
        )
        if state.chat_loop is not None:
            state.chat_loop.spend_halted = state.spend_gate.global_halted

    app.state.app_state = state
    logger.info(
        "AppState built; %d dynamic agents loaded; JobRunner ready "
        "(SpecialistRuntime wired)",
        len(state.dynamic_agents),
    )

    # Export the MCP token into the server's environment so the
    # per-project opencode.json ``{env:SWEAVE_MCP_TOKEN}`` expansion
    # always resolves: opencode serve inherits this process's env,
    # and the opencode-spawned MCP server inherits the serve's. (An
    # unset var expands to "" and the MCP server falls back to the
    # home file -- which works, but a stale inherited value would
    # 401 every tool call; the file is the source of truth, so the
    # export overwrites.) Restored on shutdown so tests embedding
    # the lifespan don't leak it.
    from sweave.mcp import get_or_create_token

    _prev_mcp_token = os.environ.get("SWEAVE_MCP_TOKEN")
    os.environ["SWEAVE_MCP_TOKEN"] = get_or_create_token()

    # Credentials owned by Sweave (user ruling 2026-09-14): adopt
    # opencode-store keys once (ledgered, idempotent), push ours
    # back where missing (backup kept). Best-effort, logged, never
    # fatal to boot.
    try:
        from sweave.credentials import sync_with_opencode

        _cred_sync = sync_with_opencode()
        if _cred_sync["adopted"] or _cred_sync["pushed"]:
            logger.info(
                "Credentials sync: adopted %s, pushed %s",
                _cred_sync["adopted"], _cred_sync["pushed"],
            )
        if _cred_sync["pending"]:
            logger.info(
                "Credentials pending import: %s",
                [p["provider"] for p in _cred_sync["pending"]],
            )
    except Exception as sync_err:  # noqa: BLE001
        logger.warning("credentials boot sync failed: %s", sync_err)

    # Periodic idle-TTL enforcement for opencode serves (the 30-min TTL
    # otherwise never fires -- nothing called sweep_idle before).
    import asyncio

    async def _idle_serve_sweeper() -> None:
        while True:
            await asyncio.sleep(IDLE_SWEEP_INTERVAL_SECONDS)
            try:
                evicted = await serve_registry.sweep_idle()
            except asyncio.CancelledError:
                raise
            except Exception as sweep_err:  # noqa: BLE001
                logger.warning("idle serve sweep failed: %s", sweep_err)
                continue
            if evicted:
                logger.info(
                    "Idle-swept %d opencode serve(s): %s",
                    len(evicted), [r.specialist_name for r in evicted],
                )

    _sweeper_task = asyncio.create_task(_idle_serve_sweeper())

    try:
        yield
    finally:
        detach = getattr(state.spend_meter, "detach", None)
        if callable(detach):
            detach()
        # The hot-reload watcher started above holds an OS watch handle
        # (an inotify instance on Linux, 128 per user by default): every
        # lifespan that never stopped it leaked one, and the first Linux
        # test run hit the limit. Stopped first; best-effort.
        try:
            config_manager.disable_hot_reload()
        except Exception as reload_err:  # noqa: BLE001
            logger.warning("config watcher shutdown failed: %s", reload_err)
        _sweeper_task.cancel()
        try:
            await _sweeper_task
        except asyncio.CancelledError:
            pass
        except Exception as sweep_err:  # noqa: BLE001
            logger.warning("idle sweeper shutdown failed: %s", sweep_err)
        # Tear down every serve we spawned so a stop/restart doesn't
        # orphan them (the tracking file ends empty on a clean exit).
        try:
            await serve_registry.shutdown_all()
        except Exception as shutdown_err:  # noqa: BLE001
            logger.warning("serve shutdown_all failed: %s", shutdown_err)
        # Same for the engine sidecar we spawned (Ctrl+C shutdown
        # reaps opencode serves above but historically leaked one
        # node process per stop — the task-manager pile). Adopted or
        # URL-configured sidecars are left alone.
        try:
            from sweave.harness.engine import shutdown_sidecar

            outcome = await shutdown_sidecar()
            if outcome == "stopped":
                logger.info("Engine sidecar stopped with the server")
        except Exception as sidecar_err:  # noqa: BLE001
            logger.warning("engine sidecar shutdown failed: %s", sidecar_err)
        if _prev_mcp_token is None:
            os.environ.pop("SWEAVE_MCP_TOKEN", None)
        else:
            os.environ["SWEAVE_MCP_TOKEN"] = _prev_mcp_token
        # Close any open WS connections cleanly
        if state.event_bus is not None:
            for ws in list(state.event_bus._subscribers):  # noqa: SLF001
                try:
                    await ws.close()
                except Exception:
                    pass


def build_app() -> FastAPI:
    """Construct a fresh FastAPI app.

    Kept as a factory so tests can build an isolated app with stubbed state.
    Production code uses the module-level ``app`` (instantiated below) so
    that all ``@app.<verb>(...)`` decorators in this file register against
    the same object that ``uvicorn`` loads.

    For tests, ``build_app()`` returns a *new* app; the decorator-registered
    routes in this module are not re-applied. Tests that exercise routes
    defined in this file should use ``app`` directly via ``TestClient(app)``.

    2026-10-02 security pass: the app-level auth gate
    (:mod:`sweave.web.auth`) is wired here, default-ON — every ``/api``
    route except ``/api/version`` requires the shared MCP token, ``/ws``
    included. ``app.state.auth_enabled`` is the single, explicit
    opt-out used by the test suite's autouse fixture; the dedicated
    gate tests pin the enabled behaviour. Interactive docs are OFF
    by default (route + schema disclosure); ``SWEAVE_EXPOSE_DOCS=1``
    opts back in for API development.
    """
    import os

    expose_docs = bool(os.environ.get("SWEAVE_EXPOSE_DOCS"))
    fastapi = FastAPI(
        title="Sweave",
        description="Multi-agent orchestration platform",
        lifespan=lifespan,
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
    )
    fastapi.state.auth_enabled = True
    fastapi.add_middleware(SweaveAuthMiddleware)
    # Compress responses (added last = outermost, so it also covers the
    # auth middleware's own refusals). Over a remote link (the Linux box
    # through an SSH tunnel, ~200 KB/s) the uncompressed 1.8 MB bundle
    # alone took ~9 s per page load. Starlette leaves text/event-stream
    # uncompressed, and WebSockets do not pass through it.
    from starlette.middleware.gzip import GZipMiddleware

    fastapi.add_middleware(GZipMiddleware, minimum_size=1024)
    return fastapi


# Module-level app singleton. Decorators throughout this file attach routes
# to this object. Production: ``uvicorn sweave.web.server:app``. Tests: use
# the same object via starlette.testclient.TestClient.
app = build_app()


# R4.2 (2026-09-08): SPA cache headers. Without them the browser
# heuristically caches index.html, so a UI fix keeps "not appearing"
# after a normal reload (the shell references an old hashed bundle).
# index/SPA HTML must revalidate on every load; the hashed /assets
# bundles are content-addressed by vite and safe to cache forever.
@app.middleware("http")
async def _spa_cache_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/assets/"):
        response.headers.setdefault(
            "Cache-Control", "public, max-age=31536000, immutable"
        )
    elif response.headers.get("content-type", "").startswith("text/html"):
        response.headers.setdefault("Cache-Control", "no-cache")
    return response

# M1.9 / R4 step 4: the new wave-1 UI ships from sweave-web/dist.
# When the dist/ artefact exists, mount it as the SPA. The v1
# vanilla UI (sweave/web/static) was retired in M1.9 step 4
# (commit 5949e41 deleted it), so the old unconditional fallback
# mount is gone: a missing dist/ must degrade to API-only, never
# crash the import (2026-09-18: a wiped dist/ took down the whole
# server via StaticFiles' check_dir on the dead /static path).
# Fix: only mount directories that actually exist.
_SWEAVE_WEB_DIST = Path("sweave-web/dist")
_HAS_WEB_DIST = (_SWEAVE_WEB_DIST / "index.html").exists()
if _HAS_WEB_DIST:
    # Serve the bundled JS + CSS under /assets/ (vite's default
    # asset directory; the dist/index.html references these).
    # Guarded: a partial build (index.html without assets/) must
    # not crash the import either.
    _SWEAVE_WEB_ASSETS = _SWEAVE_WEB_DIST / "assets"
    if _SWEAVE_WEB_ASSETS.is_dir():
        app.mount(
            "/assets",
            StaticFiles(directory=str(_SWEAVE_WEB_ASSETS)),
            name="sweave-web-assets",
        )
    else:
        logger.warning(
            "sweave-web/dist/index.html exists but assets/ is missing; "
            "serving SPA shell without bundled assets (rebuild the UI)"
        )
else:
    logger.warning(
        "sweave-web/dist/index.html not found; serving API-only "
        "(run `cd sweave-web && npm run build` to restore the UI)"
    )


# ============================================================================
# WebSocket
# ============================================================================


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    state: AppState = websocket.app.state.app_state
    await websocket.accept()
    if state.event_bus is not None:
        # 2026-10-02 security pass: subscribe() enforces the
        # subscriber cap; a refused connection closes immediately
        # instead of silently eavesdropping-free-riding.
        if not await state.event_bus.subscribe(websocket):
            await websocket.close(code=1013)
            return
    try:
        while True:
            # Clients don't currently send anything; the receive drains the
            # socket so disconnect detection still works.
            await websocket.receive_text()
    except WebSocketDisconnect:
        if state.event_bus is not None:
            await state.event_bus.unsubscribe(websocket)


# ============================================================================
# Routers: split out in M1.prep step 2 (see sweave/web/routers/).
# ============================================================================

from sweave.web.routers import (
    agents as _agents_router,
)
from sweave.web.routers import (
    config as _config_router,
)
from sweave.web.routers import (
    conversations as _conversations_router,
)
from sweave.web.routers import (
    credentials as _credentials_router,
)
from sweave.web.routers import (
    delegations as _delegations_router,
)
from sweave.web.routers import (
    engine as _engine_router,
)
from sweave.web.routers import (
    fs as _fs_router,
)
from sweave.web.routers import (
    handoffs as _handoffs_router,
)
from sweave.web.routers import (
    mcp as _mcp_router,
)
from sweave.web.routers import (
    memory as _memory_router,
)
from sweave.web.routers import (
    projects as _projects_router,
)
from sweave.web.routers import (
    specialists as _specialists_router,
)
from sweave.web.routers import (
    spend as _spend_router,
)
from sweave.web.routers import (
    stats as _stats_router,
)
from sweave.web.routers import (
    tasks as _tasks_router,
)
from sweave.web.routers import (
    version as _version_router,
)
from sweave.web.routers import (
    worktrees as _worktrees_router,
)

for _r in (
    _agents_router.router,
    _config_router.router,
    _conversations_router.router,
    _credentials_router.router,
    _delegations_router.router,
    _engine_router.router,
    _fs_router.router,
    _handoffs_router.router,
    _mcp_router.router,
    _memory_router.router,
    _projects_router.router,
    _specialists_router.router,
    _spend_router.router,
    _stats_router.router,
    _tasks_router.router,
    _version_router.router,
    _worktrees_router.router,
):
    app.include_router(_r)


# ============================================================================
# SPA routes
# ============================================================================

# M1.9 / R4 step 4: the new wave-1 UI (sweave-web/dist) is the
# source of truth. The v1 vanilla UI was retired the same day
# (commit 5949e41 deleted sweave/web/static/); there is no
# fallback UI. Without the dist/ artefact the server runs
# API-only (the SPA routes serve a "UI not found" placeholder).
_USE_WEB_DIST = _HAS_WEB_DIST
_WEB_DIST_INDEX = _SWEAVE_WEB_DIST / "index.html"


def _read_index_html() -> str:
    if _USE_WEB_DIST and _WEB_DIST_INDEX.exists():
        return _WEB_DIST_INDEX.read_text(encoding="utf-8")
    return "<h1>Sweave UI not found</h1><p>index.html missing</p>"


@app.get("/", response_class=HTMLResponse)
async def index():
    return HTMLResponse(_read_index_html())


# M1.9 / R4 step 4: SPA catch-all for client-side routes. The
# new wave-1 UI uses BrowserRouter (a SPA); the server must
# serve index.html for any non-API path so React Router can
# pick up the URL. The catch-all is only registered when the
# dist/ artefact is present.
if _USE_WEB_DIST:
    # Serve the favicon from the sweave-web public/ directory.
    _FAVICON_PATH = Path("sweave-web/public/favicon.svg")
    if _FAVICON_PATH.exists():
        @app.get("/favicon.svg")
        async def favicon():
            from fastapi.responses import FileResponse
            return FileResponse(str(_FAVICON_PATH), media_type="image/svg+xml")

    @app.get("/{path:path}", response_class=HTMLResponse)
    async def spa_fallback(path: str):
        # Only catch paths that don't look like an API or
        # static asset route. The router's API endpoints are
        # all under /api/*; the WS is /ws; the assets mount
        # is /assets/*.
        if (
            path.startswith("api/")
            or path.startswith("ws")
            or path.startswith("assets/")
            or path == "favicon.svg"
            or "." in path.split("/")[-1]  # any path with a file extension
        ):
            # Let FastAPI's normal routing handle these (or 404
            # for unknown file paths).
            from fastapi import HTTPException

            raise HTTPException(404, "Not Found")
        return HTMLResponse(_read_index_html())


# Legacy named routes. Subsumed by the SPA catch-all above when
# dist/ is present (the catch-all is registered first, so these
# never fire); without dist/ they serve the same "UI not found"
# placeholder as `/`. Kept so the route table still names the
# known client-side paths.
@app.get("/agents", response_class=HTMLResponse)
async def agents_page():
    return HTMLResponse(_read_index_html())


@app.get("/tasks", response_class=HTMLResponse)
async def tasks_page():
    return HTMLResponse(_read_index_html())


@app.get("/worktrees", response_class=HTMLResponse)
async def worktrees_page():
    return HTMLResponse(_read_index_html())


@app.get("/memory", response_class=HTMLResponse)
async def memory_page():
    return HTMLResponse(_read_index_html())


@app.get("/settings", response_class=HTMLResponse)
async def settings_page():
    return HTMLResponse(_read_index_html())


def main():
    import uvicorn

    config = ConfigManager().get()
    uvicorn.run(app, host=config.server.host, port=config.server.port)


if __name__ == "__main__":
    main()
