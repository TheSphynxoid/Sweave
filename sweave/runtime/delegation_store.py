"""Delegation records.

A :class:`Delegation` is one *implementation work* request to a specialist
agent. The state machine (queued → running → review → done/failed) and the
core identification fields are stable across schema versions; the
:data:`SCHEMA_VERSION` on every record is what lets us widen the field
set without losing old data.

Schema history
--------------
* **v1** (M1.prep): identity + status + timings + parent_session_id +
  project_name + output/error. In-memory only; no worktree / PR / chain
  fields.
* **v2** (M1.1): adds ``worktree_path``, ``branch``, ``pr_url``,
  ``parent_task_id`` (deferral chain — None means orchestrator-initiated),
  and ``manifest`` (a structured self-report from the specialist). Per-
  project disk persistence lives one level up (M1.1 step 2) — this module
  is just the record + the store API.
* **v3** (M1.6): adds ``depth`` (chain depth; 0 for orchestrator's
  own delegation, +1 per defer), ``chain_root_id`` (the root of the
  deferral chain; used for budget accumulation + parent gating), and
  ``coordination_tokens`` (tiktoken estimate of the orchestrator turns
  + defer payloads + result summaries in this delegation; specialist
  internal work is NOT counted). ``from_dict`` migrates v2 records
  forward (defaults fill in).
* **v4** (M1.7): adds ``kind`` (``"task"`` implementation delegation
  vs ``"chat"`` orchestrator conversation turn; pre-M1.7 records
  default to ``"task"``).
* **v5** (M1.9): adds ``needs_attention`` (an ``ask_human`` call is
  currently pending for this delegation; pre-M1.9 records default to
  False).
* **v6** (M1.13): adds ``archived`` / ``archived_at`` (ARCHIVE-not-
  delete sub-state; pre-M1.13 records default to False / None).
* **v7** (M2.0): adds ``estimate`` (caller-supplied
  ``{tokens, seconds}`` or None; record only — no enforcement, no
  calibration; pre-M2.0 records default to None).
* **v8** (M2.1): adds ``blocking`` (wait-set opt-in at submit;
  default False — fire-and-forget into the Children lane) and
  ``review_request`` (embedded review-request record attached when a
  delegation lands in ``review``; pre-M2.1 records default to
  None).
* **v9** (M2.1 follow-up): adds ``engine_session_id`` (the engine
  session that ran the delegation; None for pre-change records and
  paths that never reached a session).
* **v10** (review deepening Phase 1): adds ``review_bundle``
  (pointer ``{path, bytes, truncated, scope}`` at the transition-
  time diff artifact; None for pre-change records and degraded
  captures without a diff file).
* **v14** (session handoff v1): adds ``target_session_id`` (the
  session a ``kind="handoff"`` record hands work to), ``report`` (the
  structured :class:`HandoffReport` it sends back) and
  ``report_seen_at`` (when the source session first saw it); None for
  pre-change records.
* **v15** (session tree): adds ``detached_at`` (when the user detached a
  handoff's target session; written once by ``HandoffService.detach``);
  None for pre-change records.
* **v16** (concurrent-tools plan Step 2): adds ``joined_in_turn_at``
  (when the child's result was delivered to its parent **in-turn** via
  the ``joined`` endpoint; the ChatLoop excludes such children from the
  synthesis join set). Written once by ``POST
  /api/delegations/{id}/joined``; None for pre-change records.
* **v18** (model variants, 2026-11-30): adds ``variant`` beside
  ``model``. ``model`` is ``provider/model_id`` only, never a ``+``; a
  pre-change record's ``model+variant`` is split on load
  (``sweave.models_ref``), and so is one handed to the constructor.
* **v19** (build stamp): adds ``build_stamp`` — ``{backend, commit,
  dirty}`` from :func:`sweave.version.process_build_stamp` at MINT time
  (which Sweave build produced this run). ``None`` on records written
  before the stamp existed; a load never re-stamps (the stamp names
  the build that PRODUCED the record — a load-time re-stamp would
  forge it).
* **v20** (review choice, 2026-11-30 user ruling): adds
  ``review_choice`` — the orchestrator's submit-time decision on the
  AUTOMATIC reviewer (``None`` = not stated, reviewed exactly as
  before; ``True`` = explicit ask; ``False`` = no automatic reviewer,
  the record still lands in ``review`` for the human to promote) — and
  ``review_choice_reason`` (the why, required when ``False``, capped
  at 2000 chars). One writer: the v2 submit path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, TypedDict

from sweave.harness.base import ModelRef
from sweave.runtime.handoff_types import HANDOFF_KIND, HandoffReport
from sweave.runtime.locking import atomic_write_json
from sweave.timestamps import parse_stamp, stamp

logger = logging.getLogger(__name__)


SCHEMA_VERSION = 20
SCHEMA_VERSION_PREP = 1  # M1.prep records
SCHEMA_VERSION_V2 = 2  # M1.1 records
SCHEMA_VERSION_V3 = 3  # M1.6 records
SCHEMA_VERSION_V4 = 4  # M1.7 records (chat kind)
SCHEMA_VERSION_V5 = 5  # M1.9 records (needs_attention)
SCHEMA_VERSION_V6 = 6  # M1.13 records (archived / archived_at)
SCHEMA_VERSION_V7 = 7  # M2.0 records (estimate)
SCHEMA_VERSION_V8 = 8  # M2.1 records (blocking + review_request)
SCHEMA_VERSION_V9 = 9  # M2.1-follow-up records (engine_session_id)
SCHEMA_VERSION_V10 = 10  # Review Phase 1 records (review_bundle)
SCHEMA_VERSION_V11 = 11  # per-specialist worktree policy (worktree_owned)
SCHEMA_VERSION_V12 = 12  # M2.2 records (verdict)
SCHEMA_VERSION_V13 = 13  # M2.2 follow-up records (fix_of + fix_round)
SCHEMA_VERSION_V14 = 14  # session handoff records (target_session_id + report)
SCHEMA_VERSION_V15 = 15  # session tree records (detached_at)
SCHEMA_VERSION_V16 = 16  # concurrent-tools Step 2 records (joined_in_turn_at)
SCHEMA_VERSION_V17 = 17  # review packet records (base_commit + reason)
SCHEMA_VERSION_V18 = 18  # model variants records (variant)
SCHEMA_VERSION_V19 = 19  # build stamp records (build_stamp)
SCHEMA_VERSION_V20 = 20  # review-choice records (review_choice + reason)

# Status transitions (closed set; JobRunner enforces them):
#   queued   -> running
#   running  -> review | done | failed
#   review   -> done | failed
#   done     (terminal)
#   failed   (terminal)
VALID_STATUSES = {"queued", "running", "review", "done", "failed"}


#: Join-settled statuses (M2.1) — the ONE settled rule both waits
#: share (ChatLoop synthesis join + JobRunner parent gate; no second
#: drift). ``review`` is join-terminal by design: promotion is
#: explicit and may lag, so a never-promoted child must not wedge
#: its parent — the pending review-request stays auditable via the
#: ``review_requested`` / ``wait_set_scoped`` trace events + the
#: Children lane, never silently absorbed.
JOIN_SETTLED_STATUSES = frozenset({"done", "failed", "review"})


#: Canonical user-cancel error (Stop button, 2026-09-14). The status
#: stays ``"failed"`` — the closed VALID_STATUSES set is untouched,
#: so joins, boot recovery, and the archive sweep need no change.
#: Forensics distinguishes a deliberate stop (this text) from a
#: server death (``interrupted by ...``).
CANCELLED_BY_USER_ERROR = "[chat error: cancelled by user]"


def is_join_settled(status: str | None) -> bool:
    """True when a child in *status* counts as settled for the join."""
    return status in JOIN_SETTLED_STATUSES


def in_join_set(record: Any) -> bool:
    """True when *record* belongs to the synthesis join set.

    The wait-set flag is opt-in at submit (``blocking=True``);
    ``False`` (the default) = fire-and-forget into the Children
    lane. ``getattr``-based so pre-M2.1 records (or duck-typed
    doubles) without the field read as non-blocking.
    """
    return bool(getattr(record, "blocking", False))


def was_delivered_in_turn(record: Any) -> bool:
    """True when *record*'s result was already delivered to its parent
    in-turn (the ``joined`` endpoint wrote the receipt).

    Distinct from :func:`in_join_set` on purpose: that answers the
    BLOCKING flag (which waits exist) — this answers DELIVERY (which
    joined children must not be re-delivered by the ChatLoop's
    synthesis round). The JobRunner parent gate shares in_join_set
    deliberately (two waits, one rule) and must NOT gain this
    exclusion. ``getattr``-based so pre-v16 records (or duck-typed
    doubles) without the field read as not-delivered.
    """
    return getattr(record, "joined_in_turn_at", None) is not None


def resolve_blocking(requested: bool | None, parent: Any | None) -> bool:
    """Resolve the wait-set flag for one submit (2026-09-14 ruling).

    An explicit ``True``/``False`` always wins. When omitted (``None``)
    a child of a chat-turn delegation (``parent.kind == "chat"`` — the
    orchestrator's own turn) joins the synthesis wait-set by default:
    the orchestrator defers because it needs the answer, and an
    un-joined child strands the turn with an empty synthesis. Every
    other submit (top-level tasks, nested specialist defers, unknown
    parent) keeps the M2.1 fire-and-forget default (``False``).

    ``getattr``-based so duck-typed parents without ``kind`` read as
    non-chat (legacy behaviour, never a crash on the submit path).
    """
    if requested is not None:
        return requested
    if parent is not None and getattr(parent, "kind", "task") == "chat":
        return True
    return False


def is_ceiling_trip_error(error_text: Any | None) -> bool:
    """True iff an in-band turn error is an iteration-ceiling trip.

    Contract with the engine sidecar (``harness/engine.py`` maps the
    sidecar's SSE ``error`` event to ``[chat error: {code}: {msg}]``,
    and the loop throws ``code="max_steps"`` with a ``max loop
    iterations (N)`` message). Health trips (doom / stuckness /
    volume) carry concrete proof of no-progress and keep failing
    fast; the ceiling carries none, so callers convert it into a
    keep/stop question (soft-cap ruling 2026-09-16) instead.
    Substring-based like the chat loop's stale-session markers —
    the harness wraps verbatim exactly once, never nested.
    """
    if not error_text or not isinstance(error_text, str):
        return False
    return "max_steps" in error_text and "max loop iterations" in error_text


def read_resume_note(trace: Any, reason: str = "max_steps") -> dict[str, Any]:
    """Best-effort: the latest ``step.boundary`` handoff payload for
    *reason* from the trace file behind *trace* (a ``TraceLog`` or
    duck-typed double with ``delegation_id`` / ``base_dir``), or {}.

    The resume note (iterations + tool calls + files touched) is what a
    keep/stop question quotes so the human decides on evidence, and
    what a continuation turn resumes from. Never raises: callers
    fall back to generic question text.
    """
    try:
        from sweave.runtime.trace_log import read_trace

        delegation_id = getattr(trace, "delegation_id", "")
        base_dir = getattr(trace, "base_dir", None)
        if not delegation_id or base_dir is None:
            return {}
        events = read_trace(delegation_id, base_dir=base_dir)
    except Exception:  # noqa: BLE001
        return {}
    for event in reversed(events):
        if (
            isinstance(event, dict)
            and event.get("event") == "step.boundary"
            and event.get("reason") == reason
        ):
            payload = event.get("handoff")
            return dict(payload) if isinstance(payload, dict) else {}
    return {}


def ceiling_question_text(agent_name: str, resume_note: dict[str, Any]) -> str:
    """Keep/stop question text for an iteration-ceiling hold.

    Quotes the resume note (iterations + tool calls + files) so the
    human decides on evidence. Shared by the runner and chat
    conversions — one wording, one card.
    """
    iterations = resume_note.get("iterations")
    tool_calls = resume_note.get("toolCalls")
    if isinstance(iterations, int) and iterations > 0:
        detail = (
            f"reached the iteration ceiling "
            f"({iterations} iterations"
            f"{f', {tool_calls} tool calls' if isinstance(tool_calls, int) else ''})"
        )
    else:
        detail = "reached the iteration ceiling"
    files = resume_note.get("filesTouched") or []
    files_bit = (
        f" Files touched so far: {', '.join(str(f) for f in files[:8])}."
        if isinstance(files, list) and files
        else ""
    )
    return (
        f"'{agent_name}' {detail} with healthy work still going."
        f"{files_bit} The full session is kept — keep going for "
        f"another full window, or stop it?"
    )


def _now() -> datetime:
    return datetime.now()


class Manifest(TypedDict, total=False):
    """Specialist self-report attached to a Delegation (M1.1).

    All fields are optional at write time. The specialist is expected to
    produce this via a prompt convention; generation itself is M1.6
    scope — M1.1 only stores what it's given.

    * ``files_touched`` — list of repo-relative paths the specialist
      created or modified.
    * ``intent`` — the specialist's own summary of what the work does
      (for the R2 resolution skill's diff3 + manifest payload). Not the
      delegator's reason for handing the work off: that is
      ``Delegation.reason`` (v17). Before v17 the defer paths wrote the
      reason here, and the review brief read it as the task (dogfood
      run 2, 2026-11-26).
    * ``confidence`` — 0.0–1.0 self-rated confidence in the result. None
      means the specialist declined to rate.
    * ``breaking_change`` — True if the work should be reviewed extra
      carefully (API rename, schema migration, etc.). Drives the R2
      "needs-review" mediation head.
    """
    files_touched: list[str]
    intent: str
    confidence: float | None
    breaking_change: bool


class Estimate(TypedDict, total=False):
    """Caller-supplied cost estimate attached to a Delegation (M2.0).

    Both keys optional at write time; absent estimate (None) means
    "no estimate supplied". Record ONLY: nothing enforces or
    calibrates these numbers in M2.0 (calibration is M2.5), and any
    caller-supplied non-negative numbers are accepted — estimate
    gaming is noted, not solved.

    * ``tokens`` — estimated total tokens for the delegation.
    * ``seconds`` — estimated wall-clock seconds for the delegation.
    """

    tokens: int
    seconds: float


class ReviewRequest(TypedDict, total=False):
    """Review-request record attached to a Delegation (M2.1).

    Embedded on the finished delegation (the ``Manifest``/``Estimate``
    precedent), not a separate store or record type (ruling 2). All
    fields optional at write time; absent request (None) means "no
    review requested" (pre-M2.1 records, failed delegations).

    * ``reviewer_hint`` — the reviewer role the orchestrator should
      defer to (e.g. ``"reviewer"``).
    * ``diff_ref`` — ``{worktree_path, branch, pr_url}`` pointer at
      the finished work.
    * ``manifest_summary`` — pre-v17 records only: it copied
      ``manifest.intent``, which then held the delegator's reason, not a
      summary. New requests leave it out; the review brief reads the
      record's ``task`` / ``output`` / ``reason`` directly.
    * ``confidence`` — the finishing specialist's manifest
      confidence, when present.
    * ``requested_at`` — ISO timestamp of the review transition.

    Resolution is explicit (``defer(target=reviewer)`` or batched at
    wait-set settle); promotion keeps the request as history (ruling
    3). No verdict payload in M2.1 (ruling 4 — M2.2 owns it).
    """

    reviewer_hint: str
    diff_ref: dict[str, str | None]
    manifest_summary: str | None
    confidence: float | None
    requested_at: str


class ReviewBundle(TypedDict, total=False):
    """Pointer at the transition-time review artifact (Phase 1).

    The artifact itself (unified diff + file list + stats) lives at
    ``{project}/.sweave/reviews/{id}.diff`` — a file, not inline, so
    ``delegations.json`` stays small. The pointer is small and stable:

    * ``path`` — project-relative artifact path (None when the
      capture degraded without a diff file).
    * ``bytes`` — stored artifact bytes (0 when degraded).
    * ``truncated`` — True when the diff body hit the cap.
    * ``scope`` — worktree / paths / unscoped / missing:<reason>.
    """

    path: str | None
    bytes: int
    truncated: bool
    scope: str


class Verdict(TypedDict, total=False):
    """Reviewer verdict attached to a Delegation (M2.2).

    Recorded via ``POST /api/delegations/{id}/verdict`` while the
    delegation sits in ``review``; kept as history on promote
    (M2.1 ruling 3 pattern). Advisory ONLY: a verdict never changes
    status, never clears ``needs_attention``, never promotes — the
    human-promotes ruling stands, and R2 automation calls the same
    promote endpoint later. The API is the automation seam.

    * ``decision`` — ``approve`` | ``request_changes``.
    * ``comments`` — free text; required for ``request_changes``.
    * ``confidence`` — 0.0–1.0 reviewer self-rating; None declines.
    * ``reviewer`` — who judged (agent name or human handle).
    * ``decided_at`` — ISO timestamp of the verdict submit.
    * ``gotcha_hits`` — gotcha ids this verdict cites (reserved:
      empty until the gotcha system lands).
    * ``output_claims_checked`` — whether the reviewer pulled the
      full turn output before judging (reserved: False until gated
      transcript reads land).
    * ``fix_assignee`` — assignee override for the fix round (None
      = the original agent; a human may substitute at verdict time
      or at the fix-round endpoint).
    """

    decision: str
    comments: str
    confidence: float | None
    reviewer: str
    decided_at: str
    gotcha_hits: list[str]
    output_claims_checked: bool
    fix_assignee: str | None


#: Mint-time sentinel for :attr:`Delegation.build_stamp`: it is the
#: field's DEFAULT (the caller supplied nothing = a fresh mint, so
#: ``__post_init__`` stamps it). ``None`` is a REAL value on the field —
#: "no stamp: this record was written before v19" — and must survive a
#: load untouched, so the default cannot be None (a load would be
#: indistinguishable from a mint and every old record would be
#: re-stamped on boot). The sentinel never survives ``__post_init__``
#: and is therefore never serialized.
_BUILD_STAMP_MINT = object()


@dataclass
class Delegation:
    """One unit of work delegated to a specialist agent.

    ``schema_version`` is written on every record. The :meth:`from_dict`
    loader migrates older records forward (v1 → v2) so a project on disk
    after the M1.1 upgrade reads cleanly with the new fields present.
    """

    schema_version: int = SCHEMA_VERSION
    delegation_id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    task_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    agent: str = ""
    model: str = ""
    # v18: the selected variant, its own field (never a ``+`` in model).
    variant: str | None = None
    # v19: which Sweave build minted this record — ``{backend, commit,
    # dirty}`` from :func:`sweave.version.process_build_stamp` at mint time.
    # The default is the module-private mint sentinel (absent = mint ->
    # stamped once in ``__post_init__``); an explicit dict is kept
    # verbatim and an explicit ``None`` (a pre-v19 record) is never
    # re-stamped — the stamp names the build that PRODUCED the run.
    build_stamp: dict[str, Any] | None = _BUILD_STAMP_MINT  # type: ignore[assignment]
    task: str = ""
    status: str = "queued"
    created_at: datetime = field(default_factory=_now)
    updated_at: datetime = field(default_factory=_now)
    started_at: datetime | None = None
    completed_at: datetime | None = None
    parent_session_id: str | None = None
    project_name: str | None = None
    output: str = ""
    error: str | None = None
    # v2 fields (M1.1). All optional at write time; filled as the
    # delegation progresses (worktree created → worktree_path; PR opened
    # → pr_url; specialist reports → manifest).
    worktree_path: str | None = None
    branch: str | None = None
    pr_url: str | None = None
    parent_task_id: str | None = None  # deferral chain; None = orchestrator-initiated
    manifest: Manifest | None = None
    # v3 fields (M1.6). All default to sensible values; v2 records
    # load with depth=0 / chain_root_id=None / coordination_tokens=0.
    depth: int = 0  # 0 = orchestrator; +1 per defer
    chain_root_id: str | None = None  # the root of the deferral chain
    coordination_tokens: int = 0  # tiktoken estimate of coordination traffic
    # M1.7 step 2: chat-turn kind. "task" is the implementation
    # delegation (M1.1-M1.6); "chat" is an orchestrator conversation
    # turn. Additive; from_dict falls back to "task" when the field
    # is absent (pre-M1.7 v3 records).
    kind: str = "task"  # "task" | "chat" | "handoff"
    # M1.9 step 3: ask_human escalation lane. True iff an
    # ``ask_human`` call is currently pending for this delegation.
    # The Children tab surfaces needs-attention delegations in the
    # top lane with an inline answer button. The EscalationStore is
    # the source of truth for the question / options / answer; this
    # flag is the cheap read-side indicator the renderer branches on.
    needs_attention: bool = False
    # M1.13 cleanup (ruling 2026-09-11): archive sub-state. ARCHIVE,
    # never delete — records referencing dead projects / deleted
    # sessions (or cascaded on project/session delete) keep their
    # full status + stats; ``archived`` just hides them from the
    # default Children listing while the aggregate surface keeps
    # counting them. ``archived_at`` is the archive timestamp.
    archived: bool = False
    archived_at: datetime | None = None
    # M2.0: caller-supplied estimate. Nullable, no behavior change:
    # task delegations may carry {tokens, seconds} from submit; chat
    # turns never do (non-goal). The estimate-vs-actual projection
    # (detail view) joins this against trace `tokens_used` events +
    # created->completed wall time.
    estimate: Estimate | None = None
    # M2.1: wait-set flag. True = this child joins the synthesis
    # join set (ChatLoop + parent gate wait on it); False (default)
    # = fire-and-forget into the Children lane. Task delegations
    # only (chat turns never carry one — the M2.0 chat-estimate
    # non-goal, same boundary).
    blocking: bool = False
    # M2.1: embedded review-request, attached when the delegation
    # lands in ``review``. None = no review requested (pre-M2.1
    # records, failed delegations). Kept as history on promote.
    review_request: ReviewRequest | None = None
    # M2.1-follow-up: engine session that ran this delegation (the
    # opencode ``ses_*`` id resolved in ``run()``). Display +
    # forensics without trace-digging; None for pre-change records
    # and paths that never reached a session (e.g. legacy runs).
    engine_session_id: str | None = None
    # Review deepening Phase 1: pointer at the transition-time diff
    # artifact (the file lives under ``{project}/.sweave/reviews/``).
    # None = pre-change record. A degraded capture (worktree gone,
    # not a repo, no base) stores a pointer WITHOUT a file
    # (``path`` None, ``scope`` ``missing:<reason>``) so the detail
    # surface can say why instead of showing nothing.
    review_bundle: ReviewBundle | None = None
    # Per-specialist worktree policy (user ruling): who owns this
    # record's tree. True = this delegation created its tree and
    # retires it at settle; False = inherited/shared (an ``inherit``
    # child or a treeless ``none`` run) — settle must never remove a
    # tree it doesn't own. Pre-change records all owned their trees
    # by definition (every task tree was per-delegation) — default
    # True via the v10→v11 migration.
    worktree_owned: bool = True
    # M2.2: reviewer verdict. Attached while in ``review`` via the
    # verdict endpoint; None = not yet judged (pre-M2.2 records,
    # non-review statuses). Advisory only — never drives status.
    # Kept as history on promote.
    verdict: Verdict | None = None
    # M2.2 follow-up: fix-round lineage. A fix child spawned from a
    # ``request_changes`` verdict carries ``fix_of`` (the reviewed
    # delegation's id) and ``fix_round`` (1 for the first fix, +1 per
    # further round). Ordinary delegations carry None / 0. The
    # ``review_fix_max_rounds`` bound counts these — unbounded
    # review ping-pong is the failure mode.
    fix_of: str | None = None
    fix_round: int = 0
    # Session handoff v1: a ``kind="handoff"`` record hands work to
    # ``target_session_id``; ``report`` is the one structured report
    # that session sends back, ``report_seen_at`` when the source
    # session first saw it. None on every other kind / pre-v14 record.
    target_session_id: str | None = None
    report: HandoffReport | None = None
    report_seen_at: datetime | None = None
    # Session tree: when the user detached the target session. The one
    # later write a handoff link allows; HandoffService is its only writer.
    detached_at: datetime | None = None
    # Concurrent tools Step 2: when the child's result was delivered to
    # its parent IN-TURN (the joined defer path). The one writer is
    # POST /api/delegations/{id}/joined (plan F2 ruling: the record
    # field written by ONE endpoint is the answer — no harness-specific
    # skip). Consumers: ChatLoop round-0 children scan + join split
    # (a delivered child must not be re-delivered via synthesis).
    # Timestamp pattern matches the sibling stamp fields (isoformat in
    # both directions).
    joined_in_turn_at: datetime | None = None
    # v17 (review packet, 2026-11-29). ``base_commit``: HEAD of the tree
    # the delegation works in (its worktree, else the project dir), taken
    # once when the work starts; the review bundle diffs against it, so
    # committed work is reviewed too. One writer:
    # ``JobRunner._record_base_commit``. ``reason``: why the delegator
    # handed the work off (the defer ``reason``), written at submit. It
    # used to ride in ``manifest.intent``; the manifest is the
    # specialist's self-report.
    base_commit: str | None = None
    reason: str | None = None
    # Review choice (v20, 2026-11-30 ruling): the orchestrator's
    # submit-time decision on the AUTOMATIC reviewer for this task.
    # None = not stated (reviewed exactly as before the option
    # existed); True = explicit ask (reviewer starts as today);
    # False = the automatic reviewer is SUPPRESSED — the record still
    # lands in ``review`` with review_request + bundle and the human
    # still promotes; only the backstop's auto-start is skipped
    # (ChatLoop._backstop_review_target, the one spawn site). One
    # writer: the v2 submit path (TaskSubmitV2 -> JobRunner.submit).
    # ``review_choice_reason`` carries the why whenever the choice is
    # explicit (required when False, <= 2000 chars at both entry
    # points); None when the choice is absent. Absent and None are the
    # same state here — no sentinel (the v19 build-stamp trap does not
    # apply: nothing needs to distinguish a load from a mint).
    review_choice: bool | None = None
    review_choice_reason: str | None = None

    def __post_init__(self) -> None:
        # One spelling on the record: a legacy ``model+variant`` handed
        # in is split here, so no writer can persist a ``+``.
        if self.model and "+" in self.model:
            from sweave.models_ref import parse_model_string, qualified

            ref = parse_model_string(self.model)
            self.model = qualified(ref)
            if ref and ref.get("variant") and not self.variant:
                self.variant = ref["variant"]
        # v19: the build stamp. The ONE writer point — every mint path
        # constructs :class:`Delegation` directly (delegation_manager,
        # chat loop x2, handoff, job runner), so a mint arrives with the
        # sentinel and is stamped here with the PROCESS stamp (read once
        # at server start: the build that produced the run is the code
        # the process loaded, not what the checkout holds by the time
        # the record is written). Loaded records arrive with an explicit
        # value: a dict kept verbatim, or ``None`` for a pre-v19 record
        # — never re-stamped on load.
        if self.build_stamp is _BUILD_STAMP_MINT:
            from sweave.version import process_build_stamp

            self.build_stamp = process_build_stamp()

    def model_ref(self) -> ModelRef | None:
        """This delegation's model as a ModelRef (variant folded in)."""
        from sweave.models_ref import parse_model_string

        ref = parse_model_string(self.model)
        if ref is not None and self.variant:
            ref["variant"] = self.variant
        return ref

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k in (
            "created_at", "updated_at", "started_at", "completed_at", "archived_at",
            "report_seen_at", "detached_at", "joined_in_turn_at",
        ):
            if d[k] is not None:
                d[k] = stamp(d[k])
        d["report"] = self.report.to_dict() if self.report is not None else None
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Delegation:
        d = dict(data)
        # v1 -> v2 -> v3 -> v4 migration chain. v1 (M1.prep) is
        # missing every v2 field; v2 (M1.1) is missing every v3
        # field; v3 (M1.6) is missing the v4 ``kind`` field. The
        # trace log + status fields are enough to reconstruct what
        # happened; the missing worktree/branch/PR are only meaningful
        # for "review" or later delegations, and any such v1 record is
        # by definition not in that state.
        schema_version = int(d.get("schema_version") or SCHEMA_VERSION_PREP)
        if schema_version < SCHEMA_VERSION_V2:
            d = _migrate_v1_to_v2(d)
        if schema_version < SCHEMA_VERSION_V3:
            d = _migrate_v2_to_v3(d)
        if schema_version < SCHEMA_VERSION_V4:
            d = _migrate_v3_to_v4(d)
        if schema_version < SCHEMA_VERSION_V5:
            d = _migrate_v4_to_v5(d)
        if schema_version < SCHEMA_VERSION_V6:
            d = _migrate_v5_to_v6(d)
        if schema_version < SCHEMA_VERSION_V7:
            d = _migrate_v6_to_v7(d)
        if schema_version < SCHEMA_VERSION_V8:
            d = _migrate_v7_to_v8(d)
        if schema_version < SCHEMA_VERSION_V9:
            d = _migrate_v8_to_v9(d)
        if schema_version < SCHEMA_VERSION_V10:
            d = _migrate_v9_to_v10(d)
        if schema_version < SCHEMA_VERSION_V11:
            d = _migrate_v10_to_v11(d)
        if schema_version < SCHEMA_VERSION_V12:
            d = _migrate_v11_to_v12(d)
        if schema_version < SCHEMA_VERSION_V13:
            d = _migrate_v12_to_v13(d)
        if schema_version < SCHEMA_VERSION_V14:
            d = _migrate_v13_to_v14(d)
        if schema_version < SCHEMA_VERSION_V15:
            d = _migrate_v14_to_v15(d)
        if schema_version < SCHEMA_VERSION_V16:
            d = _migrate_v15_to_v16(d)
        if schema_version < SCHEMA_VERSION_V17:
            d = _migrate_v16_to_v17(d)
        if schema_version < SCHEMA_VERSION_V18:
            d = _migrate_v17_to_v18(d)
        if schema_version < SCHEMA_VERSION_V19:
            d = _migrate_v18_to_v19(d)
        if schema_version < SCHEMA_VERSION_V20:
            d = _migrate_v19_to_v20(d)
        # Always normalise to the current version on the record. The
        # migration step brings the field set up; this stamps the
        # version so the in-memory object matches what a fresh record
        # looks like. (Roundtripping a v1 record should produce the
        # current SCHEMA_VERSION.)
        d["schema_version"] = SCHEMA_VERSION
        # Datetime parsing
        for k in (
            "created_at", "updated_at", "started_at", "completed_at", "archived_at",
            "report_seen_at", "detached_at", "joined_in_turn_at",
        ):
            v = d.get(k)
            if isinstance(v, str):
                d[k] = parse_stamp(v)
        if isinstance(d.get("report"), dict):
            d["report"] = HandoffReport.from_dict(d["report"])
        # Drop unknown fields silently so a future version with extra
        # fields doesn't poison current code.
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in d.items() if k in known})


def _migrate_v17_to_v18(d: dict[str, Any]) -> dict[str, Any]:
    """v18: split a legacy ``model+variant`` into ``model`` + ``variant``."""
    from sweave.models_ref import parse_model_string, qualified

    model = d.get("model") or ""
    ref = parse_model_string(model) if "+" in model else None
    if ref is not None:
        d["model"] = qualified(ref)
        d.setdefault("variant", ref.get("variant"))
    d.setdefault("variant", None)
    return d


def _migrate_v18_to_v19(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v18 record forward to the v19 field set (build stamp).

    v18 records predate the stamp: no ``build_stamp`` field. It stays
    ``None`` — the record was produced by a build that did not stamp,
    and a fresh mint-time stamp would FORGE the answer to "which Sweave
    build produced this run". (``from_dict`` passes the explicit value
    to the constructor, so ``__post_init__`` never re-stamps a load.)
    """
    d.setdefault("build_stamp", None)
    return d


def _migrate_v19_to_v20(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v19 record forward to the v20 field set (review choice).

    v19 records predate the defer ``review`` choice: neither field
    exists. Both default to None = not stated — the reviewer decision
    is made from coverage exactly as before the option shipped.
    Absent and None are the same state here (nothing distinguishes a
    load from a mint, so no build-stamp-style sentinel applies).
    """
    d.setdefault("review_choice", None)
    d.setdefault("review_choice_reason", None)
    return d


def _migrate_v1_to_v2(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v1 record forward to the v2 field set.

    All v2-only fields default to ``None``; the v1 record didn't carry
    them, so we don't fabricate. ``parent_task_id`` was not in v1, but
    M1.1's deferral chain is a *new* mechanism — old orchestrator-
    initiated delegations (the only kind v1 ever produced) are by
    definition ``parent_task_id=None``.
    """
    d.setdefault("worktree_path", None)
    d.setdefault("branch", None)
    d.setdefault("pr_url", None)
    d.setdefault("parent_task_id", None)
    d.setdefault("manifest", None)
    return d


def _migrate_v2_to_v3(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v2 record forward to the v3 field set.

    v2 records predate the deferral chain's structural enforcement
    (M1.6): they have no depth / chain_root_id / coordination_tokens.
    v2 records are by definition *not* part of a deferral chain
    (parent_task_id was unused before the MCP defer tool existed), so
    we set depth=0 (the orchestrator's own delegation) and no chain
    link. coordination_tokens=0 because v2 records never accumulated
    anything (the chain budget is new in v3).
    """
    d.setdefault("depth", 0)
    d.setdefault("chain_root_id", None)
    d.setdefault("coordination_tokens", 0)
    return d


def _migrate_v3_to_v4(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v3 record forward to the v4 field set (M1.7 step 2).

    v3 records predate the chat vs task distinction (M1.7 step 2):
    they have no ``kind`` field. Every pre-M1.7 delegation was by
    definition a task delegation -- chat delegations only exist from
    the chat loop (kind="chat"). So we default to "task".
    """
    d.setdefault("kind", "task")
    return d


def _migrate_v4_to_v5(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v4 record forward to the v5 field set (M1.9 step 3).

    v4 records predate ``ask_human``: they have no
    ``needs_attention`` flag. Pre-M1.9 delegations were by definition
    never escalated -- the field defaults to False.
    """
    d.setdefault("needs_attention", False)
    return d


def _migrate_v5_to_v6(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v5 record forward to the v6 field set (M1.13 cleanup).

    v5 records predate the archive sub-state: they have no
    ``archived`` / ``archived_at`` fields. Every v5 record is by
    definition live (archiving did not exist yet) -- defaults are
    False / None.
    """
    d.setdefault("archived", False)
    d.setdefault("archived_at", None)
    return d


def _migrate_v6_to_v7(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v6 record forward to the v7 field set (M2.0).

    v6 records predate caller-supplied estimates: they have no
    ``estimate`` field. Every pre-M2.0 delegation was by definition
    submitted without one — the field defaults to None.
    """
    d.setdefault("estimate", None)
    return d


def _migrate_v7_to_v8(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v7 record forward to the v8 field set (M2.1).

    v7 records predate the wait-set flag + review-request: they have
    no ``blocking`` / ``review_request`` fields. Every pre-M2.1
    delegation was by definition submitted without opting into the
    join set, and finished without a request record — defaults are
    False / None.
    """
    d.setdefault("blocking", False)
    d.setdefault("review_request", None)
    return d


def _migrate_v8_to_v9(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v8 record forward to the v9 field set (M2.1-follow-up).

    v8 records predate per-delegation engine-session tracking: no
    ``engine_session_id`` field. Every pre-change delegation ran
    without recording which engine session ran it — default None
    (the roster-level ``Specialist.session_id`` is unaffected).
    """
    d.setdefault("engine_session_id", None)
    return d


def _migrate_v9_to_v10(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v9 record forward to the v10 field set (review
    deepening Phase 1).

    v9 records predate transition-time review artifacts: no
    ``review_bundle`` pointer. Every pre-change delegation finished
    without capturing a diff — default None (a degraded pointer is
    only written by the live transition, never fabricated here).
    """
    d.setdefault("review_bundle", None)
    return d


def _migrate_v10_to_v11(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v10 record forward to the v11 field set (per-specialist
    worktree policy).

    v10 records predate tree ownership: no ``worktree_owned`` field.
    Every pre-change task tree was per-delegation (created and retired
    by its own record) — default True. Shared/inherited trees only
    exist from v11 on.
    """
    d.setdefault("worktree_owned", True)
    return d


def _migrate_v11_to_v12(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v11 record forward to the v12 field set (M2.2 verdict).

    v11 records predate reviewer verdicts: no ``verdict`` field.
    Every pre-change review was by definition unjudged (verdicts did
    not exist) — default None. Promote keeps verdicts as history,
    so no settled record ever needs one backfilled.
    """
    d.setdefault("verdict", None)
    return d


def _migrate_v12_to_v13(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v12 record forward to the v13 field set (M2.2
    follow-up fix-round lineage).

    v12 records predate fix rounds: no ``fix_of`` / ``fix_round``.
    Every pre-change delegation was by definition original work
    (fix children did not exist) — defaults None / 0.
    """
    d.setdefault("fix_of", None)
    d.setdefault("fix_round", 0)
    return d


def _migrate_v13_to_v14(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v13 record forward to the v14 field set (session handoff).

    v13 records predate handoffs: no ``target_session_id`` / ``report``
    / ``report_seen_at``. Nothing pre-change was a handoff — all None.
    """
    d.setdefault("target_session_id", None)
    d.setdefault("report", None)
    d.setdefault("report_seen_at", None)
    return d


def _migrate_v14_to_v15(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v14 record forward (session tree): nothing was detached."""
    d.setdefault("detached_at", None)
    return d


def _migrate_v15_to_v16(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v15 record forward to the v16 field set (concurrent
    tools Step 2).

    v15 records predate the delivered-in-turn receipt: no
    ``joined_in_turn_at``. Nothing was ever delivered in-turn before
    the ``joined`` endpoint existed — default None.
    """
    d.setdefault("joined_in_turn_at", None)
    return d


#: ``manifest.source`` values only the delegating side ever wrote (the
#: defer paths and the review backstop). A manifest carrying one is a
#: delegator's reason, not a specialist's report.
DELEGATOR_MANIFEST_SOURCES = frozenset({"orchestrator_defer", "review_backstop"})


def _migrate_v16_to_v17(d: dict[str, Any]) -> dict[str, Any]:
    """Bring a v16 record forward to the v17 field set (review packet).

    ``base_commit`` was never captured: None (the bundle keeps its
    pre-v17 scopes). A manifest the delegating side wrote
    (``{intent, source}`` with a delegator source) moves to ``reason``
    and the manifest is cleared, so ``manifest`` means the specialist's
    self-report on every record.
    """
    d.setdefault("base_commit", None)
    d.setdefault("reason", None)
    manifest = d.get("manifest")
    if isinstance(manifest, dict) and manifest.get("source") in DELEGATOR_MANIFEST_SOURCES:
        if d.get("reason") is None and manifest.get("intent"):
            d["reason"] = str(manifest["intent"])
        rest = {
            k: v for k, v in manifest.items() if k not in {"intent", "source"}
        }
        d["manifest"] = rest or None
    return d


class DelegationStore:
    """In-memory + on-disk store of :class:`Delegation` records for one project.

    M1.1 step 2 adds per-project disk persistence. The store loads from
    ``{project_dir}/.sweave/delegations.json`` on first access; every
    ``add``/``update`` writes the whole file through atomically. Records
    are kept in memory after the initial load (the working set per
    project is small; write-through is the simplest correct contract).

    Locking: callers wrap writes with :class:`ProjectLockRegistry`'s
    per-project lock (already on :class:`AppState`); this class keeps a
    *separate* in-process asyncio lock for status-transition atomicity.
    Two locks is fine: the registry lock serialises *disk writes* (so
    we don't fsync-stomp), the store lock serialises *in-memory state*
    (so :meth:`update` applies fields atomically, and :meth:`update_if`
    is a true compare-and-set: its precondition is checked under the
    same lock that applies the change).

    Crash recovery: a partial/truncated JSON file is loaded as
    ``{"delegations": []}`` with a warning logged; the API never 500s
    on a bad file. The atomic write makes this rare (a crash mid-write
    leaves the old file intact because we write to ``.tmp`` then
    ``os.replace``).
    """

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = Path(project_dir)
        self.file_path = self.project_dir / ".sweave" / "delegations.json"
        self._records: dict[str, Delegation] = {}
        self._lock = asyncio.Lock()
        # Eagerly load on construction; cheap for small record sets.
        # Failures are logged + the store starts empty rather than
        # raising — see _load for the recovery contract.
        self._load()

    # ---- persistence ----------------------------------------------------

    def _load(self) -> None:
        """Load records from disk. Bad file -> empty store + warning."""
        if not self.file_path.exists():
            return
        try:
            text = self.file_path.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning(
                "DelegationStore: cannot read %s: %s -- starting empty",
                self.file_path, e,
            )
            return
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            logger.warning(
                "DelegationStore: %s is corrupt (%s) -- starting empty",
                self.file_path, e,
            )
            return
        if not isinstance(data, dict) or "delegations" not in data:
            logger.warning(
                "DelegationStore: %s has unexpected shape -- starting empty",
                self.file_path,
            )
            return
        for entry in data["delegations"]:
            if not isinstance(entry, dict):
                continue
            try:
                d = Delegation.from_dict(entry)
            except (TypeError, ValueError) as e:
                logger.warning(
                    "DelegationStore: skipping bad entry in %s: %s",
                    self.file_path, e,
                )
                continue
            self._records[d.delegation_id] = d

    async def _persist(self) -> None:
        """Write the current in-memory state to disk atomically."""
        payload = {"delegations": [d.to_dict() for d in self._records.values()]}
        await atomic_write_json(self.file_path, payload)

    # ---- in-memory API --------------------------------------------------

    async def add(self, delegation: Delegation) -> None:
        async with self._lock:
            self._records[delegation.delegation_id] = delegation
            await self._persist()

    def get(self, delegation_id: str) -> Delegation | None:
        return self._records.get(delegation_id)

    def list(self) -> list[Delegation]:
        return list(self._records.values())

    async def update(self, delegation_id: str, **fields: Any) -> Delegation | None:
        """Apply *fields* to the matching record. ``updated_at`` is set automatically.

        Returns the updated record, or None if no such id. Raises ``ValueError``
        on an unknown status transition (the JobRunner enforces the closed set).
        """
        async with self._lock:
            rec = self._records.get(delegation_id)
            if rec is None:
                return None
            if "status" in fields and fields["status"] not in VALID_STATUSES:
                raise ValueError(f"invalid status: {fields['status']!r}")
            for k, v in fields.items():
                if hasattr(rec, k):
                    setattr(rec, k, v)
            rec.updated_at = _now()
            await self._persist()
            return rec

    async def update_if(
        self,
        delegation_id: str,
        expect: Callable[[Delegation], bool],
        **fields: Any,
    ) -> Delegation | None:
        """Compare-and-set: apply *fields* only if ``expect(record)`` holds.

        ``expect`` runs under the store lock, so two racing callers cannot
        both see the old state. Returns the updated record, or None when
        the id is unknown or the precondition failed (nothing written).
        """
        async with self._lock:
            rec = self._records.get(delegation_id)
            if rec is None or not expect(rec):
                return None
            if "status" in fields and fields["status"] not in VALID_STATUSES:
                raise ValueError(f"invalid status: {fields['status']!r}")
            for k, v in fields.items():
                if hasattr(rec, k):
                    setattr(rec, k, v)
            rec.updated_at = _now()
            await self._persist()
            return rec

    async def archive_many(self, delegation_ids: list[str]) -> int:
        """M1.13 cleanup (ruling 2026-09-11): bulk-archive records.

        ARCHIVE, not delete: sets ``archived=True`` + ``archived_at``
        on each matching record and persists once. Status, output and
        every stat field are preserved (the aggregate surface keeps
        counting archived records). Idempotent: already-archived
        records are skipped and don't count. Returns the number of
        records newly archived.
        """
        async with self._lock:
            n = 0
            for did in delegation_ids:
                rec = self._records.get(did)
                if rec is None or rec.archived:
                    continue
                rec.archived = True
                if rec.archived_at is None:
                    rec.archived_at = _now()
                rec.updated_at = _now()
                n += 1
            if n:
                await self._persist()
            return n

    async def recover_interrupted(self, reason: str = "server restart") -> int:
        """Boot recovery: mark stale non-terminal records failed.

        A server crash/restart orphans every record still in a
        non-terminal status (``running``/``queued``): the coroutine
        driving it died with the process, and nothing will ever pick
        it up again (the JobRunner queue is in-memory). Called from
        the FastAPI lifespan BEFORE any turn can be accepted, so any
        non-terminal record found on disk is by definition stale from
        a previous process run.

        ``running``/``queued`` -> ``failed`` with an explicit
        ``interrupted`` error; chat delegations keep whatever partial
        ``output`` the streaming coalescer had already persisted (the
        durable stream snapshot), so the already-streamed text is not
        lost. ``review``/``done``/``failed`` are untouched (``review``
        is a real user-facing state, not in-flight work).

        Returns the number of records recovered.
        """
        async with self._lock:
            n = 0
            for rec in list(self._records.values()):
                if rec.status not in ("running", "queued"):
                    continue
                # Handoff records are owned by HandoffService, which
                # reconciles them against the target session itself.
                if rec.kind == HANDOFF_KIND:
                    continue
                rec.status = "failed"
                if not rec.error:
                    rec.error = f"[chat error: interrupted by {reason}]"
                if rec.completed_at is None:
                    rec.completed_at = _now()
                rec.updated_at = _now()
                n += 1
            if n:
                await self._persist()
            return n


class PerProjectDelegationStores:
    """Lazy map of project_name -> :class:`DelegationStore`.

    Holds the per-project in-process state. The :class:`JobRunner` looks
    stores up by ``project_name``; missing projects get a fresh store
    on first delegation. The map is never eagerly populated at startup
    (per the M1.1 plan: a server with N projects doesn't touch N files
    on boot).

    Project deletion hooks: see :meth:`drop`. The lifecycle owner
    (``ProjectManager``) calls this when a project is removed so we
    don't leak in-memory state.

    Trace logs are intentionally NOT moved per-project here — they
    live at ``~/.sweave/traces/{delegation_id}.jsonl`` (keyed by
    delegation_id, not project) and are written by :class:`JobRunner`
    directly via :class:`TraceLog`.
    """

    def __init__(self) -> None:
        self._stores: dict[str, DelegationStore] = {}
        self._meta_lock = asyncio.Lock()

    async def for_project(self, project_dir: Path) -> DelegationStore:
        """Return the store for *project_dir*, creating it on first access."""
        # We key on the resolved path string so the same project always
        # maps to the same store regardless of how the path is spelled.
        key = str(Path(project_dir).resolve())
        existing = self._stores.get(key)
        if existing is not None:
            return existing
        async with self._meta_lock:
            existing = self._stores.get(key)
            if existing is None:
                existing = DelegationStore(project_dir)
                self._stores[key] = existing
            return existing

    def for_project_now(self, project_dir: Path) -> DelegationStore:
        """Synchronous :meth:`for_project` (no await points, so no race)."""
        key = str(Path(project_dir).resolve())
        store = self._stores.get(key)
        if store is None:
            store = DelegationStore(project_dir)
            self._stores[key] = store
        return store

    def known_projects(self) -> list[str]:
        return list(self._stores.keys())

    def known_projects_stores(self) -> list[DelegationStore]:
        """Return the live store objects (for cross-store lookups)."""
        return list(self._stores.values())

    async def drop(self, project_dir: Path) -> bool:
        """Forget the in-memory store for *project_dir*. Returns True if one was dropped."""
        key = str(Path(project_dir).resolve())
        async with self._meta_lock:
            return self._stores.pop(key, None) is not None
