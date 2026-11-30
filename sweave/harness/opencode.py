from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from sweave.models_ref import parse_model_string, qualified
from sweave.platform import creationflags_no_window

from .base import (
    AgentProcess,
    AgentResult,
    AgentSpec,
    Harness,
    Message,
    harness_registry,
    model_ref_to_wire,
)

logger = logging.getLogger(__name__)


# --- Data-dir isolation (2026-09-10, user-locked ruling) --------------------
#
# Sweave-managed opencode sessions must NOT populate the user's standalone
# opencode. Without an override both read the same
# ``~/.local/share/opencode/opencode.db`` (2.3 GB and growing on this
# machine), so every managed orchestrator/specialist session showed up in
# the standalone session list. Probe 2026-09-10: opencode 1.18.29 honors
# ``XDG_DATA_HOME`` on Windows — db/wal/shm + log land under
# ``<XDG_DATA_HOME>/opencode/``. Auth material lives in the same real dir
# (auth.json / account.json / mcp-auth.json) and is copied into the sweave
# dir so provider credentials keep working.

_AUTH_MATERIAL = ("auth.json", "account.json", "mcp-auth.json")


def sweave_opencode_data_home() -> Path:
    """Sweave-owned opencode data dir (override: ``SWEAVE_OPENCODE_DATA_HOME``)."""
    override = os.environ.get("SWEAVE_OPENCODE_DATA_HOME")
    if override:
        return Path(override)
    return Path.home() / ".sweave" / "opencode-data"


def isolated_opencode_env(env: dict[str, str]) -> dict[str, str]:
    """Return a copy of *env* with opencode's data dir redirected.

    Sets ``XDG_DATA_HOME`` to :func:`sweave_opencode_data_home` and copies
    auth material from the real data dir (best-effort, freshness-aware:
    a newer source overwrites a stale copy). Opt back into the old
    shared-db behaviour with ``SWEAVE_OPENCODE_SHARED_DATA=1``.

    Migration note: session ids stored before the cutover point at the old
    db, so the first managed turn after upgrade hits the SpecialistRuntime
    404-recreate path once per specialist session. That is by design.
    """
    if os.environ.get("SWEAVE_OPENCODE_SHARED_DATA") == "1":
        return env
    data_home = sweave_opencode_data_home()
    real_dir = Path.home() / ".local" / "share" / "opencode"
    target_dir = data_home / "opencode"
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        for name in _AUTH_MATERIAL:
            src = real_dir / name
            dst = target_dir / name
            if not src.is_file():
                continue
            if dst.is_file() and dst.stat().st_mtime >= src.stat().st_mtime:
                continue
            shutil.copy2(src, dst)
    except OSError as exc:  # best-effort: isolation itself must never fail a spawn
        logger.warning("opencode data isolation: auth copy skipped (%s)", exc)
    out = dict(env)
    out["XDG_DATA_HOME"] = str(data_home)
    return out


def _parse_provider_model(model: str) -> tuple[str | None, str | None]:
    """Split a ``provider/model`` string into ``(providerID, modelID)``.

    Returns ``(None, None)`` for an empty / unqualified string.
    """
    if not model or "/" not in model:
        return None, None
    provider, _, model_id = model.partition("/")
    provider = provider.strip() or None
    model_id = model_id.strip() or None
    return provider, model_id


def _parse_spec_model(model: str):
    """Parse a spec model string into a ModelRef (function-local import
    avoids the base↔spec store cycle; returns None when the string
    can't be qualified). Preserves a ``+variant`` effort suffix."""
    from sweave.models_ref import parse_model_ref

    try:
        return parse_model_ref(model)
    except Exception:
        return None


def _split_json_stream(
    chunk: str, carry: str = ""
) -> tuple[list[str], str]:
    """Split a chunk from a v2 message stream into individual JSON objects.

    The v2 endpoint emits one JSON object per write; with httpx's text
    streaming they often arrive in a single buffer. We split on the
    ``}`` boundary that closes the outermost object, which is sufficient
    for the flat part-list shape the v2 endpoint uses. A more robust
    parser (incremental JSON, e.g. ijson) can replace this when we
    encounter nested events.

    Returns ``(complete_pieces, leftover)``: an object split across
    TCP chunks leaves its partial text in ``leftover`` -- feed it back
    as ``carry`` on the next chunk. (Pre-buffering, a trailing partial
    was silently discarded, losing whatever object it belonged to.)
    """
    text = carry + chunk
    pieces: list[str] = []
    depth = 0
    start = -1
    in_string = False
    escape = False
    for i, ch in enumerate(text):
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
            continue
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            # Hygiene B7: resync on unbalanced closers. A stray `}`
            # (separator noise between objects) used to drive depth
            # negative, which silently ate the NEXT object (its `{`
            # never armed `start`). Clamp at zero instead.
            if depth <= 0:
                depth = 0
                start = -1
                continue
            depth -= 1
            if depth == 0 and start >= 0:
                pieces.append(text[start : i + 1])
                start = -1
    leftover = text[start:] if (start >= 0 and depth > 0) else ""
    return pieces, leftover


def _format_info_error(err_obj: Any) -> str:
    """Render an ``info.error`` payload as a one-line trace string.

    The v2 wire shape is ``{"name": "ProviderAuthError", "data": {...}}``
    (see opencode.sdk types.gen.ts). We render ``"<name>: <message>"``
    when ``data.message`` is present; otherwise the raw repr.
    """
    try:
        name = err_obj.get("name", "Error")
        data = err_obj.get("data") or {}
        msg = data.get("message")
        if msg:
            return f"{name}: {msg}"
        return f"{name}: {err_obj}"
    except Exception:
        return str(err_obj)


class _NullTrace:
    """Trace sink that drops every event (lets ``_emit_tool_trace``
    derive transitions for ``on_tool`` when no real trace was passed)."""

    def append(self, event: str, payload: Any = None) -> None:
        return None


def _emit_tool_trace(
    trace: Any,
    snapshots: dict[str, dict[str, Any]],
    first_state: dict[str, str],
    part: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    """Emit one trace event for a tool part, keyed by callID.

    Lifecycle mapping:
    * ``state.status == "pending"`` -> ``tool.started``
    * ``state.status == "running"`` -> ``tool.updated``
    * ``state.status == "completed"`` -> ``tool.completed``
    * ``state.status == "error"`` -> ``tool.failed``

    ``snapshots[callID]`` keeps the latest state seen; ``first_state``
    records the first non-empty status so a single part can be the
    *only* transition we see (e.g. only ``error`` -> ``tool.failed``,
    with no prior pending/running state).

    Returns the list of ``(event_name, payload)`` pairs appended, so
    callers can forward the same transitions to the ``on_tool``
    callback (chat transparency) without re-deriving them.
    """
    call_id = part.get("callID")
    tool = part.get("tool")
    if not call_id:
        return []
    state = part.get("state") or {}
    status = state.get("status")
    emitted: list[tuple[str, dict[str, Any]]] = []
    payload: dict[str, Any] = {
        "callID": call_id,
        "tool": tool,
        "state": state,
    }
    # First-time-only started event: emit on pending, or on the first
    # non-pending status if we never saw a pending part (the v2 wire
    # is permissive about whether pending is emitted).
    if call_id not in first_state:
        first_state[call_id] = status or "pending"
        if status == "pending":
            trace.append("tool.started", payload)
            emitted.append(("tool.started", payload))
            snapshots[call_id] = dict(payload)
            return emitted
        # No pending seen: emit started on the first part so the
        # trace still has the begin marker, then fall through to
        # the per-status event below.
        started_payload = {
            "callID": call_id,
            "tool": tool,
            "state": {"status": "pending", "input": state.get("input", {})},
        }
        trace.append("tool.started", started_payload)
        emitted.append(("tool.started", started_payload))
    # Per-status event
    if status == "running":
        trace.append("tool.updated", payload)
        emitted.append(("tool.updated", payload))
    elif status == "completed":
        trace.append("tool.completed", payload)
        emitted.append(("tool.completed", payload))
    elif status == "error":
        trace.append("tool.failed", payload)
        emitted.append(("tool.failed", payload))
    # Other statuses (e.g. "pending" after first_state was set) are
    # intentionally not re-emitted; the started event already covers
    # the begin marker.
    snapshots[call_id] = dict(payload)
    return emitted


class OpenCodeProcess:
    """Handle to a running OpenCode server process.

    OpenCode serve exposes a v2 HTTP API (no ``/api/`` prefix) that
    returns JSON for session + message endpoints. We use that, not the
    legacy v1 ``/api/session`` path, which now serves the web UI HTML
    for ``POST /api/session/{id}/message`` (this was the R0 bug fixed
    in M1.0). The serve picks the project via the ``x-opencode-directory``
    HTTP header; the model can be set per-message via
    ``{"model": {"providerID": "...", "modelID": "..."}, ...}``.
    """

    def __init__(
        self,
        spec: AgentSpec,
        process: asyncio.subprocess.Process,
        base_url: str,
        session_id: str,
    ):
        self.spec = spec
        self.process = process
        self.base_url = base_url
        self._session_id = session_id
        self.pid = process.pid
        # Client-level default socket timeout. This is the FLOOR for
        # callers that name no per-turn budget — the per-request
        # budget (turn_timeout+30, computed in send()/_send_message
        # from the turn's own budget) overrides it whenever the turn
        # knows its budget (P0-2 2026-09-20: the fixed 1000s default
        # used to beat the outer 4h fuse with a bare ReadTimeout).
        # Override via spec.env if needed.
        self._client = httpx.AsyncClient(base_url=base_url, timeout=1000.0)
        self._session_created = False

    @property
    def session_id(self) -> str:
        return self._session_id

    @session_id.setter
    def session_id(self, value: str) -> None:
        self._session_id = value

    def _default_headers(self) -> dict[str, str]:
        """Headers applied to every request to the serve.

        ``x-opencode-directory`` tells the serve which project to use for
        this request. One serve can host many projects; each request
        declares which one.
        """
        wd = str(self.spec.worktree_path) if self.spec.worktree_path else ""
        return {"x-opencode-directory": wd} if wd else {}

    async def _ensure_session(self) -> str:
        """Ensure a session exists, create if needed (v2 ``POST /session``)."""
        if self._session_created:
            return self._session_id

        response = await self._client.post(
            "/session", json={}, headers=self._default_headers()
        )
        response.raise_for_status()
        data = response.json()
        self._session_id = data.get("id", str(uuid.uuid4()))
        self._session_created = True
        return self._session_id

    async def send(
        self,
        message: Message,
        on_chunk: Callable[[str], Any] | None = None,
        trace: Any = None,
        trace_reasoning: bool = False,
        on_tool: Callable[[dict[str, Any]], Any] | None = None,
    ) -> AgentResult:
        """Send a message via v2 ``POST /session/{id}/message``.

        The response is a chunked JSON stream of the assistant message +
        parts. We concatenate any text parts and return them as the
        output. Streaming errors (e.g. ``AI_APICallError: Cannot connect
        to API``) are surfaced verbatim so the M1.prep trace captures
        the real failure.

        **Model-per-request (M1.4+M1.5 step 1).** When ``message.model``
        is set, it wins over ``self.spec.model`` for this one
        invocation -- the runtime resolves the model at submit time and
        the per-message override is the contract for any caller that
        needs a different model on a single turn (e.g. mid-session
        model switch). The override is a :class:`ModelRef` so
        structured ``{providerID, modelID}`` survives.

        **M1.8 streaming (optional).** ``on_chunk`` is invoked with
        each text part as it leaves the opencode stream. The contract
        is optional -- existing callers that don't pass it see no
        change in behaviour. R3 adapters (claude, codex) implement
        the same optional contract: per-chunk when the engine
        supports it, single-shot fallback otherwise.

        **Tool transparency (optional).** ``on_tool`` is invoked with
        one normalized event per tool transition (``{"callID",
        "tool", "status", "input", "output", "error", "title"}``;
        see ``sweave.chat.tools.tool_event``) as it leaves the
        stream -- the chat loop forwards these as ``chat.tool`` WS
        events + persists them on the assistant message. Sync or
        async; a raising callback is logged, never fatal.

        **M1.9 parts-model capture.** ``trace`` (a
        :class:`~sweave.runtime.trace_log.TraceLog`) receives structured
        events for every part we see:

        * ``tool.started | tool.updated | tool.completed | tool.failed``
          keyed by callID (snapshot-replace semantics on the same
          callID; the trace gets each transition).
        * ``step.boundary`` for each ``step-start`` / ``step-finish``
          pair, carrying ``reason``, ``cost``, ``tokens{input, output,
          reasoning, cache.{read, write}}``.
        * ``reasoning`` (only when ``trace_reasoning=True``) for each
          reasoning part.
        * ``tokens_used`` once at the terminal, aggregating all
          ``step-finish`` token deltas across this turn -- the audit
          anchor that backs the detail view's per-turn tokens/cost.
          ``input`` is the billed sum (steps×context); ``context_input``
          is the peak single-step prompt (live context size).

        **M1.9 terminal detection.** A turn is complete when
        ``info.time.completed`` is set AND ``info.finish`` is present
        on the same response object. The pre-M1.9 heuristic
        ("info.role == 'assistant' AND parts present") fired on every
        chunk and could prematurely declare success on a delta that
        happened to include a parts list. The new check pins terminal
        to the assistant-message-completion signal the v2 wire emits.

        The dead ``part.get("type") == "error"`` branch was removed;
        errors are read from ``info.error`` (the canonical v2 surface).
        """
        try:
            session_id = await self._ensure_session()
            # M1.9: instance attribute overrides the per-call kwarg so
            # callers that set ``proc.trace_reasoning = True`` once at
            # construction get the flag without re-passing it on every
            # send. (The kwarg is still useful for one-off overrides.)
            trace_reasoning = bool(
                trace_reasoning
                or getattr(self, "trace_reasoning", False)
            )

            # v2 body shape: parts[].text, optional agent, optional model.
            body: dict[str, Any] = {
                "parts": [{"type": "text", "text": message.content}],
            }
            # Per-message model override beats spec.model (M1.4+M1.5
            # step 1). Both paths funnel through the same wire builder
            # so the structured-vs-bare fallback stays in one place.
            if message.model is not None:
                wire_model = model_ref_to_wire(message.model)
                if wire_model is not None:
                    body["model"] = wire_model
                elif message.model.get("model_id"):
                    # Structured-but-incomplete ref (provider missing)
                    # falls back to the bare-name path with a warning
                    # emitted at the runtime, not here.
                    body["model"] = message.model["model_id"]
            elif self.spec.model:
                # Preserve the effort selection: a "+variant" suffix
                # rides along via the structured wire (the forms
                # differ per provider — live probe 2026-09-10
                # showed the bare suffix string 500s the catalog).
                ref_ = _parse_spec_model(self.spec.model)
                if ref_ is not None and getattr(self.spec, "variant", None):
                    ref_["variant"] = self.spec.variant
                if ref_ is not None:
                    wire_model = model_ref_to_wire(ref_)
                    if wire_model is not None:
                        body["model"] = wire_model
                elif model_id := self.spec.model:
                    # Unqualified; serve resolves from its own default.
                    body["model"] = model_id

            text_parts: list[str] = []
            saw_terminal = False
            last_error: str | None = None
            info_error: str | None = None
            # M1.9: tool snapshot by callID. The v2 wire emits
            # multiple parts per tool (pending -> running ->
            # completed | error) carrying the same callID; we keep
            # the latest state for the trace so the per-turn audit
            # trail shows the full lifecycle rather than the final
            # snapshot alone.
            tool_snapshots: dict[str, dict[str, Any]] = {}
            tool_first_state: dict[str, str] = {}
            # View step 2c: unknown part types are traced RAW
            # (once per type per turn - version-bump drift
            # degrades to "unknown part" rows, never silent,
            # never a turn failure).
            unknown_parts: set[str] = set()
            # Per-turn token aggregator (step-finish parts).
            total_input = 0
            total_output = 0
            total_reasoning = 0
            total_cache_read = 0
            total_cache_write = 0
            # Peak single-step prompt (live context size; the billed
            # sum above is steps×context, this is the fire-risk size).
            max_input = 0
            total_cost = 0.0
            # P0-2: per-request socket budget from the turn budget
            # (budget+30 drain tail, engine-path parity). The fixed
            # client default (1000s) used to win the race on multi-hour
            # budgets with a bare ReadTimeout. Absent/invalid keeps the
            # client default (legacy/tests).
            stream_timeout: float | None = None
            try:
                _budget = (message.metadata or {}).get("turn_timeout")
                if (
                    _budget is not None
                    and not isinstance(_budget, bool)
                    and float(_budget) > 0
                ):
                    stream_timeout = float(_budget) + 30.0
            except (TypeError, ValueError, AttributeError):
                stream_timeout = None
            try:
                async with self._client.stream(
                    "POST",
                    f"/session/{session_id}/message",
                    json=body,
                    headers=self._default_headers(),
                    **({"timeout": stream_timeout} if stream_timeout else {}),
                ) as response:
                    response.raise_for_status()
                    carry = ""
                    # Hygiene B7 (review-corrected): pieces the splitter
                    # emits are brace-balanced, so appending more bytes
                    # can never repair one that fails to parse — it is
                    # corrupt, not split (split-in-flight text stays in
                    # `carry` by construction). Count corrupt pieces
                    # immediately and drop them; a dangling carry at EOF
                    # (truncated final object) is counted below. Neither
                    # is ever silently dropped.
                    dropped_pieces = 0
                    async for chunk in response.aiter_text():
                        if not chunk:
                            continue
                        pieces, carry = _split_json_stream(chunk, carry)
                        for piece in pieces:
                            try:
                                obj = json.loads(piece)
                            except json.JSONDecodeError:
                                dropped_pieces += 1
                                continue
                            if not isinstance(obj, dict):
                                continue
                            info = obj.get("info") if isinstance(obj, dict) else None
                            info = info if isinstance(info, dict) else {}
                            # M1.9: terminal detection.
                            # info.time.completed set AND info.finish
                            # present -> the assistant message is
                            # done. info.error -> terminal + the
                            # error string we surface verbatim.
                            time_obj = info.get("time") or {}
                            finish = info.get("finish")
                            if time_obj.get("completed") is not None and finish:
                                saw_terminal = True
                                err_obj = info.get("error")
                                if err_obj:
                                    info_error = _format_info_error(err_obj)
                            for part in obj.get("parts", []) or []:
                                if not isinstance(part, dict):
                                    continue
                                ptype = part.get("type")
                                if ptype == "text":
                                    text = part.get("text", "")
                                    text_parts.append(text)
                                    if on_chunk is not None:
                                        try:
                                            result = on_chunk(text)
                                            if hasattr(result, "__await__"):
                                                await result
                                        except Exception as cb_err:  # noqa: BLE001
                                            logger.warning(
                                                "OpenCodeProcess.send: on_chunk "
                                                "callback raised: %s", cb_err
                                            )
                                elif ptype == "reasoning":
                                    if trace_reasoning and trace is not None:
                                        try:
                                            trace.append(
                                                "reasoning",
                                                {"text": part.get("text", "")},
                                            )
                                        except Exception as trace_err:  # noqa: BLE001
                                            logger.warning(
                                                "OpenCodeProcess.send: trace "
                                                "append failed: %s", trace_err
                                            )
                                elif ptype == "tool":
                                    # M1.9: parts-model trace capture.
                                    # Emit one trace event per state
                                    # transition; the callID is the
                                    # stable key. The same transitions
                                    # feed on_tool (chat transparency)
                                    # -- against a null trace when no
                                    # trace was passed, so the callback
                                    # never depends on tracing.
                                    emitted: list = []
                                    if trace is not None or on_tool is not None:
                                        _trace = (
                                            trace
                                            if trace is not None
                                            else _NullTrace()
                                        )
                                        try:
                                            emitted = _emit_tool_trace(
                                                _trace,
                                                tool_snapshots,
                                                tool_first_state,
                                                part,
                                            )
                                        except Exception as trace_err:  # noqa: BLE001
                                            logger.warning(
                                                "OpenCodeProcess.send: tool "
                                                "trace failed: %s", trace_err
                                            )
                                    if on_tool is not None:
                                        from sweave.chat.tools import tool_event

                                        for _name, _payload in emitted or ():
                                            try:
                                                _ev = tool_event(
                                                    _payload.get("callID"),
                                                    _payload.get("tool"),
                                                    _payload.get("state"),
                                                )
                                                _result = on_tool(_ev)
                                                if hasattr(_result, "__await__"):
                                                    await _result
                                            except Exception as cb_err:  # noqa: BLE001
                                                logger.warning(
                                                    "OpenCodeProcess.send: on_tool "
                                                    "callback raised: %s", cb_err
                                                )
                                elif ptype == "step-finish":
                                    if trace is not None:
                                        try:
                                            tokens = part.get("tokens") or {}
                                            cache = tokens.get("cache") or {}
                                            payload = {
                                                "reason": part.get("reason"),
                                                "cost": part.get("cost", 0),
                                                # opencode's input excludes cache
                                                # tokens (pricing.py input_basis).
                                                "input_basis": "exclusive",
                                                "tokens": {
                                                    "input": tokens.get("input", 0),
                                                    "output": tokens.get("output", 0),
                                                    "reasoning": tokens.get("reasoning", 0),
                                                    "cache": {
                                                        "read": cache.get("read", 0),
                                                        "write": cache.get("write", 0),
                                                    },
                                                },
                                            }
                                            trace.append("step.boundary", payload)
                                        except Exception as trace_err:  # noqa: BLE001
                                            logger.warning(
                                                "OpenCodeProcess.send: step "
                                                "trace failed: %s", trace_err
                                            )
                                    # Per-turn aggregation
                                    tokens = part.get("tokens") or {}
                                    cache = tokens.get("cache") or {}
                                    step_input = int(tokens.get("input", 0) or 0)
                                    total_input += step_input
                                    if step_input > max_input:
                                        max_input = step_input
                                    total_output += int(tokens.get("output", 0) or 0)
                                    total_reasoning += int(tokens.get("reasoning", 0) or 0)
                                    total_cache_read += int(cache.get("read", 0) or 0)
                                    total_cache_write += int(cache.get("write", 0) or 0)
                                    total_cost += float(part.get("cost", 0) or 0)
                                # step-start is currently just a
                                # marker; no per-event payload beyond
                                # the eventual step-finish's tokens.
                                # Note: there is no ``part.type ==
                                # "error"`` in the v2 wire; errors are
                                # surfaced via info.error (the
                                # pre-M1.9 dead branch was removed).
                                else:
                                    # View step 2c: an unrecognized
                                    # part type is traced RAW (once
                                    # per type per turn — bounded) so
                                    # a version bump that renames
                                    # parts degrades to "unknown part"
                                    # rows, never a turn failure.
                                    if ptype not in unknown_parts:
                                        unknown_parts.add(str(ptype))
                                        try:
                                            trace.append(
                                                "unknown_part",
                                                {
                                                    "type": str(ptype),
                                                    "raw": {
                                                        k: (v if v is None or isinstance(v, str | int | float | bool) else str(v)[:300])
                                                        for k, v in part.items()
                                                    },
                                                },
                                            )
                                        except Exception as trace_err:
                                            logger.warning(
                                                "OpenCodeProcess.send: unknown-part "
                                                "trace failed: %s", trace_err
                                            )
                    # EOF: a dangling carry (truncated final object)
                    # never parses — count it instead of dropping it
                    # silently. It surfaces in the no-terminal error
                    # below when the turn dies for it.
                    if carry.strip():
                        dropped_pieces += 1
            except httpx.HTTPStatusError as e:
                upstream = e.response.text.strip() if e.response is not None else ""
                return AgentResult(
                    success=False,
                    output="",
                    error=(
                        f"opencode serve "
                        f"{e.response.status_code if e.response else '?'}: "
                        f"{upstream or str(e)}"
                    ),
                )

            # M1.9: per-turn tokens_used audit anchor. Always
            # emit one at the end of the turn (terminal-bound).
            # ``input`` SUMS cumulative per-step prompts (each step
            # re-bills full history — honest billing, steps×context).
            # ``context_input`` is the peak single-step prompt (the
            # live context size; compaction triggers read this).
            if trace is not None:
                try:
                    trace.append(
                        "tokens_used",
                        {
                            "input": total_input,
                            "output": total_output,
                            "reasoning": total_reasoning,
                            "cache_read": total_cache_read,
                            "cache_write": total_cache_write,
                            "context_input": max_input,
                            "cost": total_cost,
                            "input_basis": "exclusive",
                        },
                    )
                except Exception as trace_err:  # noqa: BLE001
                    logger.warning(
                        "OpenCodeProcess.send: tokens_used trace failed: %s",
                        trace_err,
                    )

            output = "".join(text_parts).strip()
            if info_error:
                # info.error is the canonical v2 error surface. When
                # present (regardless of partial text), the assistant
                # message failed -- the partial text is included for
                # the audit trail but the result is failed.
                return AgentResult(success=False, output=output, error=info_error)
            if last_error and not output:
                return AgentResult(success=False, output="", error=last_error)
            if not saw_terminal:
                # M1.9: the terminal signal (``info.time.completed`` AND
                # ``info.finish``) is the wire's authoritative "this
                # assistant message is done". Without it we don't know
                # whether more parts are coming. The pre-M1.9 heuristic
                # ("parts + role==assistant") fired on every chunk,
                # including deltas; the new check pins terminal to the
                # explicit completion flag. Whether we have partial
                # output or no output at all, the safe call is
                # "incomplete turn" rather than "the answer".
                # Hygiene B7: name dropped pieces when they exist — a
                # turn that did work but lost its terminal part to a
                # mangled stream reads differently from an empty one.
                piece_note = (
                    f" ({dropped_pieces} stream piece(s) unparseable)"
                    if dropped_pieces
                    else ""
                )
                return AgentResult(
                    success=False,
                    output="",
                    error=(
                        "opencode serve: no terminal flag set "
                        "(stream ended without info.time.completed + info.finish; "
                        f"mid-stream or empty response?){piece_note}"
                    ),
                )
            return AgentResult(success=True, output=output, metadata={})
        except Exception as e:
            return AgentResult(success=False, output="", error=str(e))

    async def terminate(self) -> None:
        """Terminate the OpenCode process."""
        try:
            await self._client.aclose()
        except Exception:
            pass

        process = self.process
        try:
            if process.returncode is None:
                process.terminate()
                await asyncio.wait_for(process.wait(), timeout=10.0)
        except TimeoutError:
            process.kill()
            try:
                await process.wait()
            except Exception:
                pass
        finally:
            log_file = getattr(self, "_log_file", None)
            if log_file:
                try:
                    log_file.close()
                except Exception:
                    pass
                self._log_file = None

    async def wait(self) -> AgentResult:
        """Wait for process to complete."""
        returncode = await self.process.wait()
        return AgentResult(
            success=returncode == 0,
            output="",
            metadata={"returncode": returncode},
        )


class OpenCodeHarness(Harness):
    """OpenCode harness implementation using `opencode serve`.

The serve exposes two parallel HTTP surfaces:

* **v2 (stable, what we use)**: no ``/api/`` prefix. ``POST /session``
  creates a session; ``POST /session/{id}/message`` sends a prompt and
  streams a JSON response containing the assistant message + parts.
* **v1 (legacy, do not use)**: ``/api/session`` etc. ``POST /api/session/{id}/message``
  now serves the web UI HTML (this was the R0 bug fixed in M1.0).

The serve picks the project via the ``x-opencode-directory`` HTTP
header; the model can be set per-message via
``{"model": {"providerID": "ollama", "modelID": "qwen3:8b"}, ...}``.

Streaming response handling: the v2 message endpoint returns a chunked
JSON stream. ``OpenCodeProcess.send`` consumes it incrementally,
concatenates any text parts, and returns the joined text as
``AgentResult.output``. Upstream errors (e.g. ``AI_APICallError:
Cannot connect to API``) are surfaced verbatim so the M1.prep trace
captures the real failure.
"""

    name = "opencode"

    def __init__(self, command: str = "opencode", serve_args: list[str] | None = None):
        self.command = command
        self.serve_args = serve_args or ["--port", "0"]
        self._processes: dict[str, OpenCodeProcess] = {}

    def get_default_tools(self) -> list[str]:
        return [
            "bash", "read", "write", "edit", "glob", "grep",
            "task", "webfetch", "websearch", "todo", "skill",
            "patch", "lsp", "plan",
        ]

    async def offered_variants(
        self, models: list[dict[str, Any]]
    ) -> dict[str, list[str]] | None:
        """Opencode resolves variants itself; the list it offers is the
        serve's advertised one, which models sync records in the meta
        sidecar as ``variants`` (handed in by the caller). A model the
        sidecar does not know is left out (unknown, not empty)."""
        out: dict[str, list[str]] = {}
        for m in models:
            names = m.get("variants")
            if m.get("provider") and m.get("model_id") and isinstance(names, list):
                out[f"{m['provider']}/{m['model_id']}"] = [str(n) for n in names]
        return out

    async def health_check(self) -> bool:
        """Check if OpenCode is available."""
        try:
            proc = await asyncio.create_subprocess_exec(
                self._resolve_command(), "--version",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=creationflags_no_window(),
            )
            await proc.wait()
            return proc.returncode == 0
        except Exception:
            return False

    def _spawn_mock(self, spec: AgentSpec) -> AgentProcess:
        """Build a stub :class:`OpenCodeProcess` for tests.

        The stub uses a canned JSON session id and a canned message
        body that echoes ``spec.name`` (so each specialist's mock
        response is distinct). The v2 wire format is the same as the
        real endpoint. The session id is the specialist name with a
        fixed prefix so the M1.3 session-reuse path is exercised:
        a second delegation to the same specialist hits GET
        /session/{id} -> 200 (reuse), not POST /session (create).
        """
        import json as _json

        # Lazy import of httpx to keep the production import graph
        # minimal (the mock path is test-only).
        try:
            import httpx as _httpx
        except ImportError:  # pragma: no cover
            raise RuntimeError(
                "SWEAVE_MOCK_OPENCODE=1 requires httpx (it's a runtime dep anyway)"
            )

        # Stable per-specialist session id so the GET-reuse path
        # actually fires on a 2nd delegation. R4.0: emit a v2-faithful
        # ``ses_*`` id (underscore) so the runtime's ``ses_`` prefix
        # assertion passes and the mock matches the real serve's id
        # shape.
        session_id = f"ses_mock_{spec.name}"

        class _StubResponse:
            def __init__(self, status_code: int, body: str) -> None:
                self.status_code = status_code
                self._body = body.encode("utf-8")
                self.headers = {"content-type": "application/json"}

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    raise _httpx.HTTPStatusError(
                        "mock error", request=_httpx.Request("POST", "http://mock"),
                        response=self,
                    )

            def json(self) -> Any:
                import json as _json
                return _json.loads(self._body)

            @property
            def text(self) -> str:
                return self._body.decode("utf-8")

        class _StubStreamResponse:
            def __init__(
                self,
                chunks: list[str],
                *,
                status_code: int = 200,
                error_body: str = "",
            ) -> None:
                self.status_code = status_code
                self.headers = {"content-type": "application/json"}
                self._chunks = [c.encode("utf-8") for c in chunks]
                # When the mock returns a non-2xx, the caller still
                # consumes the response stream; the error body is
                # what the real serve's JSON error payload looks
                # like. The R4.0 wire-shape gate relies on
                # ``raise_for_status`` rejecting unknown ids.
                self._error_body = error_body

            def raise_for_status(self) -> None:
                if self.status_code >= 400:
                    import httpx as _httpx

                    raise _httpx.HTTPStatusError(
                        f"mock error {self.status_code}",
                        request=_httpx.Request(
                            "POST", "http://mock-opencode"
                        ),
                        response=self,  # type: ignore[arg-type]
                    )

            @property
            def text(self) -> str:
                # The harness reads ``response.text`` in the
                # ``HTTPStatusError`` catch path
                # (``opencode.py::send`` -> ``e.response.text``).
                # On a non-2xx the body is the error JSON; on a
                # 2xx it's the concatenated stream content (the
                # R4.0 wire-shape tests never read this on a 2xx).
                if self._error_body:
                    return self._error_body
                return b"".join(self._chunks).decode("utf-8")

            async def __aenter__(self) -> _StubStreamResponse:
                return self

            async def __aexit__(self, *exc: Any) -> None:
                return None

            async def aiter_text(self) -> Any:
                if self._error_body:
                    yield self._error_body
                    return
                for c in self._chunks:
                    yield c.decode("utf-8")

            async def aiter_bytes(self) -> Any:
                if self._error_body:
                    yield self._error_body.encode("utf-8")
                    return
                for c in self._chunks:
                    yield c

        class _StubClient:
            def __init__(self) -> None:
                self.session_id = session_id
                self.sent_session_ids: list[str] = []

            async def post(self, url: str, json: Any = None, headers: Any = None, **kw: Any) -> _StubResponse:
                if url == "/session":
                    return _StubResponse(200, _json.dumps({"id": self.session_id}))
                raise AssertionError(f"unexpected POST {url}")

            async def get(self, url: str, headers: Any = None, **kw: Any) -> _StubResponse:
                if url.startswith("/session/"):
                    sid = url[len("/session/"):].rsplit("/", 1)[0]
                    if sid == self.session_id:
                        return _StubResponse(
                            200, _json.dumps({"id": self.session_id})
                        )
                    # R4.0: a non-matching id (including any
                    # non-``ses_`` prefix) gets the same 404 the
                    # real serve emits for unknown sessions -- the
                    # runtime's recreate-on-404 path then creates a
                    # fresh session and rebinds. Pre-R4.0 the mock
                    # returned 200 for every /session/{id} GET,
                    # which is why the recreate path was untested.
                    return _StubResponse(
                        404,
                        _json.dumps({"error": "not_found", "session_id": sid}),
                    )
                raise AssertionError(f"unexpected GET {url}")

            def stream(
                self, method: str, url: str, json: Any = None, headers: Any = None, **kw: Any
            ) -> _StubStreamResponse:
                """Regular (non-async) method returning an async context
                manager -- the same shape as the real httpx
                ``AsyncClient.stream``. An ``async def`` here would
                return a coroutine, and ``async with`` on a coroutine
                fails ('coroutine' object does not support the
                asynchronous context manager protocol).
                """
                if method == "POST" and url.startswith("/session/"):
                    # R4.0: wire-shape contract. The mock now rejects
                    # ids that do not start with ``ses_`` (the v2
                    # session-id prefix) with a 500 -- matching the
                    # real serve's response for unknown / malformed
                    # session ids. Pre-R4.0 the mock accepted any
                    # ``/session/{anything}`` URL, which is why the
                    # chat-{hex} placeholder bug slipped through the
                    # test suite: every path looked fine, but the
                    # wire hit a real serve and 500'd. Now the mock
                    # surfaces the same failure mode.
                    sid = url[len("/session/"):].rsplit("/", 1)[0]
                    if not sid.startswith("ses_"):
                        return _StubStreamResponse(
                            [],
                            status_code=500,
                            error_body=_json.dumps({
                                "error": "unknown_session",
                                "session_id": sid,
                            }),
                        )
                    if sid != self.session_id:
                        return _StubStreamResponse(
                            [],
                            status_code=500,
                            error_body=_json.dumps({
                                "error": "unknown_session",
                                "session_id": sid,
                                "expected": self.session_id,
                            }),
                        )
                    # Echo the task's last word back so tests can assert
                    # the request body round-tripped through the mock.
                    prompt = ""
                    try:
                        parts = (json or {}).get("parts") or []
                        if parts and isinstance(parts[0], dict):
                            prompt = str(parts[0].get("text", ""))
                    except Exception:
                        prompt = ""
                    last_word = prompt.split()[-1] if prompt.split() else "ACK"
                    # M1.9: the mock matches the real v2 wire: the
                    # terminal signal (``info.time.completed`` +
                    # ``info.finish``) is set on the assistant
                    # message so the harness's terminal-detection fix
                    # accepts it as a complete response. Pre-M1.9
                    # tests relied on the "parts + role == assistant"
                    # heuristic; the new terminal check is stricter
                    # but more correct.
                    body = {
                        "info": {
                            "role": "assistant",
                            "time": {"created": 0, "completed": 1},
                            "finish": "stop",
                        },
                        "parts": [{
                            "type": "text",
                            "text": f"ACK from mock opencode for {spec.name}: {last_word}",
                        }],
                    }
                    # Thinking-capture tests:
                    # SWEAVE_MOCK_OPENCODE_REASONING=1 prepends a
                    # reasoning part (extended-thinking models emit
                    # these before their text). Gated by env so the
                    # default mock wire stays text-only.
                    if os.environ.get("SWEAVE_MOCK_OPENCODE_REASONING") == "1":
                        body["parts"].insert(0, {
                            "type": "reasoning",
                            "text": f"mock thinking for {spec.name}",
                        })
                    return _StubStreamResponse([_json.dumps(body)])
                raise AssertionError(f"unexpected STREAM {method} {url}")

            async def aclose(self) -> None:
                pass

        class _FakeProcess:
            pid = 99001
            returncode = None

        # Build the OpenCodeProcess using the existing class so the
        # runtime's type expectations match.
        proc = OpenCodeProcess(
            spec=spec,
            process=_FakeProcess(),  # type: ignore[arg-type]
            base_url="http://mock-opencode",
            # R4.0: seed the process's session_id with the issued
            # id (matching what ``POST /session`` would have
            # returned). Pre-R4.0 the constructor seeded an empty
            # string; the lax mock accepted any ``/session/{id}``
            # URL, so the empty id was silently masked. With the
            # R4.0 wire-shape tightening, the process must start
            # with a serve-issued id (``ses_mock_{name}``) so the
            # harness's ``send`` posts to a valid URL.
            session_id=session_id,
        )
        # The OpenCodeProcess.__init__ would normally have set
        # _client via httpx.AsyncClient(base_url=...). We replace it
        # with our stub AFTER construction so the runtime's
        # ``process._client.stream(...)`` calls hit the mock.
        proc._client = _StubClient()  # type: ignore[assignment]
        # Pre-populate the session_created flag so _ensure_session
        # takes the reuse path on subsequent calls.
        proc._session_created = True  # type: ignore[attr-defined]
        # And pretend the system prompt has been sent so the second
        # delegation just reuses the session.
        return proc

    async def spawn(self, spec: AgentSpec) -> AgentProcess:
        """Spawn a new OpenCode server for the agent.

        Test hook: if the environment variable ``SWEAVE_MOCK_OPENCODE=1``
        is set, return a stub :class:`OpenCodeProcess` whose ``_client``
        is a canned httpx mock. The stub serves the same wire format
        the real v2 endpoint emits (POST /session, POST /session/{id}/message
        streaming). This makes end-to-end tests deterministic without a
        live opencode subprocess or an LLM provider. Default behaviour
        (env var unset) is unchanged: real subprocess + real LLM.
        """
        if os.environ.get("SWEAVE_MOCK_OPENCODE") == "1":
            return self._spawn_mock(spec)
        env = os.environ.copy()
        env.update(spec.env)
        env = isolated_opencode_env(env)
        env["OPENCODE_MODEL"] = (
            # Strip a "+variant" effort suffix: the bare-string form is
            # NOT accepted by provider catalogs (live probe 2026-09-10:
            # opencode-go/glm-5.3-flash+max -> ProviderModelNotFoundError,
            # suffix only valid as the structured v2 `variant` field the
            # SpecialistRuntime body builder already emits). A suffix in
            # the env-form default model silently 500s every serve turn
            # (2026-09-10 dogfood: backend child 900s with zero output).
            qualified(parse_model_string(spec.model)) if spec.model else spec.model
        )

        # Create worktree directory
        spec.worktree_path.mkdir(parents=True, exist_ok=True)

        # Resolve command: 'opencode' is often a .cmd shim that CreateProcess
        # cannot execute directly - use the shim's .exe target when present.
        cmd = [self._resolve_command(), "serve", *self.serve_args]

        # Launch with stdout/stderr redirected to a log file. Holding serve
        # output in pipes can deadlock/crash the runtime (Bun illegal
        # instruction observed 2026-08-29) - never pipe serve output.
        log_path = Path(tempfile.gettempdir()) / f"sweave-opencode-{uuid.uuid4().hex[:8]}.log"
        log_file = open(log_path, "ab")

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=spec.worktree_path,
                env=env,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                creationflags=creationflags_no_window(),
            )
        except Exception:
            log_file.close()
            raise

        # Wait for server to be ready and get port (parsed from the log file)
        try:
            port = await self._wait_for_server_ready(process, log_path)
        except Exception:
            try:
                process.terminate()
            except Exception:
                pass
            log_file.close()
            raise
        base_url = f"http://127.0.0.1:{port}"

        # Create session
        session_id = str(uuid.uuid4())
        agent_process = OpenCodeProcess(spec, process, base_url, session_id)
        agent_process._log_file = log_file  # closed on terminate
        agent_process._log_path = log_path
        self._processes[session_id] = agent_process

        # Initialize with system prompt
        await agent_process.send(Message(
            type="system",
            content=spec.system_prompt,
        ))

        return agent_process

    async def attach(self, session_id: str, spec: AgentSpec) -> AgentProcess:
        """Attach to an existing OpenCode session.

        Stub: currently respawns. R1 connects to the shared per-project serve
        and resumes the stored session id.
        """
        return await self.spawn(spec)

    def _resolve_command(self) -> str:
        """Resolve the harness command to a directly executable path."""
        resolved = shutil.which(self.command)
        if resolved and resolved.lower().endswith((".cmd", ".bat")):
            exe = self._exe_from_shim(resolved)
            if exe:
                return exe
            # Fallback: run the shim through cmd.exe
            return resolved
        return resolved or self.command

    @staticmethod
    def _exe_from_shim(shim: str) -> str | None:
        """Extract the real executable targeted by an npm .cmd shim."""
        try:
            text = Path(shim).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        match = re.search(r'"([^"]+\.exe)"', text, re.IGNORECASE)
        if not match:
            return None
        target = match.group(1)
        # Expand npm shim variables (%dp0% / %~dp0% / %basedir% = the shim's directory)
        shim_dir = str(Path(shim).resolve().parent)
        target = re.sub(r"%~?dp0%|%basedir%", lambda _m: shim_dir, target, flags=re.IGNORECASE)
        target = Path(os.path.expandvars(target))
        if target.is_file():
            return str(target)
        return None

    async def _wait_for_server_ready(
        self, process: asyncio.subprocess.Process, log_path: Path
    ) -> int:
        """Poll the serve log file until the listening URL appears."""
        url_re = re.compile(r"http://[\d.]+:(\d+)")
        deadline = asyncio.get_event_loop().time() + 30.0
        while asyncio.get_event_loop().time() < deadline:
            if process.returncode is not None:
                raise RuntimeError(
                    f"OpenCode serve exited early (code {process.returncode}); "
                    f"log: {log_path}"
                )
            try:
                text = log_path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                text = ""
            match = url_re.search(text)
            if match:
                return int(match.group(1))
            await asyncio.sleep(0.25)
        raise RuntimeError(f"OpenCode server failed to start; log: {log_path}")


# Register the harness
harness_registry.register(OpenCodeHarness())
