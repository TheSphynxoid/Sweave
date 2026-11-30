"""Versioned engine<->orchestrator protocol (Step 0 freeze).

No implementation here: pure constants + validation helpers with zero
I/O (no home touches, no sockets), so contract tests run hermetic.

Transport: HTTP on localhost. ``POST /run`` streams Server-Sent Events;
``GET /health`` is the version handshake; ``POST /abort`` and
``POST /revert`` are the control verbs. The Python side (a future
``Harness`` adapter) refuses loudly on version mismatch at connect —
never fails turns cryptically (wire-drift ruling 2026-09-11).
"""

from __future__ import annotations

from typing import Any

#: Protocol version. Bumped only with a user-locked ruling; mismatches
#: refuse loudly at connect (``ProtocolMismatch``), never fail turns
#: cryptically. Carried as ``GET /health`` ``protocol_version`` AND the
#: ``X-Sweave-Engine-Protocol`` header on every request/response.
#: v2 (2026-09-14, thinking-inclusion ruling): adds the ``reasoning``
#: SSE event (engine thinking text, vercel/ai-pattern baseline).
#: v4 (2026-09-25, per-message execution envelope): ``turn_id`` and
#: ``mode`` identify the submitted turn; ``project_dir`` and
#: ``write_scope`` scope the execution location. The engine still resumes
#: the same durable session; these fields never rotate it.
#: v5 (2026-11-29, spend limits, user ruling): the engine asks
#: ``POST /api/engine/spend-gate`` before every provider call when the
#: run body says ``spend_gate: true`` (go / wait / halt, fail closed),
#: emits ``spend.waiting`` / ``spend.resumed``, and fails a turn with the
#: :data:`SPEND_ERRORS` codes. A v4 engine would skip the gate silently,
#: so the version refuses instead.
#: v6 (2026-11-30, model variants, user ruling): ``model.variant`` is a
#: NAME the engine's resolver expands (never a ``+`` suffix, never passed
#: through), ``model.reasoning_options`` carries the registry's facts,
#: and ``POST /variants`` answers which names each model offers. A v5
#: engine would send an unknown name verbatim, so the version refuses.
PROTOCOL_VERSION = "6"

#: Header carrying :data:`PROTOCOL_VERSION` on every protocol message.
PROTOCOL_VERSION_HEADER = "X-Sweave-Engine-Protocol"

#: Harness registry name for the native engine. ``Specialist.harness``
#: already carries this field (default ``"opencode"``); step 4 flips
#: selection + fallback, never the schema.
ENGINE_HARNESS_NAME = "sweave-engine"
OPENCODE_HARNESS_NAME = "opencode"

#: v1 tool baseline — the parity bar. Names mirror opencode's built-ins
#: verbatim (opencode tools docs, 2026-09): ``read`` reads files/dirs;
#: ``edit`` does exact-string replacement; ``write`` creates/overwrites
#: (both gated by the single ``edit`` permission key); ``bash`` runs
#: shell commands; ``glob``/``grep`` search; ``todo`` is the task list
#: (opencode ``todowrite``); ``git`` is the engine-native read-only
#: inspection tool (verb allowlist: log/show/status/diff/branch/
#: ls-files/rev-parse — added 2026-09-15 under the GIT_READ_TOOL plan
#: ruling with the commit-archaeology trace-use audit). Everything
#: else (``lsp``, ``skill`` tool-execution, ``plan``, ``webfetch``,
#: ``websearch``, ``patch``) stays opencode-only until demand proves
#: otherwise — each addition needs a user ruling with a trace-use
#: audit first.
TOOL_BASELINE: tuple[str, ...] = (
    "read",
    "edit",
    "write",
    "bash",
    "glob",
    "grep",
    "todo",
    "git",
)

#: Sweave tools, native calls on this harness (same args + same
#: contract strings as the MCP surface — no ``sweave_`` prefix
#: mangling, no MCP hop). The MCP server stays solely as the opencode
#: adapter.
SWEAVE_NATIVE_TOOLS: tuple[str, ...] = (
    "defer",
    "list_specialists",
    "ask_human",
    "escalate",
    "hand_off",
)

#: Exact SSE event vocabulary. ``token`` is the only engine-native
#: addition (true token streaming — the liveness the opencode wire
#: lacks); ``reasoning`` (v2) carries engine thinking text under the
#: same contract as opencode ``reasoning`` parts; every other name is
#: adopted verbatim from the M1.9 harness
#: vocabulary (``sweave/harness/opencode.py``) per the
#: identical-trace-events invariant. Vocabulary owner is the
#: transparency track — new shapes are proposed there first, never
#: invented here. ``compaction`` (2026-11-23, slash-commands design,
#: additive — no version bump; an older Python side's dispatch falls
#: through unknown kinds) makes every compaction visible: phased
#: ``started`` / ``reasoning`` / ``text`` / ``done`` / ``skipped``
#: payloads, both triggers (the automatic threshold and the ``/run``
#: ``compact`` field). The token/cost record stays on the existing
#: ``step.boundary`` reason ``compaction``.
TRACE_EVENT_NAMES: tuple[str, ...] = (
    "token",
    "reasoning",
    "tool.started",
    "tool.updated",
    "tool.completed",
    "tool.failed",
    "step.boundary",
    "permission.asked",
    "done",
    "error",
    "tokens_used",
    "compaction",
    "spend.waiting",
    "spend.resumed",
)

#: ``POST /run`` required fields. ``session_id`` is the durable engine
#: session (attach/resume across engine restarts — ruling 3); the
#: orchestrator still binds it per Sweave Session/Specialist exactly
#: like the opencode ``ses_*`` binding. ``cwd`` is the delegation
#: worktree (one cwd per specialist); ``permission_map`` is the
#: orchestrator-rendered map the engine enforces blindly.
RUN_REQUEST_REQUIRED: tuple[str, ...] = (
    "session_id",
    "composed_prompt",
    "tools",
    "permission_map",
    "model",
    "turn_timeout",
    "cwd",
)

#: Step-2 optional fields (additive — absence keeps step-1 behavior).
#: ``delegation_id`` links sweave-tool calls (defer/escalate/ask) to
#: the owning delegation; ``role`` gates which sweave tools the loop
#: offers ("orchestrator" = all four, anything else = escalate only;
#: default is the least-privilege specialist set).
#: ``max_retries`` (v3, retry ruling) is the provider-call retry budget
#: for the turn — retries AFTER the first attempt (default 3 when
#: absent; the sidecar default covers turns that carry nothing).
#: ``context_limit`` / ``history_fraction`` (HARNESS_HARDENING_PLAN
#: Step R, additive, no bump): the model's context window in tokens
#: (registry ``limit.context``) and an optional override of the share of
#: it history may use; absent = the engine's fixed history constants.
#:
#: Permission scope (HARNESS_HARDENING_PLAN B2 + the user ruling
#: round 2, 2026-11-23, additive, no bump). The engine is a POLICY
#: CONSUMER: it enforces what these run fields tell it; the values
#: belong to the per-project config
#: (``PermissionsConfig``, ``sweave/config/schemas.py``) which the
#: runtime resolves per turn and sends here. Owner split (one writer
#: per knob):
#: - ``folder_scope`` (bool, default true): "always allow" on a path
#:   ask grants the containing folder everywhere (ruling 6 2026-11-23).
#:   The Python side computes it from the project overlay
#:   (``permissions.folder_scope``); ``absent = true`` = today's
#:   default. ``false`` narrows always-grants back to exact-path.
#: - ``max_subfolders`` (int >= 0, default absent = the engine's 64):
#:   the BREADTH limit — the per-project "limit at which a folder is
#:   considered significant" (round-2 ruling). A folder with more
#:   DIRECT subfolders than this stays exact-path ("has N subfolders
#:   (over the M folder-grant limit)" on the card). 0 = never
#:   folder-grant. The guard CHECK itself is an INVARIANT: always on,
#:   no on/off boolean exists over the wire (round-2 ruling: the
#:   guard_secret_stores knob shipped as a no-op and was removed
#:   before any release), and the drive-root / home-folder /
#:   protected-store rules hold regardless. A stale or hostile
#:   orchestrator can only RAISE the breadth limit (a config choice,
#:   logged nowhere secretly — it is in the run body) — never disable
#:   the guard.
#: - ``repeat_command_threshold`` (int >= 2, default absent = the
#:   engine's 5): the repeated-command detector's ask threshold
#:   (HARNESS_HARDENING_PLAN A4, the loop detector's first slice — an
#:   ASK at the step boundary, never a kill). Evidenced default (the
#:   engine's own comment carries the numbers): the Step 3 #1 trace
#:   (5f08a13b8ba0) never repeated a command byte-identically (the
#:   doom guard's job, 3, never fired there) yet ran one command core
#:   77x under cosmetic variation — tool-reported SUCCESS (each probe
#:   a ``;``-chain ending ``echo "exit=$?"``, so the chain exited 0
#:   while the wrapped test was the thing timing out), which is why
#:   the detector's key is outcome-inclusive (user ruling B): "ok" is
#:   a bucket like any other. 5 sits above the doom guard and matched
#:   that stretch while healthy stretches ran distinct probes.
#:   A POLICY knob (defaults, not constraints): a project tunes when
#:   the nudge fires, never WHETHER the detector can ask — no on/off
#:   boolean exists over the wire.
#: - ``max_steps`` (int >= 1, default absent = NO ceiling): the run's
#:   total step ceiling (HARNESS_HARDENING_PLAN A3b, ruling 4,
#:   2026-11-23). A POLICY knob (per project, ``limits.max_steps``):
#:   a trip still reports code ``max_steps`` with a handoff record and
#:   the runtime asks keep/stop — a ceiling never kills. Evidence for
#:   the default (none): the removed 150/300 values stopped healthy
#:   turns in the Step 3, B2 and A4 dogfood runs; health is the
#:   guards' job, not a total's.
#: The longest ``compact.focus`` a run accepts. One owner: the run
#: validator below and the messages route (which answers 400 before
#: any run starts) both read it.
COMPACT_FOCUS_MAX = 2000

RUN_REQUEST_OPTIONAL: tuple[str, ...] = (
    "delegation_id",
    "role",
    "max_retries",
    "project_dir",
    "write_scope",
    "turn_id",
    "mode",
    "handoff_id",
    "review_target",
    "context_limit",
    "history_fraction",
    "folder_scope",
    "max_subfolders",
    "repeat_command_threshold",
    "max_steps",
    "compact",
    "spend_gate",
)
ROLE_ORCHESTRATOR = "orchestrator"
ROLE_SPECIALIST = "specialist"

#: Named turn-start failures. ``auth_missing``: a catalog provider with
#: no usable credential fails loudly here (step-1 constraint — config
#: keys -> env -> opencode auth-store bootstrap -> engine OAuth),
#: never as a mid-turn cryptic error.
TURN_START_ERRORS: tuple[str, ...] = ("auth_missing", "protocol_mismatch", "bad_request")

#: Spend-gate turn failures (v5): ``spend_halted`` the global limit was
#: reached; ``spend_stopped`` the human stopped the run at its per-run
#: limit; ``spend_unpriced`` a limit is armed but the model's spend
#: cannot be counted (refused at run start); ``spend_gate_unreachable``
#: the engine could not get a verdict (fail closed, no call was made).
SPEND_ERRORS: tuple[str, ...] = (
    "spend_halted", "spend_stopped", "spend_unpriced", "spend_gate_unreachable",
)


class ProtocolMismatch(Exception):
    """Raised when the engine's protocol version != ours at connect."""


def check_protocol_version(remote_version: str | None) -> str:
    """Accept the handshake version or refuse loudly.

    Returns :data:`PROTOCOL_VERSION` on match; raises
    :class:`ProtocolMismatch` otherwise (including ``None`` — a
    versionless peer is a mismatch, not a default).
    """
    if remote_version != PROTOCOL_VERSION:
        raise ProtocolMismatch(
            f"engine protocol mismatch: local={PROTOCOL_VERSION!r} "
            f"remote={remote_version!r} (refusing; bump together by ruling)"
        )
    return PROTOCOL_VERSION


def validate_run_request(body: dict[str, Any]) -> dict[str, Any]:
    """Validate a ``POST /run`` body; return it unchanged when valid.

    Raises ``ValueError`` with a named reason (``missing:<field>``,
    ``bad:<field>``) so callers surface ``error: bad_request`` without
    spending a model token. Unknown keys are ignored (forward
    compatibility — same rule as the ``defer`` estimate surface).
    """
    if not isinstance(body, dict):
        raise ValueError("bad:body (must be an object)")
    for field_name in RUN_REQUEST_REQUIRED:
        # composed_prompt is optional ONLY on a compact run (the manual
        # compaction sends no user text at all); serve.js mirrors this.
        if field_name == "composed_prompt" and "compact" in body:
            continue
        if field_name not in body or body[field_name] is None:
            raise ValueError(f"missing:{field_name}")
    tools = body["tools"]
    if not isinstance(tools, list) or not all(isinstance(t, str) for t in tools):
        raise ValueError("bad:tools (must be a list of tool names)")
    unknown_tools = [t for t in tools if t not in TOOL_BASELINE + SWEAVE_NATIVE_TOOLS]
    if unknown_tools:
        raise ValueError(f"bad:tools (unknown: {','.join(sorted(unknown_tools))})")
    permission_map = body["permission_map"]
    if not isinstance(permission_map, dict):
        raise ValueError("bad:permission_map (must be an object)")
    model = body["model"]
    if not isinstance(model, dict):
        raise ValueError("bad:model (must be a ModelRef object)")
    if "variant" in model:
        if not isinstance(model["variant"], str):
            raise ValueError("bad:model (variant must be a string when present)")
        if "+" in model["variant"]:
            raise ValueError("bad:model (variant must be a name, not a +suffix)")
    if "reasoning_options" in model and not (
        isinstance(model["reasoning_options"], list)
        and all(isinstance(o, dict) for o in model["reasoning_options"])
    ):
        raise ValueError("bad:model (reasoning_options must be a list of objects when present)")
    turn_timeout = body["turn_timeout"]
    if not isinstance(turn_timeout, int | float) or not turn_timeout > 0:
        raise ValueError("bad:turn_timeout (must be > 0 seconds)")
    if "delegation_id" in body and not isinstance(body["delegation_id"], str):
        raise ValueError("bad:delegation_id (must be a string when present)")
    if "project_dir" in body and not isinstance(body["project_dir"], str):
        raise ValueError("bad:project_dir (must be a string when present)")
    if "turn_id" in body and not isinstance(body["turn_id"], str):
        raise ValueError("bad:turn_id (must be a string when present)")
    if "mode" in body and body["mode"] not in ("orchestrate", "direct"):
        raise ValueError("bad:mode (must be orchestrate|direct when present)")
    if "write_scope" in body and not isinstance(body["write_scope"], str):
        raise ValueError("bad:write_scope (must be a string when present)")
    if "handoff_id" in body and not isinstance(body["handoff_id"], str):
        raise ValueError("bad:handoff_id (must be a string when present)")
    if "review_target" in body and not isinstance(body["review_target"], str):
        raise ValueError("bad:review_target (must be a string when present)")
    if "role" in body and body["role"] not in (ROLE_ORCHESTRATOR, ROLE_SPECIALIST):
        raise ValueError("bad:role (must be orchestrator|specialist when present)")
    if "max_retries" in body and (
        not isinstance(body["max_retries"], int | float)
        or not body["max_retries"] >= 0
    ):
        raise ValueError("bad:max_retries (must be >= 0 when present)")
    if "context_limit" in body:
        limit = body["context_limit"]
        if isinstance(limit, bool) or not isinstance(limit, int | float) or not limit > 0:
            raise ValueError("bad:context_limit (tokens, must be > 0 when present)")
    if "history_fraction" in body:
        frac = body["history_fraction"]
        if isinstance(frac, bool) or not isinstance(frac, int | float) or not 0 < frac <= 1:
            raise ValueError("bad:history_fraction (must be in (0, 1] when present)")
    if "folder_scope" in body and not isinstance(body["folder_scope"], bool):
        raise ValueError("bad:folder_scope (must be a bool when present)")
    if "spend_gate" in body and not isinstance(body["spend_gate"], bool):
        raise ValueError("bad:spend_gate (must be a bool when present)")
    if "max_subfolders" in body:
        limit = body["max_subfolders"]
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int | float)
            or not float(limit).is_integer()
            or limit < 0
        ):
            raise ValueError("bad:max_subfolders (must be an integer >= 0 when present)")
    if "repeat_command_threshold" in body:
        threshold = body["repeat_command_threshold"]
        if (
            isinstance(threshold, bool)
            or not isinstance(threshold, int | float)
            or not float(threshold).is_integer()
            or threshold < 2
        ):
            raise ValueError(
                "bad:repeat_command_threshold (must be an integer >= 2 when present)"
            )
    if "max_steps" in body:
        steps = body["max_steps"]
        if (
            isinstance(steps, bool)
            or not isinstance(steps, int | float)
            or not float(steps).is_integer()
            or steps < 1
        ):
            raise ValueError("bad:max_steps (must be an integer >= 1 when present)")
    if "compact" in body:
        # Manual compaction (slash-commands design Task 1, additive —
        # no protocol bump): ``compact: { focus?: str }``. When present
        # the run compacts and ends done without a model step, so
        # ``composed_prompt`` may be omitted/empty. focus is
        # length-capped (2000) and only ever appended to the summary
        # instruction.
        compact = body["compact"]
        if not isinstance(compact, dict):
            raise ValueError("bad:compact (must be an object when present)")
        focus = compact.get("focus")
        if focus is not None and (
            not isinstance(focus, str) or len(focus) > COMPACT_FOCUS_MAX
        ):
            raise ValueError(
                f"bad:compact (focus must be a string <= {COMPACT_FOCUS_MAX} chars when present)"
            )
    return body


def parse_event_name(raw: str) -> str:
    """Validate one SSE event name against the frozen vocabulary."""
    if raw not in TRACE_EVENT_NAMES:
        raise ValueError(f"bad:event (unknown {raw!r}; vocabulary is frozen)")
    return raw


#: ``POST /abort {session_id}`` outcomes. Consented engine-stop for the
#: view track's abort endpoint: ``acknowledged`` = the abort signal
#: was delivered to a live turn (user ruling 2026-09-17: no
#: unconfirmed state — a stop is acknowledged or the turn was never
#: live, never limbo). Delivery is the guarantee: past the signal
#: the loop cannot start new work (every gate is abort-aware; tools
#: settle explicitly; provider calls carry the signal), so the turn
#: is dead even while the stream closes; the sidecar awaits the reap
#: (10s) for hygiene and logs a wedged-I/O line instead of
#: inventing a third outcome. Readers tolerate unknown outcomes as
#: not-acknowledged (old sidecars may still emit ``UNCONFIRMED``) —
#: no version bump for this sender-side shrink. NOT gated by
#: ``KILL_ON_SILENCE`` (user-initiated kill != watchdog auto-kill).
#: 409 when no live turn (busy-guard semantics match opencode's
#: ``assertNotBusy`` + our ``TurnActiveError``).
ABORT_OUTCOMES: tuple[str, ...] = ("acknowledged",)


#: ``POST /revert {session_id, to_message}`` — engine rewind for
#: supersede-via-revert (``docs/M2_1_FOLLOWUP_PLAN.md`` section C).
#: Adopts opencode's probed pointer + shadow-git semantics verbatim:
#: revert sets a pointer (message listing still returns everything —
#: truncation is view-level); the NEXT prompt replaces the reverted
#: tail; file-state restore is engine-owned (turn-scoped journal or
#: shadow-tree, decided at the step-2 build) and git-gated (snapshots
#: enable only in git repos — Sweave projects always are, but the
#: capability probe verifies vcs before promising file-undo).
#: Whole-message granularity in v1; busy-guard 409 mid-turn.
#: v3 adds ``before_message`` (no-rotation ruling): drop the named
#: message itself too — an edit rewrites the old prompt away instead
#: of leaving it beside its replacement. Exactly one of the two is
#: required.
REVERT_REQUIRED: tuple[str, ...] = ("session_id",)


def validate_revert_request(body: dict[str, Any]) -> dict[str, Any]:
    """Validate a ``POST /revert`` body; return it unchanged when valid."""
    if not isinstance(body, dict):
        raise ValueError("bad:body (must be an object)")
    for field_name in REVERT_REQUIRED:
        if field_name not in body or body[field_name] is None:
            raise ValueError(f"missing:{field_name}")
    if not body.get("to_message") and not body.get("before_message"):
        raise ValueError("missing:to_message")
    return body
