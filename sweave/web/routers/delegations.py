"""Delegation routes (the v2 async task contract).

M1.prep step 6 wires the :class:`JobRunner` and the v2 async submit. The
synchronous ``POST /api/tasks`` endpoint keeps working for now and is
marked deprecated in OpenAPI; it will be removed once the UI migrates
(M1.4+).

M1.1 step 2: DelegationStores are per-project. The routers below
scan the known stores on read paths (``list``, ``get``) because
``delegation_id`` is unique across all projects and the read API is
global.

M1.1 step 4:
* ``GET /api/delegations`` gains filters: ``?project_name=&status=
  &parent_task_id=`` (M1.1 plan §4.4.1).
* ``POST /api/v2/tasks`` accepts ``parent_task_id`` and ``manifest``
  passthrough (M1.1 plan §4.4.2; generation of the manifest is M1.6).
* ``GET /api/subagent-runs`` + ``POST /api/subagent-runs`` +
  ``POST /api/subagent-runs/{id}/finish`` (M1.1 plan §4.4.3).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from sweave import timestamps
from sweave.runtime.delegation_store import (
    Manifest,
    is_join_settled,
    resolve_blocking,
)
from sweave.runtime.subagent_store import SubAgentRun
from sweave.security import (
    UnsafeIdentifier,
    require_safe_identifier,
)
from sweave.web.deps import get_state
from sweave.web.routers.mcp import _check_mcp_token
from sweave.web.state import AppState

logger = logging.getLogger(__name__)

router = APIRouter()


# Review choice (v20, 2026-12-01): the cap on the LLM-supplied skip
# reason, same bound as report_back's summary. Both entry points
# (this route + the MCP/engine defer tool) enforce it.
REVIEW_REASON_MAX_CHARS = 2000


def _validate_review_choice(
    review: Optional[bool], review_reason: Optional[str]
) -> tuple[Optional[bool], Optional[str]]:
    """Validate the review-choice pair, fail fast at submit (400).

    The pair is the orchestrator's decision on the AUTOMATIC reviewer
    (2026-12-01 ruling): ``review`` omitted = reviewed exactly as
    today; ``True`` = explicit ask (reviewer starts as today);
    ``False`` = no automatic reviewer — the record still lands in
    ``review`` for the human, so the decision rides the record
    (review_choice / review_choice_reason) and the backstop consumes
    it. A skip without a stated reason is refused here, never a
    mystery default three layers down — the same discipline as the
    harness-override 400.

    Returns the normalized (review_choice, review_choice_reason);
    raises HTTPException(400) on a malformed pair.
    """
    if review is None:
        if review_reason is not None:
            raise HTTPException(
                400,
                "'review_reason' is only valid when 'review' is stated "
                "(pass review: true or review: false)",
            )
        return None, None
    if not (review_reason and review_reason.strip()):
        if review is False:
            raise HTTPException(
                400, "'review_reason' is required when review is false"
            )
        return review, None
    if len(review_reason) > REVIEW_REASON_MAX_CHARS:
        # One rule, one spelling: the MCP/engine mirrors say the same
        # words ("when present") — the route re-validates their
        # traffic, so the 400 the orchestrator sees cannot depend on
        # which surface sent it.
        raise HTTPException(
            400,
            f"'review_reason' must be at most {REVIEW_REASON_MAX_CHARS} "
            "characters when present",
        )
    return review, review_reason


def _validate_harness_override(value: Optional[str]) -> Optional[str]:
    """Validate a per-task ``harness`` override (step 4).

    None/empty passes through (no override); a name that resolves
    in the harness registry passes through; anything else is a 400
    — a typo must fail fast at submit, never become a mystery
    default three layers down.
    """
    if not value:
        return None
    from sweave.harness.base import harness_registry

    if harness_registry.get(value) is None:
        known = ", ".join(sorted(harness_registry.list())) or "(none)"
        raise HTTPException(
            400, f"unknown harness {value!r} (known: {known})"
        )
    return value


# ---------------------------------------------------------------------------
# Request / response models
# ---------------------------------------------------------------------------


class EstimateIn(BaseModel):
    """Caller-supplied estimate for one task delegation (M2.0)."""

    model_config = {"extra": "ignore"}

    tokens: Optional[int] = Field(default=None, ge=0)
    seconds: Optional[float] = Field(default=None, ge=0)


class TaskSubmitV2(BaseModel):
    task: str
    agent: Optional[str] = None
    model: Optional[str] = None
    # The selected variant beside the model (model variants, 2026-11-30).
    variant: Optional[str] = None
    parent_session_id: Optional[str] = None
    project_name: Optional[str] = None
    # M1.1: deferral chain link (None = orchestrator-initiated).
    parent_task_id: Optional[str] = None
    # M1.1: optional specialist self-report; generation is M1.6 scope.
    manifest: Optional[Manifest] = None
    # v17: the delegator's reason for handing the work off (the defer
    # ``reason``). Its own field: it used to ride in ``manifest.intent``.
    reason: Optional[str] = None
    # M2.0: optional caller-supplied estimate (record only — no
    # enforcement, no calibration). Unknown keys are ignored (lenient:
    # a strict shape here would 422 whole submits on LLM-supplied
    # extras); known keys must be non-negative numbers or the submit
    # is a 422.
    estimate: Optional[EstimateIn] = None
    # M2.1: wait-set opt-in. True = this child joins the synthesis
    # join set; False = fire-and-forget into the Children lane.
    # None (omitted) = resolve at submit: a child of a chat-turn
    # delegation joins by default (2026-09-14 ruling — the
    # orchestrator defers because it needs the answer), everything
    # else stays fire-and-forget. See
    # ``sweave.runtime.delegation_store.resolve_blocking``.
    blocking: Optional[bool] = None
    # Step 4: per-task harness override (transient — resolved at
    # turn start, never persisted on the record). Unknown names are
    # a 400 (fail fast on operator typos, never silently default).
    harness: Optional[str] = None
    # Review choice (v20, 2026-12-01 ruling): the orchestrator's
    # explicit decision on the automatic reviewer. None (omitted) =
    # reviewed exactly as today; True = explicit ask; False = NO
    # automatic reviewer (the record still lands in ``review`` for the
    # human to promote). False REQUIRES a non-empty ``review_reason``
    # (400 — fail fast at submit, never a mystery default three layers
    # down). Persisted on the record; the backstop consumes it.
    review: Optional[bool] = None
    review_reason: Optional[str] = None


class TaskSubmitV2Response(BaseModel):
    delegation_id: str
    task_id: str
    status: str
    agent: str
    model: str
    # Concurrent tools Step 2: the RESOLVED wait-set flag (omitted
    # resolves by parent kind at submit). The engine reads the answer
    # from here instead of re-deriving the default (one owner:
    # resolve_blocking; the response is a projection).
    blocking: bool = False


class JoinedIn(BaseModel):
    """Concurrent tools Step 2: the caller of ``joined`` — the
    delegation id of the turn that already received the child's
    result in-turn (the engine passes its caller id; Step 3 wires
    it). Must equal the child's ``parent_task_id``."""

    model_config = {"extra": "ignore"}

    caller_task_id: str


class SubAgentRunStart(BaseModel):
    agent: str
    purpose: str = "custom"  # explore|investigate|custom
    parent_session_id: Optional[str] = None
    project_name: Optional[str] = None


class SubAgentRunFinish(BaseModel):
    """Terminal-state update for a SubAgentRun. ``status`` is restricted
    to ``done`` / ``failed`` (you cannot "finish" a run by setting it
    back to ``running`` — that would be a no-op transition).
    """
    status: Literal["done", "failed"]
    output_summary: str = ""


class VerdictIn(BaseModel):
    """Reviewer verdict for one ``review``-status delegation (M2.2).

    Advisory only — recording a verdict never changes status, never
    clears ``needs_attention``, never promotes. Unknown keys ignored
    (LLM-supplied extras must not 422 the submit).

    M2.2 follow-up: ``fix_assignee`` optionally names the fix-round
    worker (None = the original agent; a human may substitute). It
    names the WHO, never the HOW — the ``review_fix_mode`` routing
    toggle (direct vs supervised) decides whether this verdict
    spawns immediately or waits for the fix-round endpoint.
    """

    model_config = {"extra": "ignore"}

    decision: Literal["approve", "request_changes"]
    comments: str = ""
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    reviewer: str = ""
    gotcha_hits: list[str] = Field(default_factory=list)
    output_claims_checked: bool = False
    fix_assignee: Optional[str] = None


class FixRoundIn(BaseModel):
    """Manual fix-round spawn (the supervised-mode path; also usable
    in direct mode to retry after a rejected auto-spawn).

    ``assignee`` overrides the verdict's ``fix_assignee`` (which
    itself overrides the original agent). Omitted everywhere = the
    original agent reworks its own branch.
    """

    model_config = {"extra": "ignore"}

    assignee: Optional[str] = None


class EscalateRequest(BaseModel):
    """M1.9 step 3 (+ M1.11 kinds) + ask batch (TOOL_CARDS step 3).

    * ``question`` -- the question (or escalation message) for the
      human / orchestrator (required -- legacy single-question path,
      unchanged for the ``escalate`` notice path).
    * ``options`` -- optional list of choices for the legacy single
      question; when present the UI renders buttons.
    * ``questions`` -- optional batch (<=5) of ``{"question",
      "options"?}`` dicts; when present it wins over the legacy pair
      (which normalizes as 1-elem without it). ``>5`` stays a
      ``rejected:`` line upstream (MCP/engine), never a 500 here.
    * ``kind`` -- ``question`` (orchestrator -> human, blocking) or
      ``escalation`` (specialist -> orchestrator, notice).
    * ``audience`` -- ``human`` | ``orchestrator`` (mirrors kind).
    """

    model_config = {"extra": "ignore"}

    question: str
    options: list[str] | None = None
    kind: str = "question"
    audience: str = "human"
    questions: Optional[list[dict[str, Any]]] = None


class AnswerRequest(BaseModel):
    """M1.9 step 3 (+ batch): the human's answer to an escalation.

    ``response`` is the legacy single answer (kept for compat);
    ``answers`` is the additive batch list, answered positionally.
    Partial batches persist WITHOUT resolving (locked semantics).
    """

    model_config = {"extra": "ignore"}

    response: str = ""
    answers: Optional[list[str]] = None


class SkipRequest(BaseModel):
    """M1.11: explicit human skip (opencode-Esc equivalent).

    ``confirmed`` must be true — the UI's system-issued "are you
    sure?" dialog sets it. Unconfirmed skips are rejected (409)
    so a fat-finger tap cannot silently drop a blocking question.
    """

    confirmed: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _all_stores(state: AppState) -> list:
    """Snapshot of the per-project stores known to the registry."""
    if state.delegation_stores is None:
        return []
    return state.delegation_stores.known_projects_stores()


async def _has_pending_escalation(state: AppState, delegation_id: str) -> bool:
    """True when the delegation still has a pending escalation record.

    M2.1 follow-up §A step 1: ``needs_attention`` now means "answer
    OR promote", so clearing the flag must check the OTHER source —
    promote keeps the flag while a question is pending, and
    answer/skip keep it while a review is unpromoted.
    """
    if state.escalation_store is None:
        return False
    try:
        rec = await state.escalation_store.get(delegation_id=delegation_id)
    except Exception:
        return False
    return rec is not None and rec.get("status") == "pending"


def _review_owes_promotion(rec: Any) -> bool:
    """True when the delegation still owes promotion (status review).

    Review Phase 1: the single rule behind every attention-clear
    site — the router answer/skip loops AND the production store
    flagger below. A question resolving (answer/skip/timeout) must
    not clear ``needs_attention`` while the review is unpromoted;
    only promote clears (unless a question is still pending, which
    is the promote path's own check).
    """
    return rec is not None and getattr(rec, "status", None) == "review"


def make_attention_flagger(state: AppState):
    """Build the production ``needs_attention`` flagger.

    Injected into the ``EscalationStore`` so EVERY creator (ask_human
    router, permission bridge, stall branch) fulfils the flag
    contract at the store boundary — and every resolver (answer,
    skip, force_timeout) clears through the SAME review-aware rule
    as the router loops. Without the review guard here, a
    store-level clear would wipe the flag on a review-owed
    delegation BEFORE the router's review-aware loop runs (the
    router breaks early without restoring it).
    """

    async def _flag(delegation_id: str, value: bool) -> None:
        for store in _all_stores(state):
            rec = store.get(delegation_id)
            if rec is None:
                continue
            if not value and _review_owes_promotion(rec):
                break
            try:
                await store.update(delegation_id, needs_attention=value)
            except Exception:
                pass
            break

    return _flag


def _filter_delegations(
    records: list, *,
    project_name: Optional[str],
    status: Optional[str],
    parent_task_id: Optional[str],
) -> list:
    """Apply M1.1 step 4 filters to a list of Delegation records.

    All filters are AND'd; None means "don't filter on this field".
    """
    out = records
    if project_name is not None:
        out = [r for r in out if r.project_name == project_name]
    if status is not None:
        out = [r for r in out if r.status == status]
    if parent_task_id is not None:
        out = [r for r in out if r.parent_task_id == parent_task_id]
    return out


# ---------------------------------------------------------------------------
# Submit (async, recommended)
# ---------------------------------------------------------------------------


@router.post("/api/v2/tasks", response_model=TaskSubmitV2Response)
async def submit_task_v2(
    request: TaskSubmitV2,
    state: AppState = Depends(get_state),
):
    """Submit a task asynchronously. Returns immediately with a delegation id.

    Status transitions are published on the WebSocket event bus as
    ``delegation.status_changed`` events. Poll ``GET /api/delegations/{id}``
    for the final state.
    """
    if state.job_runner is None:
        raise HTTPException(503, "JobRunner not initialised")

    # 2026-10-02 security pass: these fields reach filesystem paths
    # (parent_task_id → TraceLog file, agent → worktree path/branch)
    # so they are identifier-validated at entry, never trusted to be
    # path-shaped downstream.
    try:
        if request.agent:
            require_safe_identifier(request.agent, field="agent")
        if request.parent_task_id:
            require_safe_identifier(
                request.parent_task_id, field="parent_task_id"
            )
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e

    # Review choice (v20): validate the pair BEFORE anything else —
    # a malformed pair leaves no reservation behind (the chain
    # validate/commit split below reserves only after every check).
    review_choice, review_choice_reason = _validate_review_choice(
        request.review, request.review_reason
    )

    # Resolve agent + model via the same path as the legacy /api/tasks.
    # When the user supplies an explicit ``agent``, capture the router's
    # *fallback* decision so the override log can record the discrepancy
    # (M1.2 step 3; see SpecialistResolver routing later when M1.7 ships).
    routed_agent: str | None = None
    routed_model: str | None = None
    if request.agent:
        from pathlib import Path as _P

        agent = request.agent
        # Model precedence (the documented M1.2/M1.4 chain):
        # task_override > specialist.current_model > default. The
        # specialist tier was missing here — chat-dispatched defers
        # always got the config default, silently shadowing the
        # user's per-specialist pick (incident 2026-09-13: paid-tier
        # specialist pick never reached the wire).
        model = request.model
        variant = request.variant
        if model is None:
            from sweave.projects import project_manager

            active = project_manager.get_active_project()
            specialist_rec = state.ensure_specialist_resolver().resolve(
                agent, _P(active.path) if active else None
            )
            if specialist_rec is not None and specialist_rec.current_model:
                model = specialist_rec.public_model()
                variant = (specialist_rec.model_ref or {}).get("variant")
        if model is None:
            model = state.config_manager.resolve_model(agent)
        # Compute what the router would have picked (for the override log)
        try:
            decision = state.router.route(request.task)
            routed_agent = decision.agent
            routed_model = state.config_manager.resolve_model(decision.agent)
        except Exception:
            pass
    else:
        decision = state.router.route(request.task)
        agent = decision.agent
        model = request.model or decision.model
        variant = request.variant
        routed_agent = agent
        routed_model = model

    # M1.6 step 2: deferral chain validation. When ``parent_task_id`` is
    # set, the new delegation is a child; the DelegationManager enforces
    # depth / loop / budget before we hand off to the JobRunner. The
    # chain rules raise specific ChainError subclasses; we map each to
    # the right HTTP code + a "rejected: <reason>" string so the MCP
    # ``defer`` tool can surface the actionable error verbatim.
    # ``parent`` stays None for top-level submits (the wait-set
    # resolver below treats that as non-chat).
    parent = None
    if request.parent_task_id:
        if state.delegation_manager is None:
            raise HTTPException(503, "delegation manager not initialised")
        # Look up the parent in the per-project stores. The parent's
        # agent name is what we check for loops; its chain_root_id
        # establishes which cache the new delegation lives under.
        from sweave.runtime.delegation_manager import (
            ChainError,
        )

        parent = None
        for store in _all_stores(state):
            parent = store.get(request.parent_task_id)
            if parent is not None:
                break
        if parent is None:
            # Plan ruling: parent is required for defer; a defer with
            # an unknown parent_task_id is a 404 (caller is using a stale
            # id, or the orchestrator's own delegation was deleted).
            raise HTTPException(
                404,
                f"parent delegation '{request.parent_task_id}' not found",
            )
        try:
            new_delegation = state.delegation_manager.validate(
                parent=parent,
                target=agent,
                task=request.task,
                reason=request.reason or "",
            )
        except ChainError as e:
            # Incident 2026-09-11 (a re-dispatch refused because the
            # target was busy): rejections were invisible server-side —
            # the "rejected: ..." line returns to the LLM only, so the
            # next "why was my re-dispatch rejected" is unanswerable
            # from web.log. Log every chain rejection with its code,
            # target and chain root; the HTTP surface is unchanged.
            # (``e.code`` is the authority: ``specialist_busy`` since
            # the 2026-09-30 rename, was ``loop_detected``.)
            logger.warning(
                "submit_task_v2: chain %s rejected (parent=%s target=%s "
                "chain_root=%s): %s",
                getattr(e, "code", "chain_error"),
                request.parent_task_id,
                agent,
                parent.chain_root_id or parent.delegation_id,
                e,
            )
            raise HTTPException(409, f"rejected: {e}") from e
    else:
        new_delegation = None

    # Project pin, in precedence order: an explicit request, else the
    # PARENT's project, else the active project.
    #
    # The middle term is the fix (incident 2026-10-03, session
    # Sweave-20260927-160116-a03dec): the MCP ``defer`` tool posts
    # {task, agent, parent_task_id} and no project_name, so the child
    # used to inherit ``state.active_project_name()`` — a property of
    # whichever project the BROWSER had focused. A chat turn in Sweave
    # deferred to backend-specialist and the child was filed under
    # EspritMarket, so with worktree_policy "none" (where the project
    # root IS the working directory) the specialist spent its whole turn
    # in an unrelated repo. The active project is still the right
    # default for a genuinely top-level submit; it must never decide
    # where a CHILD is filed, because a chain lives in exactly one
    # project. Placed after the parent lookup so ``parent`` is in hand —
    # ordering, not new logic.
    project_name = request.project_name
    if project_name is None:
        if parent is not None and parent.project_name:
            project_name = parent.project_name
        else:
            project_name = state.active_project_name()

    # Concurrent tools Step 2: resolve the wait-set flag ONCE — the
    # same value goes onto the record and into the response, so the
    # engine reads the resolved answer instead of re-deriving the
    # default (one owner: resolve_blocking at submit).
    resolved_blocking = resolve_blocking(request.blocking, parent)

    delegation = await state.job_runner.submit(
        agent=agent,
        task=request.task,
        model=model,
        variant=variant,
        parent_session_id=request.parent_session_id,
        project_name=project_name,
        parent_task_id=request.parent_task_id,
        manifest=request.manifest,
        reason=request.reason,
        depth=new_delegation.depth if new_delegation else 0,
        chain_root_id=new_delegation.chain_root_id if new_delegation else None,
        coordination_tokens=new_delegation.coordination_tokens if new_delegation else 0,
        # M2.0: record-only estimate (absent or all-null normalises to
        # None — "no estimate supplied").
        estimate=(
            request.estimate.model_dump(exclude_none=True) or None
            if request.estimate is not None
            else None
        ),
        # M2.1: wait-set flag. Omitted resolves by parent kind:
        # chat-turn children join the synthesis wait-set by default
        # (2026-09-14 ruling); everything else stays
        # fire-and-forget. Computed once above.
        blocking=resolved_blocking,
        # Step 4: per-task harness override (transient). Unknown
        # names fail fast here so a typo never becomes a mystery
        # default three layers down.
        harness=_validate_harness_override(request.harness),
        # Review choice (v20): the orchestrator's submit-time decision
        # on the automatic reviewer, persisted on the record; the
        # backstop (ChatLoop._backstop_review_target) is the consumer.
        review_choice=review_choice,
        review_choice_reason=review_choice_reason,
    )

    # The chain reservation is committed HERE, not in validate(): validate
    # is a pure check, so the window between the loop check and the record
    # existing reserves nothing. Anything that raises before this line (an
    # unknown harness override → 400, a store failure) leaves no reservation
    # behind — the old shape reserved inside validate and could strand a
    # target that no delegation ever backed.
    if new_delegation is not None:
        try:
            state.delegation_manager.commit(new_delegation)
        except Exception:  # noqa: BLE001
            logger.warning(
                "submit_task_v2: delegation_manager.commit failed for %s",
                delegation.delegation_id,
                exc_info=True,
            )

    # M1.2 step 3: append an override log entry if the user supplied an
    # explicit ``agent`` that differs from the router's decision. The
    # log is observability for R6 dispatch training; never block the
    # submit on it.
    if request.agent and routed_agent and request.agent != routed_agent:
        from pathlib import Path

        from sweave.web.routers.specialists import record_override_if_differing

        proj_dir: Path | None = None
        if project_name is not None:
            from sweave.projects import project_manager

            proj = project_manager.get_project(project_name)
            if proj is not None:
                proj_dir = Path(proj.path)
        await record_override_if_differing(
            state=state,
            project_dir=proj_dir,
            session_id=request.parent_session_id,
            task=request.task,
            routed_agent=routed_agent or "",
            routed_model=routed_model,
            user_agent=agent,
        )

    # M1.12 amendment 2 (2026-09-10): Deferred-turn liveness beacon.
    # When the parent's turn spawned this child, we now know the
    # parent turn was ALIVE at this moment even if opencode sent us
    # NO stream bytes yet — a defer is the one observable we get
    # mid-turn (user ruling: "use the fact that a defer call happened").
    # The beacon rides on the parent's trace file (append-only,
    # schema-free), and JobRunner's turn-cap extension reads its
    # mtime; ALSO emitted as a WS event for the UI's wait indicators.
    if request.parent_task_id and parent is not None:
        try:
            from sweave.runtime.trace_log import TraceLog

            parent_trace = TraceLog(request.parent_task_id)
            parent_trace.append(
                "child_deferred",
                {
                    "child": delegation.delegation_id,
                    "agent": agent,
                    "model": model,
                },
            )
        except Exception as trace_err:  # noqa: BLE001
            logger.warning(
                "submit_task_v2: parent-trace beacon failed: %s", trace_err
            )

    # (child beacon done)
    return TaskSubmitV2Response(
        delegation_id=delegation.delegation_id,
        task_id=delegation.task_id,
        status=delegation.status,
        agent=delegation.agent,
        model=delegation.model,
        blocking=resolved_blocking,
    )


# ---------------------------------------------------------------------------
# Read
# ---------------------------------------------------------------------------


@router.get("/api/delegations")
async def list_delegations(
    project_name: Optional[str] = None,
    status: Optional[str] = None,
    parent_task_id: Optional[str] = None,
    archived: Optional[str] = None,
    include_archived: bool = False,
    state: AppState = Depends(get_state),
):
    """List delegations, newest first. Optional filters:
    ``?project_name=`` / ``?status=`` / ``?parent_task_id=``.

    M1.13 cleanup (ruling 2026-09-11, ARCHIVE-not-delete):

    * ``?archived=`` selects the archive sub-state for the returned
      rows: ``false`` (default — archived records are hidden),
      ``true`` (only archived), ``all`` (everything). Rows each carry
      their ``archived`` bool + ``archived_at`` timestamp.
    * ``?include_archived=true`` adds ``archived_projects`` — compact
      per-project aggregate rows (total / by_status / by_kind /
      archived_at / last_created_at) so the Children tab can render
      the compact Archived group WITHOUT pulling every archived row.
      Rows sourced from live stores (``source: "store"``) are unioned
      with rows from the persisted index (``source: "index"``) for
      projects whose records are no longer reachable; store rows win.
    """
    mode = (archived or "false").strip().lower()
    if mode not in {"true", "false", "all"}:
        raise HTTPException(
            400, "archived must be one of: true, false, all"
        )
    records: list = []
    for store in _all_stores(state):
        records.extend(store.list())
    records = _filter_delegations(
        records,
        project_name=project_name,
        status=status,
        parent_task_id=parent_task_id,
    )
    if mode == "true":
        records = [r for r in records if r.archived]
    elif mode == "false":
        records = [r for r in records if not r.archived]
    records.sort(key=lambda d: d.created_at, reverse=True)
    # 2026-11-27: each row carries its question's summary, so a list
    # surface needs no per-row escalation request (the Children page
    # made four per row, and a 404 for each row without one).
    rows = [await _row_with_escalation(d, state) for d in records]
    response: dict = {"delegations": rows}
    if include_archived:
        from sweave.runtime.delegation_archive import (
            archived_project_aggregates,
        )

        all_records: list = []
        for store in _all_stores(state):
            all_records.extend(store.list())
        if project_name is not None:
            all_records = [
                r for r in all_records if r.project_name == project_name
            ]
        response["archived_projects"] = archived_project_aggregates(
            all_records, index=getattr(state, "archive_index", None)
        )
    return response


#: Characters of a question the list carries; the full record (options,
#: batches, permission detail) is ``GET .../escalation``.
ESCALATION_QUESTION_PREVIEW_CHARS = 300


async def _row_with_escalation(record, state: AppState) -> dict:
    """A record's dict plus its escalation summary (list and single GET).

    The escalation store stays the owner; this is a read projection.
    """
    row = record.to_dict()
    esc = None
    esc_store = getattr(state, "escalation_store", None)
    if esc_store is not None:
        try:
            esc = await esc_store.get(delegation_id=row["delegation_id"])
        except Exception:  # noqa: BLE001 -- a summary never fails the read
            esc = None
    row["escalation"] = _escalation_summary(esc)
    return row


def _escalation_summary(rec: dict | None) -> dict | None:
    """The list row's view of a delegation's escalation record, or None."""
    if not rec:
        return None
    question = str(rec.get("question") or "")
    if len(question) > ESCALATION_QUESTION_PREVIEW_CHARS:
        question = question[: ESCALATION_QUESTION_PREVIEW_CHARS - 1] + "…"
    return {
        "status": rec.get("status"),
        "kind": rec.get("kind") or "question",
        "audience": rec.get("audience") or "human",
        "question": question,
        "created_at": rec.get("created_at"),
    }


@router.get("/api/delegations/{delegation_id}")
async def get_delegation(
    delegation_id: str, state: AppState = Depends(get_state)
):
    for store in _all_stores(state):
        rec = store.get(delegation_id)
        if rec is not None:
            return await _row_with_escalation(rec, state)
    raise HTTPException(404, f"Delegation '{delegation_id}' not found")


@router.get("/api/delegations/{delegation_id}/detail")
async def get_delegation_detail(
    delegation_id: str, state: AppState = Depends(get_state)
):
    """M1.9 step 4: detail view (composed prompt + tool timeline +
    tokens + status timeline).

    The trace JSONL is the source of truth. A missing trace returns
    a minimal record (id + empty sections) -- never a 500. The UI
    detail view reads this endpoint and patches the sections in
    place (M1.8 no-rerender invariant; the same shape the
    ``sweave log`` CLI prints).

    M2.0: the record (estimate + created/completed stamps) is joined
    in for the ``estimate_vs_actual`` section; an id with no record
    (or no trace) still degrades to nulls, never a 500.

    M2.1: the record's ``review_request`` rides the same fold (echoed
    verbatim, None when absent) — the read side of the review
    seam, no new endpoint.

    M2.1-follow-up: the record's ``engine_session_id`` rides the
    same fold (per-delegation display + forensics).

    Review Phase 1 (follow-up spec B, subsumed): the record header
    (status/agent/task/output/error/stamps/blocking/attention) +
    the ``review_bundle`` pointer ride the same fold. Unknown id
    keeps the degrade contract (200 + nulls).

    USAGE_LEDGER Phase 0: the additive ``price`` key rides the same
    fold (record ``model`` + sidecar meta via the state's config
    manager; missing model/rates degrade to nulls, never a 500).

    2026-11-27: tool outputs ride as previews (``slim_detail``): the
    full payload of a long run was 4-7 MB. The rest of one output is
    ``GET /api/delegations/{id}/tools/{call_id}``.
    """
    from sweave.web.detail_view import slim_detail

    return slim_detail(_full_detail(delegation_id, state))


@router.get("/api/delegations/{delegation_id}/tools/{call_id}")
async def get_delegation_tool_call(
    delegation_id: str, call_id: str, state: AppState = Depends(get_state)
):
    """One tool call of a delegation, with its whole output.

    The detail payload carries outputs clipped to a preview; this is
    the rest, fetched when a row is expanded. 404 when the delegation's
    trace and transcript have no call with that id.
    """
    try:
        require_safe_identifier(call_id, field="call_id")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e
    from sweave.web.detail_view import find_tool_call

    found = find_tool_call(_full_detail(delegation_id, state), call_id)
    if found is None:
        raise HTTPException(404, f"no tool call '{call_id}' in '{delegation_id}'")
    return found


def _full_detail(delegation_id: str, state: AppState) -> dict:
    """The unslimmed detail fold for one delegation (both routes above)."""
    # 2026-10-02 security pass: the id reaches a filesystem path via
    # TraceLog.path_for; Starlette path params admit backslashes and
    # absolute paths, so a traversal-shaped id is a 400 here — not a
    # read outside the traces dir.
    try:
        require_safe_identifier(delegation_id, field="delegation_id")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e
    from sweave.web.detail_view import render_detail_view

    record = None
    for store in _all_stores(state):
        record = store.get(delegation_id)
        if record is not None:
            break

    # USAGE_LEDGER Phase 0 price fold. Reads `record`, so it MUST run
    # after the lookup above: it used to sit above it, so `record` was
    # unbound, the NameError was swallowed by the pricing-never-fails
    # except, and the price key silently degraded to null on every
    # delegation detail.
    meta_entry: dict | None = None
    model_str: str | None = None
    try:
        model_str = record.model if record is not None else None
        cm = getattr(state, "config_manager", None)
        get_meta = getattr(cm, "get_model_meta", None) if cm else None
        if callable(get_meta) and model_str:
            from sweave.stats.pricing import strip_variant

            meta_entry = get_meta(strip_variant(model_str)) or None
    except Exception:  # noqa: BLE001 -- pricing inputs never fail detail
        meta_entry = None

    # M2.2 follow-up: fix-round children ride the fold (oldest
    # first) so the detail surface shows the retry lineage.
    fix_rounds: list[dict] = []
    try:
        for _store in _all_stores(state):
            try:
                _records = _store.list()
            except Exception:  # noqa: BLE001
                continue
            for _r in _records:
                if getattr(_r, "fix_of", None) == delegation_id:
                    fix_rounds.append(
                        {
                            "delegation_id": _r.delegation_id,
                            "agent": _r.agent,
                            "status": _r.status,
                            "fix_round": getattr(_r, "fix_round", 0) or 0,
                        }
                    )
        fix_rounds.sort(key=lambda f: f["fix_round"])
    except Exception:  # noqa: BLE001
        fix_rounds = []
    return render_detail_view(
        delegation_id,
        trace_dir=state.traces_dir,
        estimate=record.estimate if record is not None else None,
        created_at=record.created_at if record is not None else None,
        completed_at=record.completed_at if record is not None else None,
        review_request=record.review_request if record is not None else None,
        engine_session_id=(
            record.engine_session_id if record is not None else None
        ),
        record=record.to_dict() if record is not None else None,
        review_bundle=record.review_bundle if record is not None else None,
        verdict=record.verdict if record is not None else None,
        fix_rounds=fix_rounds,
        model=model_str,
        meta_entry=meta_entry,
    )


# ---------------------------------------------------------------------------
# Optional convenience: block-wait for a delegation to reach a terminal state.
# Subject to the timeout in the query string (default 30s, max 600s).
# ---------------------------------------------------------------------------


@router.post("/api/delegations/{delegation_id}/wait")
async def wait_for_delegation(
    delegation_id: str,
    timeout: float = 30.0,
    state: AppState = Depends(get_state),
):
    if state.job_runner is None:
        raise HTTPException(503, "JobRunner not initialised")
    timeout = max(0.0, min(timeout, 600.0))
    delegation = await state.job_runner.wait(delegation_id, timeout=timeout)
    if delegation is None:
        raise HTTPException(404, f"Delegation '{delegation_id}' not found")
    return delegation.to_dict()


# ---------------------------------------------------------------------------
# Concurrent tools Step 2: the delivered-in-turn receipt (F2 ruling).
# The ONE writer of ``joined_in_turn_at``; the ChatLoop is a consumer
# (it must not re-deliver a child via synthesis).
# ---------------------------------------------------------------------------


@router.post("/api/delegations/{child_id}/joined")
async def mark_delegation_joined(
    child_id: str,
    request: JoinedIn,
    state: AppState = Depends(get_state),
):
    """Mark a child's result as delivered to its parent IN-TURN.

    The engine's joined ``defer`` calls this after it has the settled
    result in hand, so the ChatLoop knows the child needs no synthesis
    round. Refuses unless (a) the caller IS the child's
    ``parent_task_id`` and (b) the child is join-settled
    (``is_join_settled`` — the ONE settled rule; never an inline
    status set). Idempotent: an already-marked child returns the same
    success shape without re-writing the timestamp.
    """
    # 2026-10-02 security pass: both ids reach filesystem paths via
    # the store lookup (child_id -> per-project store paths,
    # caller_task_id -> record ids feeding TraceLog); validate at
    # entry, never trust them to be path-shaped downstream.
    try:
        require_safe_identifier(child_id, field="child_id")
        require_safe_identifier(request.caller_task_id, field="caller_task_id")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e

    # Lookup the child across all per-project stores exactly like the
    # read endpoints; update through the SAME store instance found.
    child = None
    child_store = None
    for store in _all_stores(state):
        rec = store.get(child_id)
        if rec is not None:
            child = rec
            child_store = store
            break
    if child is None:
        raise HTTPException(404, f"Delegation '{child_id}' not found")

    if child.parent_task_id != request.caller_task_id:
        logger.warning(
            "mark_delegation_joined: refused (caller is not the parent) "
            "child=%s caller=%s parent=%s",
            child_id,
            request.caller_task_id,
            child.parent_task_id,
        )
        raise HTTPException(
            409,
            f"rejected: delegation '{child_id}' was not deferred by "
            f"'{request.caller_task_id}' (its parent is "
            f"'{child.parent_task_id}') — only the deferring turn may "
            "mark a child delivered",
        )
    if not is_join_settled(child.status):
        logger.warning(
            "mark_delegation_joined: refused (child not join-settled) "
            "child=%s status=%s",
            child_id,
            child.status,
        )
        raise HTTPException(
            409,
            f"rejected: delegation '{child_id}' is not settled yet "
            f"(status={child.status}) — wait for the result, do not "
            "mark it delivered",
        )
    # Idempotent + race-safe: the compare-and-set expects the field to
    # still be unset, so a racing second caller cannot double-write;
    # its first-write already returned the same success shape.
    if child.joined_in_turn_at is not None:
        return _joined_response(child, created=False)
    updated = await child_store.update_if(
        child_id,
        lambda r: r.joined_in_turn_at is None,
        joined_in_turn_at=datetime.now(),
    )
    if updated is None:
        # A racing caller wrote between the read and the CAS — the
        # receipt already exists; idempotent success, no second write.
        fresh = child_store.get(child_id)
        if fresh is None or fresh.joined_in_turn_at is None:
            raise HTTPException(503, "delegation store write failed")
        return _joined_response(fresh, created=False)
    return _joined_response(updated, created=True)


def _joined_response(rec: Any, *, created: bool) -> dict:
    """One success shape for both the first write and the idempotent
    replay (the field's isoformat string rides along for the trace)."""
    stamp = getattr(rec, "joined_in_turn_at", None)
    return {
        "delegation_id": rec.delegation_id,
        "joined_in_turn": True,
        "created": created,
        "joined_in_turn_at": timestamps.stamp(stamp) if stamp is not None else None,
    }


# ---------------------------------------------------------------------------
# M1.4+M1.5 step 3: Human promotion (review -> done)
# ---------------------------------------------------------------------------
#
# A delegation that reaches ``review`` stays there until a human
# promotes it. R2's cross-review will call this same endpoint
# programmatically (the API is the automation seam). The plan
# (``docs/M1_4_5_PLAN.md`` step 3) extends the "human merges" rule
# to lifecycle promotion: the only path to ``done`` is this endpoint.
# ---------------------------------------------------------------------------


@router.post("/api/delegations/{delegation_id}/escalate")
async def escalate_delegation(
    delegation_id: str,
    request: EscalateRequest,
    state: AppState = Depends(get_state),
):
    """M1.9 step 3 (+ M1.11 kinds): ``ask_human`` / ``escalate``.

    Persists the escalation (one JSON file per asking delegation;
    survives server restarts), publishes
    ``specialist.escalated`` on the WS bus, and flips the asking
    delegation's ``needs_attention`` flag. The Children audit
    surfaces it; blocking ``question`` records hold the chat turn
    open in ChatLoop until answered or skipped (no deadline).

    The MCP server calls this endpoint via ``ask_human`` (kind=
    question, audience=human) and ``escalate`` (kind=escalation,
    audience=orchestrator). The skip path is
    ``POST /api/delegations/{id}/skip {confirmed: true}``.
    """
    if state.escalation_store is None:
        raise HTTPException(503, "EscalationStore not initialised")
    # Verify the asking delegation exists in the global per-project
    # registry (the MCP stdio server is stateless, so a stale id
    # could mean the delegation was deleted or never existed).
    found = False
    for store in _all_stores(state):
        if store.get(delegation_id) is not None:
            found = True
            break
    if not found:
        raise HTTPException(
            404, f"Delegation '{delegation_id}' not found"
        )
    # Batch (TOOL_CARDS step 3): questions[] wins over the legacy
    # question/options pair; store projects legacy as a 1-elem batch.
    questions = getattr(request, "questions", None)
    if questions:
        qs = [q for q in questions if isinstance(q, dict)]
        clean = [
            {"question": str(q.get("question") or "").strip(),
             "options": [str(o) for o in q["options"]] if q.get("options") else None}
            for q in qs
        ]
        clean = [q for q in clean if q["question"]]
        if len(clean) > 5:
            raise HTTPException(
                400,
                "rejected: at most 5 questions per escalation "
                "(batch cap; split into multiple asks)",
            )
        if clean:
            questions = clean
    rec = await state.escalation_store.create(
        delegation_id=delegation_id,
        question=request.question,
        options=request.options,
        kind=request.kind or "question",
        audience=request.audience or "human",
        questions=questions,
    )
    # Flip the asking delegation's needs_attention flag. Best-effort:
    # the persistence is the EscalationStore; the flag is the
    # renderer's cheap read-side indicator.
    for store in _all_stores(state):
        d = store.get(delegation_id)
        if d is not None:
            try:
                await store.update(delegation_id, needs_attention=True)
            except Exception:
                pass
            break
    return {
        "escalation_id": rec["escalation_id"],
        "delegation_id": rec["delegation_id"],
        "deadline_at": rec["deadline_at"],
        "status": rec["status"],
    }


@router.post("/api/delegations/{delegation_id}/answer")
async def answer_delegation(
    delegation_id: str,
    request: AnswerRequest,
    state: AppState = Depends(get_state),
):
    """M1.9 step 3: record the human's answer to an escalation.

    Returns the updated escalation (status=answered, response=<text>).
    Legacy timeout records (status=timeout, "no answer received")
    stay readable; new questions wait until answered or explicitly
    skipped (``POST …/skip``) rather than timing out.
    """
    if state.escalation_store is None:
        raise HTTPException(503, "EscalationStore not initialised")
    rec = await state.escalation_store.answer(
        delegation_id=delegation_id,
        response=request.response,
        answers=request.answers,
    )
    if rec is None:
        raise HTTPException(
            404, f"escalation for delegation '{delegation_id}' not found"
        )
    # Clear the asking delegation's needs_attention flag — unless the
    # delegation still owes attention elsewhere (M2.1 follow-up §A
    # step 1: an unpromoted review keeps the flag; the answer only
    # resolves the question). Same rule as the store flagger
    # (``_review_owes_promotion``) — the store fires first, the loop
    # is defense in depth.
    for store in _all_stores(state):
        d = store.get(delegation_id)
        if d is None:
            continue
        if _review_owes_promotion(d):
            break
        try:
            await store.update(delegation_id, needs_attention=False)
        except Exception:
            pass
        break
    # Session handoff: a resolved handoff-confirm escalation acts on the
    # human's answer (partial batch posts do not resolve, so never act).
    service = getattr(state, "handoff_service", None)
    if (
        service is not None
        and rec.get("resolved")
        and (rec.get("metadata") or {}).get("handoff") is True
    ):
        try:
            await service.on_confirm_answer(
                delegation_id, str(rec.get("response") or "")
            )
        except Exception:
            logger.exception("handoff confirm answer failed for %s", delegation_id)
    return rec


@router.post("/api/delegations/{delegation_id}/skip")
async def skip_delegation(
    delegation_id: str,
    request: SkipRequest,
    state: AppState = Depends(get_state),
):
    """M1.11: explicit human skip of a blocking question.

    The opencode-Esc equivalent. ``confirmed`` must be true — the
    UI's system-issued "are you sure?" dialog sets it before
    calling. Unconfirmed calls are rejected (409) so a fat-finger
    tap cannot silently drop the question. Resolves with
    ``status=skipped`` and clears ``needs_attention``; the waiting
    turn proceeds with best judgment.
    """
    if state.escalation_store is None:
        raise HTTPException(503, "EscalationStore not initialised")
    if not request.confirmed:
        raise HTTPException(
            409, "skip requires confirmed=true (system confirm dialog)"
        )
    rec = await state.escalation_store.skip(delegation_id=delegation_id)
    if rec is None:
        raise HTTPException(
            404, f"escalation for delegation '{delegation_id}' not found"
        )
    # Session handoff: nobody approved it, so nothing may stay queued.
    service = getattr(state, "handoff_service", None)
    if service is not None and (rec.get("metadata") or {}).get("handoff") is True:
        try:
            await service.abandon(delegation_id, "skipped by human")
        except Exception:
            logger.exception("handoff skip failed for %s", delegation_id)
    # Same review-aware rule as answer: the skip resolves the
    # question, but an unpromoted review still owes promotion.
    for store in _all_stores(state):
        d = store.get(delegation_id)
        if d is None:
            continue
        if _review_owes_promotion(d):
            break
        try:
            await store.update(delegation_id, needs_attention=False)
        except Exception:
            pass
        break
    return rec


@router.get("/api/delegations/{delegation_id}/escalation")
async def get_escalation(
    delegation_id: str,
    state: AppState = Depends(get_state),
):
    """M1.9 step 3 (+ M1.11 kinds): read the current escalation.

    Returns the full escalation record (question, options, kind,
    audience, status, response, deadline — ``deadline_at`` is null
    for no-timeout questions) or 404 if none exists.
    """
    if state.escalation_store is None:
        raise HTTPException(503, "EscalationStore not initialised")
    rec = await state.escalation_store.get(delegation_id=delegation_id)
    if rec is None:
        raise HTTPException(
            404, f"escalation for delegation '{delegation_id}' not found"
        )
    return rec


@router.post("/api/delegations/{delegation_id}/promote")
async def promote_delegation(
    delegation_id: str, state: AppState = Depends(get_state)
):
    """Promote a delegation from ``review`` to ``done`` (M1.4+M1.5 step 3).

    Only valid from ``review``; any other status returns 409. The
    delegation store is updated, the trace records ``status_changed``,
    ``delegation.status_changed`` is published on the WS event bus,
    and the bridged ``ChildSession.status`` (if any) is updated to
    ``done`` so the UI's Children tab reflects the new state.

    M2.1 follow-up §A step 1: promotion clears ``needs_attention``
    (the review no longer owes anything) — unless a question is
    still pending, which keeps the flag. The ``review_request`` is
    preserved as history (M2.1 ruling 3).
    """
    # Find the delegation across all known per-project stores.
    for store in _all_stores(state):
        rec = store.get(delegation_id)
        if rec is None:
            continue
        if rec.status != "review":
            raise HTTPException(
                409,
                f"delegation '{delegation_id}' is in status '{rec.status}'; "
                "only 'review' can be promoted to 'done'",
            )
        # Update the store. Use the same field set the runner uses
        # for its own _transition: status, completed_at, updated_at.
        # M2.1 follow-up §A step 1: promotion also clears
        # ``needs_attention`` (set on review entry) unless a question
        # is still pending — the flag means "answer OR promote".
        from datetime import datetime as _dt
        await store.update(
            delegation_id,
            status="done",
            completed_at=_dt.now(),
        )
        cleared = not await _has_pending_escalation(state, delegation_id)
        if cleared:
            await store.update(delegation_id, needs_attention=False)
        # Trace + WS: mirror the runner's _transition vocabulary so
        # observers (UI, R6) get the same shape they already consume.
        if state.event_bus is not None:
            await state.event_bus.publish(
                "delegation.status_changed",
                {
                    "delegation_id": delegation_id,
                    "status": "done",
                    "agent": rec.agent,
                    "task_id": rec.task_id,
                },
            )
        # Trace log: same shape as JobRunner._transition.
        from sweave.runtime.trace_log import TraceLog

        trace = TraceLog(delegation_id, base_dir=state.traces_dir)
        trace.append(
            "status_changed",
            {"status": "done", "agent": rec.agent, "source": "human_promote"},
        )
        if cleared:
            trace.append(
                "attention_flag",
                {
                    "delegation_id": delegation_id,
                    "value": False,
                    "source": "human_promote",
                },
            )
        trace.close()
        # Worktree isolation lifecycle: human promotion to done
        # retires the task tree like the runner's own settle path
        # (review kept it for inspection; the branch is kept).
        # Best-effort via the runner helper; never fails promotion.
        try:
            runner = getattr(state, "job_runner", None)
            remover = getattr(runner, "_remove_task_worktree", None)
            if remover is not None:
                from sweave.runtime.trace_log import TraceLog as _TraceLog

                await remover(
                    rec,
                    _TraceLog(delegation_id, base_dir=state.traces_dir),
                )
        except Exception:  # noqa: BLE001
            pass
        # UI v1 compat bridge: update the ChildSession.status in the
        # parent session so the Children tab re-renders. The bridge
        # write-through is best-effort: a missing parent (orphan
        # delegation) leaves the child stale; R4 removes the bridge.
        _sync_bridged_child_status(state, delegation_id, "done")
        return store.get(delegation_id).to_dict()  # type: ignore[union-attr]
    raise HTTPException(404, f"Delegation '{delegation_id}' not found")


@router.post("/api/delegations/{delegation_id}/verdict")
async def record_verdict(
    delegation_id: str, verdict: VerdictIn, state: AppState = Depends(get_state)
):
    """Record a reviewer verdict on a ``review``-status delegation (M2.2).

    Only valid from ``review`` (409 from any other status; 404
    unknown). A ``request_changes`` verdict requires non-empty
    ``comments`` (400 — a rejection with no reason is unactionable).

    Advisory ONLY: the status stays ``review``, ``needs_attention``
    stays set (the review still owes a promote-or-answer), and
    nothing auto-promotes — the human-promotes ruling stands, and
    R2 automation calls the promote endpoint later. The verdict is
    kept as history on promote. Trace ``verdict_recorded`` + WS
    ``delegation.verdict_recorded`` mirror the promote vocabulary
    so observers get the same shape (the API is the automation
    seam; no UI changes this round).

    M2.2 follow-up (fix rounds): a ``request_changes`` verdict also
    resolves the fix. In ``direct`` mode (routing default) the fix
    child spawns immediately (assignee = ``fix_assignee`` or the
    original agent); in ``supervised`` mode the verdict records a
    proposal and a human spawns it via the fix-round endpoint.
    Beyond ``review_fix_max_rounds`` (or when a fix for this
    verdict already exists) the verdict still records — judgment
    is never blocked, only the auto-retry — and the response names
    the refusal (``fix_rejected``). The response is the record dict
    plus the ``fix_round_spawned`` / ``fix_proposed`` /
    ``fix_rejected`` envelope (all None when N/A).
    """
    if verdict.decision == "request_changes" and not verdict.comments.strip():
        raise HTTPException(
            400, "request_changes requires non-empty comments",
        )
    # Find the delegation across all known per-project stores.
    for store in _all_stores(state):
        rec = store.get(delegation_id)
        if rec is None:
            continue
        if rec.status != "review":
            raise HTTPException(
                409,
                f"delegation '{delegation_id}' is in status '{rec.status}'; "
                "only 'review' can carry a verdict",
            )
        return await _record_verdict(state, store, rec, verdict)
    raise HTTPException(404, f"Delegation '{delegation_id}' not found")


async def _record_verdict(state: AppState, store: Any, rec: Any, verdict: VerdictIn) -> dict:
    """Record *verdict* on *rec* (already checked to be in ``review``)
    and resolve the fix round. One writer for both callers: the human /
    automation route above and the reviewer's tool route
    (``POST /api/mcp/verdict``)."""
    delegation_id = rec.delegation_id
    await store.update(
        delegation_id,
        verdict={
            "decision": verdict.decision,
            "comments": verdict.comments,
            "confidence": verdict.confidence,
            "reviewer": verdict.reviewer,
            "decided_at": timestamps.stamp(),
            "gotcha_hits": list(verdict.gotcha_hits),
            "output_claims_checked": verdict.output_claims_checked,
            "fix_assignee": verdict.fix_assignee,
        },
    )
    if state.event_bus is not None:
        await state.event_bus.publish(
            "delegation.verdict_recorded",
            {
                "delegation_id": delegation_id,
                "decision": verdict.decision,
                "reviewer": verdict.reviewer,
                "agent": rec.agent,
                "task_id": rec.task_id,
            },
        )
    from sweave.runtime.trace_log import TraceLog

    trace = TraceLog(delegation_id, base_dir=state.traces_dir)
    trace.append(
        "verdict_recorded",
        {
            "decision": verdict.decision,
            "reviewer": verdict.reviewer,
        },
    )
    trace.close()
    out = store.get(delegation_id).to_dict()  # type: ignore[union-attr]
    out["fix_round_spawned"] = None
    out["fix_proposed"] = None
    out["fix_rejected"] = None
    if verdict.decision == "request_changes":
        await _resolve_fix_outcome(state, store, rec, verdict, out)
    return out


class McpVerdictIn(BaseModel):
    """The reviewer's ``verdict`` tool call. The caller never names the
    target: it is derived from the caller's own record
    (:func:`sweave.runtime.review.review_target_of`). Loose types on
    purpose: a bad value answers a ``rejected:`` line, never a 422."""

    model_config = {"extra": "ignore"}

    caller_delegation_id: Any = None
    decision: Any = None
    comments: Any = ""
    confidence: Any = None
    fix_assignee: Any = None


#: The longest verdict comment a reviewer may file (the human route has
#: no cap; an agent's comment rides into prompts and the UI).
VERDICT_COMMENTS_MAX_CHARS = 20_000


@router.post("/api/mcp/verdict", dependencies=[Depends(_check_mcp_token)])
async def mcp_verdict(body: McpVerdictIn, state: AppState = Depends(get_state)) -> dict:
    """A reviewer files its verdict on the task it was started to review.

    Slash-commands run 2 finding 1 (2026-11-26): the verdict route had no
    agent tool, so the reviewer escalated to an orchestrator whose turn
    had ended and the verdict was never read. Answers one contract line
    (``verdict:`` or ``rejected:``), like the handoff tool routes.
    """
    return {"text": await _verdict_line(state, body)}


async def _verdict_line(state: AppState, body: McpVerdictIn) -> str:
    from sweave.runtime.review import review_target_of

    caller_id = body.caller_delegation_id
    try:
        caller_id = require_safe_identifier(caller_id, field="caller_delegation_id")
    except UnsafeIdentifier:
        return (
            "rejected: no delegation identity on this turn (runtime wiring — "
            "end your turn and report it; do not invent an id)"
        )
    if body.decision not in ("approve", "request_changes"):
        return (
            "rejected: 'decision' must be approve or request_changes "
            "— fix the call and retry"
        )
    comments = body.comments if isinstance(body.comments, str) else ""
    comments = comments.strip()[:VERDICT_COMMENTS_MAX_CHARS]
    if body.decision == "request_changes" and not comments:
        return (
            "rejected: request_changes needs comments naming the blocking "
            "findings — fix the call and retry"
        )
    confidence = body.confidence
    if isinstance(confidence, bool) or not isinstance(confidence, int | float):
        confidence = None
    elif not 0.0 <= float(confidence) <= 1.0:
        confidence = None
    assignee = body.fix_assignee if isinstance(body.fix_assignee, str) else None
    for store in _all_stores(state):
        caller = store.get(caller_id)
        if caller is None:
            continue
        target, rejection = review_target_of(caller, store)
        if rejection is not None:
            return rejection
        verdict = VerdictIn(
            decision=body.decision,
            comments=comments,
            confidence=confidence,
            reviewer=f"{caller.agent} ({caller.delegation_id})",
            fix_assignee=(assignee.strip() or None) if assignee else None,
        )
        try:
            out = await _record_verdict(state, store, target, verdict)
        except HTTPException as exc:
            return f"rejected: {exc.detail}"
        return _verdict_text(target, body.decision, out)
    return (
        "rejected: no delegation identity on this turn (runtime wiring — "
        "end your turn and report it; do not invent an id)"
    )


def _verdict_text(target: Any, decision: str, out: dict) -> str:
    head = f"verdict: {decision} recorded on {target.delegation_id} ({target.agent})"
    if decision == "approve":
        return f"{head}; the human promotes it. End your turn with your summary."
    spawned = out.get("fix_round_spawned")
    proposed = out.get("fix_proposed")
    refused = out.get("fix_rejected")
    if isinstance(spawned, dict) and spawned:
        tail = (
            f"fix round {spawned.get('fix_round', '?')} started "
            f"({spawned.get('delegation_id', '?')}, agent {spawned.get('agent', '?')})"
        )
    elif isinstance(proposed, dict) and proposed:
        tail = (
            f"fix round {proposed.get('fix_round', '?')} proposed "
            f"(agent {proposed.get('agent', '?')}); the human starts it"
        )
    elif refused:
        tail = f"no fix round: {refused}"
    else:
        tail = "no fix round"
    return f"{head}; {tail}. End your turn with your summary."


def _effective_review_fix(state: AppState, project_name: str | None) -> tuple[str, int]:
    """(mode, max_rounds) for a project (overlay-aware, never raises).

    The delegation's own project names its routing (task scope, not
    focus scope); unknown/missing projects fall back to global.
    An unknown mode value (hand-edited rules) degrades to direct —
    fire-and-forget stays the default posture, loudly (warning).
    """
    try:
        routing = state.config_manager.get_routing()
        project_dir = None
        if project_name is not None:
            try:
                from sweave.projects import project_manager

                proj = (
                    project_manager.get_project(project_name)
                    if project_manager is not None
                    else None
                )
                if proj is not None:
                    project_dir = proj.path
            except Exception:  # noqa: BLE001
                project_dir = None
        if project_dir is not None:
            try:
                routing = state.config_manager.get_routing_for_project(project_dir)
            except Exception:  # noqa: BLE001
                pass
        mode = getattr(routing, "review_fix_mode", "direct") or "direct"
        if mode not in ("direct", "supervised"):
            logger.warning(
                "review_fix_mode %r unknown; degrading to 'direct'", mode
            )
            mode = "direct"
        try:
            max_rounds = int(getattr(routing, "review_fix_max_rounds", 2))
        except (TypeError, ValueError):
            max_rounds = 2
        return mode, max(0, max_rounds)
    except Exception:  # noqa: BLE001
        return "direct", 2


def _find_fix_children(state: AppState, delegation_id: str) -> list:
    """Records already spawned as fix rounds of *delegation_id*."""
    found = []
    for store in _all_stores(state):
        try:
            records = store.list()
        except Exception:  # noqa: BLE001
            continue
        for r in records:
            if getattr(r, "fix_of", None) == delegation_id:
                found.append(r)
    return found


def _build_fix_task(rec, *, comments: str, reviewer: str, fix_round: int) -> str:
    """Task text for a fix-round child (greppable round marker).

    Carries the lineage pointer (branch/worktree of the code under
    review): the fix tree is cut from that branch, and the pointer
    keeps the linkage visible in Children even so.
    """
    who = reviewer or "reviewer"
    branch = getattr(rec, "branch", None) or "(no branch)"
    worktree = getattr(rec, "worktree_path", None) or "(no worktree)"
    return (
        f"[fix-round {fix_round} for {rec.task_id}] Address review findings.\n\n"
        f"Reviewer ({who}): {comments.strip()}\n\n"
        f"Code under review: branch {branch} (worktree {worktree}) — "
        f"your tree starts from this branch.\n\n"
        f"Original task: {rec.task or ''}".rstrip()
    )


async def _spawn_fix_child(
    state: AppState,
    store,
    rec,
    *,
    assignee: str | None,
    comments: str,
    reviewer: str,
    source: str,
) -> dict:
    """Spawn one fix-round child; envelope dict or raises HTTPException.

    Guards (in order): bound (409), double-spawn (409), no runner
    (503 — direct auto-spawn only; the fix endpoint requires the
    runner too, but verdict-time degrade covers runner-less states).
    ``source`` is ``verdict_auto`` | ``fix_endpoint`` (trace honesty).
    """
    mode, max_rounds = _effective_review_fix(state, rec.project_name)
    del mode  # the caller (not the spawn) owns the mode decision
    fix_round = (getattr(rec, "fix_round", 0) or 0) + 1
    if fix_round > max_rounds:
        from sweave.runtime.trace_log import TraceLog as _TraceLog

        _TraceLog(rec.delegation_id, base_dir=state.traces_dir).append(
            "fix_round_rejected",
            {"reason": "max_rounds_exceeded", "round": fix_round, "max": max_rounds},
        )
        raise HTTPException(
            409,
            f"fix round {fix_round} exceeds review_fix_max_rounds={max_rounds}; "
            "judgment recorded, auto-retry refused",
        )
    existing = [
        r for r in _find_fix_children(state, rec.delegation_id)
        if (getattr(r, "fix_round", 0) or 0) >= fix_round
    ]
    if existing:
        raise HTTPException(
            409,
            f"fix round {fix_round} already spawned "
            f"({existing[0].delegation_id}); not spawning a duplicate",
        )
    runner = getattr(state, "job_runner", None)
    submit = getattr(runner, "submit", None) if runner is not None else None
    if not callable(submit):
        raise HTTPException(503, "job runner not initialised; fix round cannot spawn")
    agent = (assignee or "").strip() or rec.agent
    child = await submit(
        agent,
        _build_fix_task(rec, comments=comments, reviewer=reviewer, fix_round=fix_round),
        parent_session_id=rec.parent_session_id,
        project_name=rec.project_name,
        parent_task_id=rec.delegation_id,
        depth=getattr(rec, "depth", 0) or 0,
        chain_root_id=getattr(rec, "chain_root_id", None) or rec.delegation_id,
        blocking=False,
        fix_of=rec.delegation_id,
        fix_round=fix_round,
    )
    from sweave.runtime.trace_log import TraceLog as _TraceLog

    _TraceLog(rec.delegation_id, base_dir=state.traces_dir).append(
        "fix_round_spawned",
        {
            "child": child.delegation_id,
            "agent": agent,
            "round": fix_round,
            "source": source,
        },
    )
    return {
        "delegation_id": child.delegation_id,
        "task_id": child.task_id,
        "agent": agent,
        "fix_round": fix_round,
    }


async def _resolve_fix_outcome(state, store, rec, verdict: VerdictIn, out: dict) -> None:
    """Fill the verdict-response fix envelope (direct spawns, else proposes).

    Never raises: every failure mode degrades to a named envelope
    value (the verdict itself is already recorded — judgment is
    never blocked, only the auto-retry).
    """
    from sweave.runtime.trace_log import TraceLog as _TraceLog

    try:
        mode, max_rounds = _effective_review_fix(state, rec.project_name)
        fix_round = (getattr(rec, "fix_round", 0) or 0) + 1
        assignee = (verdict.fix_assignee or "").strip() or rec.agent
        if fix_round > max_rounds:
            _TraceLog(rec.delegation_id, base_dir=state.traces_dir).append(
                "fix_round_rejected",
                {"reason": "max_rounds_exceeded", "round": fix_round, "max": max_rounds},
            )
            out["fix_rejected"] = (
                f"fix round {fix_round} exceeds review_fix_max_rounds={max_rounds}"
            )
            return
        if mode == "supervised":
            _TraceLog(rec.delegation_id, base_dir=state.traces_dir).append(
                "fix_round_proposed",
                {"agent": assignee, "round": fix_round},
            )
            out["fix_proposed"] = {"agent": assignee, "fix_round": fix_round}
            return
        try:
            out["fix_round_spawned"] = await _spawn_fix_child(
                state, store, rec,
                assignee=assignee,
                comments=verdict.comments,
                reviewer=verdict.reviewer,
                source="verdict_auto",
            )
        except HTTPException as exc:
            # Bound/guard/runner failures degrade (direct mode with
            # no runner in minimal states proposes instead of 500).
            if exc.status_code == 503:
                _TraceLog(rec.delegation_id, base_dir=state.traces_dir).append(
                    "fix_round_proposed",
                    {"agent": assignee, "round": fix_round, "reason": "no_runner"},
                )
                out["fix_proposed"] = {"agent": assignee, "fix_round": fix_round}
            else:
                out["fix_rejected"] = exc.detail
    except Exception as exc:  # noqa: BLE001
        logger.warning("verdict fix resolution failed: %s", exc)
        out["fix_rejected"] = f"fix resolution failed: {exc}"


@router.post("/api/delegations/{delegation_id}/fix-round")
async def spawn_fix_round(
    delegation_id: str, request: FixRoundIn, state: AppState = Depends(get_state)
):
    """Manually spawn a fix-round child (the supervised-mode path).

    The delegation must sit in ``review`` with a ``request_changes``
    verdict (409 otherwise; 404 unknown) — judge first, then fix.
    Assignee = body ``assignee`` or the verdict's ``fix_assignee``
    or the original agent. The ``review_fix_max_rounds`` bound and
    the double-spawn guard apply here too (409 with reason); a human
    who needs more rounds raises the bound via the rules endpoint.
    Returns the fix child's record.
    """
    for store in _all_stores(state):
        rec = store.get(delegation_id)
        if rec is None:
            continue
        if rec.status != "review":
            raise HTTPException(
                409,
                f"delegation '{delegation_id}' is in status '{rec.status}'; "
                "only 'review' can spawn a fix round",
            )
        verdict = getattr(rec, "verdict", None) or {}
        if not isinstance(verdict, dict) or verdict.get("decision") != "request_changes":
            raise HTTPException(
                409,
                f"delegation '{delegation_id}' has no request_changes verdict; "
                "record one before spawning a fix round",
            )
        comments = (verdict.get("comments") or "").strip()
        if not comments:
            raise HTTPException(409, "the verdict carries no comments to fix from")
        assignee = (
            (request.assignee or "").strip()
            or (verdict.get("fix_assignee") or "").strip()
            or rec.agent
        )
        spawned = await _spawn_fix_child(
            state, store, rec,
            assignee=assignee,
            comments=comments,
            reviewer=verdict.get("reviewer") or "",
            source="fix_endpoint",
        )
        for fix_store in _all_stores(state):
            child = fix_store.get(spawned["delegation_id"])
            if child is not None:
                return child.to_dict()
        return spawned
    raise HTTPException(404, f"Delegation '{delegation_id}' not found")


def _sync_bridged_child_status(
    state: AppState, delegation_id: str, new_status: str
) -> None:
    """Update the bridged ChildSession.status for a promotion.

    The runner wrote a ``ChildSession`` carrying ``delegation_id`` on
    submit (M1.1 step 4 bridge). The Children tab reads from the
    session, not the delegation directly, so a status change on the
    delegation needs to be mirrored back to the child entry for the
    UI to update.

    Walk every session known to the project manager; for the one whose
    ``children`` includes a child with our ``delegation_id``, set its
    status and persist. The walk is cheap (sessions are in-memory; the
    typical project has one or two active sessions at a time) and
    avoids needing to thread the parent_session_id through the
    delegation record.
    """
    from sweave.projects import project_manager

    if project_manager is None:
        return
    for proj in project_manager.list_projects():
        for session in project_manager.list_sessions(proj.name):
            mutated = False
            for child in session.children:
                if child.delegation_id == delegation_id:
                    child.status = new_status
                    mutated = True
            if mutated:
                project_manager.save_session(session)


# ---------------------------------------------------------------------------
# SubAgentRun (M1.1 step 4): ephemeral, capped. R2's /investigate is the
# primary consumer; M1.1 ships the API surface but no orchestrator-side
# caller yet. ``project_name`` is the same default-as-v2-task contract
# so the run lands in the active project's audit trail (R2 may consume
# the project_name to scope the read).
# ---------------------------------------------------------------------------


@router.post("/api/subagent-runs")
async def start_subagent_run(
    request: SubAgentRunStart, state: AppState = Depends(get_state)
):
    if state.subagent_runs is None:
        raise HTTPException(503, "SubAgentRunStore not initialised")
    run = SubAgentRun(
        agent=request.agent,
        purpose=request.purpose,
        parent_session_id=request.parent_session_id,
        project_name=request.project_name,
        status="running",
    )
    await state.subagent_runs.add(run)
    return run.to_dict()


@router.get("/api/subagent-runs")
async def list_subagent_runs(
    agent: Optional[str] = None,
    purpose: Optional[str] = None,
    status: Optional[str] = None,
    state: AppState = Depends(get_state),
):
    if state.subagent_runs is None:
        return {"runs": []}
    runs = state.subagent_runs.list()
    if agent is not None:
        runs = [r for r in runs if r.agent == agent]
    if purpose is not None:
        runs = [r for r in runs if r.purpose == purpose]
    if status is not None:
        runs = [r for r in runs if r.status == status]
    return {"runs": [r.to_dict() for r in runs]}


@router.get("/api/subagent-runs/{run_id}")
async def get_subagent_run(run_id: str, state: AppState = Depends(get_state)):
    if state.subagent_runs is None:
        raise HTTPException(503, "SubAgentRunStore not initialised")
    run = state.subagent_runs.get(run_id)
    if run is None:
        raise HTTPException(404, f"SubAgentRun '{run_id}' not found")
    return run.to_dict()


@router.post("/api/subagent-runs/{run_id}/finish")
async def finish_subagent_run(
    run_id: str, request: SubAgentRunFinish, state: AppState = Depends(get_state)
):
    if state.subagent_runs is None:
        raise HTTPException(503, "SubAgentRunStore not initialised")
    run = await state.subagent_runs.update(
        run_id,
        status=request.status,
        output_summary=request.output_summary,
        finished_at=datetime.now(),
    )
    if run is None:
        raise HTTPException(404, f"SubAgentRun '{run_id}' not found")
    return run.to_dict()
