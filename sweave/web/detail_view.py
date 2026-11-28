"""Delegation detail view (M1.9 step 4).

A read-side rendering of a single delegation's trace JSONL into the
sections the UI detail view patches into place (and the same data the
``sweave log <id>`` CLI prints):

* ``delegation_id`` -- the id.
* ``composed_prompt`` -- the M1.7 step 4 audit payload (memory_chars,
  whats_new_chars, synthesis_chars, transcript_ref_chars, user_chars,
  dropped_* counts). The UI's collapsible "composed prompt" section.
* ``tool_timeline`` -- one entry per callID (snapshot semantics):
  the latest state for each tool the specialist ran, plus the full
  state list so the UI can show lifecycle (pending -> running ->
  completed | error).
* ``tokens`` -- the per-turn ``tokens_used`` payload (input, output,
  reasoning, cost, cache, context_input). Aggregates across all step-finish parts.
* ``status_timeline`` -- the status transitions (queued -> running
  -> review | done | failed) with timestamps.
* ``estimate_vs_actual`` -- M2.0: the stored caller-supplied
  ``{tokens, seconds}`` estimate echoed beside actuals (trace
  ``tokens_used`` summed across turns + created->completed wall
  seconds). Missing trace/record degrades to nulls, never raises.
* ``review_request`` -- M2.1: the stored review-request record
  echoed verbatim (None = no review requested: pre-M2.1 records,
  failed delegations, unknown ids). Read side of the M2.0
  detail-fold precedent; no new endpoint.
* ``engine_session_id`` -- M2.1-follow-up: the opencode session id
  that ran this delegation (display + forensics without
  trace-digging). None for pre-change records.
* ``record`` -- review deepening Phase 1 (follow-up spec B,
  subsumed): the record header the modal needs — status, agent,
  task (+140-char snippet, the TurnDelegations card rule),
  output summary (2000 chars, truncated with marker), error,
  created/completed stamps, blocking, needs_attention. None when
  the record is missing (same degrade contract as the trace).
* ``review_bundle`` -- Phase 1: the ``{path, bytes, truncated,
  scope}`` pointer echoed verbatim (None = pre-change record or
  unknown id; ``path`` None = degraded capture, scope says why).
* ``verdict`` -- M2.2: the reviewer verdict record echoed verbatim
  (None = unjudged: pre-M2.2 records, non-review statuses,
  unknown ids). Advisory only — the detail surface shows it, never
  acts on it.
* ``fix_rounds`` -- M2.2 follow-up: the fix-round children of this
  delegation (``{delegation_id, agent, status, fix_round}`` each,
  oldest first; [] when none). Read side of the fix lineage.
* ``transcript`` -- Specialist-view plan Amendment 2026-09-16, step
  2a: per-turn blocks projected from the native-engine sidecar
  journal (prompt actually sent, assistant text, tools with
  lifecycle, reasoning from the trace, per-turn tokens). One block
  per ``/run`` turn; ``user_message_id`` (protocol v3) names the
  prompt unit. ADDITIVE key owned by the transparency track
  (``sweave/web/transcript_view.py``; the engine extends this
  payload, never a second surface). Degrades to ``None`` for
  opencode turns / pre-change records / unknown sessions — never
  an empty promise, never a crash.
* ``transcript_scoped`` -- 2026-11-27: True when the transcript was
  narrowed to this delegation's own turns (the trace's
  ``engine_user_message`` ids). A chat turn shares its engine session
  with every other turn of the conversation, so the unscoped journal
  showed each turn the whole conversation. False = the trace names no
  turn the journal knows (failed before the engine answered, pre-v3
  traces): the whole session is shown, and the UI says so.
* ``price`` -- USAGE_LEDGER Phase 0: the shared
  ``sweave/stats/pricing.py`` projection (summed ``tokens_used`` x
  sidecar rates, provider cost wins on key-presence). Additive, nulls
  on missing trace/rates -- never raises.

The trace is the source of truth (the JSONL is appended on every
state change). This module is the read-side projector: it never
mutates state, never raises on a missing file. A missing trace
returns a minimal detail view (just the id + empty sections).
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from sweave.timestamps import parse_stamp


def _read_trace_events(trace_dir: Path, delegation_id: str) -> list[dict[str, Any]]:
    """Read every line of a trace file. Bad lines are skipped (the
    trace is best-effort detail, not source of truth).

    The path resolves through :meth:`TraceLog.path_for` — the single
    writer of the trace-path shape — so a traversal-shaped id raises
    :class:`~sweave.security.UnsafeIdentifier` here instead of reading
    outside ``trace_dir`` (2026-10-02 security pass; routes map the
    raise to a 400)."""
    from sweave.runtime.trace_log import TraceLog

    path = TraceLog.path_for(trace_dir, delegation_id)
    if not path.exists():
        return []
    out: list[dict[str, Any]] = []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            out.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return out


def _parse_ts(value: Any) -> datetime | None:
    """Best-effort datetime parse (datetime passthrough, ISO string,
    else None — the projection never raises)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return parse_stamp(value)
        except ValueError:
            return None
    return None


def render_estimate_vs_actual(
    *,
    estimate: dict[str, Any] | None,
    events: list[dict[str, Any]],
    created_at: Any = None,
    completed_at: Any = None,
) -> dict[str, Any]:
    """Project estimate-vs-actual for one delegation (M2.0).

    * ``estimate`` — the stored caller-supplied ``{tokens, seconds}``
      (or None = "no estimate supplied"); echoed verbatim.
    * actual tokens — SUMMED across every trace ``tokens_used`` event
      (differs from the ``tokens`` section's last-wins display: that
      one shows the latest turn, this one totals the delegation).
      ``context_input`` is the exception: peak live context (MAX
      across events — summing cumulative per-step prompts would
      report steps×context as a size).
    * actual seconds — created→completed wall time, when both stamps
      exist (a still-running delegation reports null).

    Missing trace / missing record degrades to nulls, never raises.
    """
    total: dict[str, Any] | None = None
    for ev in events:
        if ev.get("event") != "tokens_used":
            continue
        if total is None:
            total = {
                "input": 0, "output": 0, "reasoning": 0,
                "cache_read": 0, "cache_write": 0, "cost": 0,
                "context_input": 0,
            }
        for key in ("input", "output", "reasoning", "cache_read", "cache_write"):
            value = ev.get(key, 0)
            total[key] += value if isinstance(value, int | float) else 0
        peak = ev.get("context_input", 0)
        if isinstance(peak, int | float) and peak > total["context_input"]:
            total["context_input"] = peak
        cost = ev.get("cost", 0)
        total["cost"] += cost if isinstance(cost, int | float) else 0

    seconds: float | None = None
    start = _parse_ts(created_at)
    end = _parse_ts(completed_at)
    if start is not None and end is not None:
        seconds = (end - start).total_seconds()

    return {
        "estimate": dict(estimate) if estimate else None,
        "actual": {"tokens": total, "seconds": seconds},
    }


def _render_price(
    *,
    events: list[dict[str, Any]],
    model: Any = None,
    meta_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Project per-turn price via the shared helper (Phase 0).

    Additive detail key: summed ``tokens_used`` x sidecar rates.
    Never raises; missing trace/rates degrade to nulls (unpriced).
    """
    try:
        from sweave.stats.pricing import price_for_events

        return price_for_events(events, model, meta_entry)
    except Exception:  # noqa: BLE001 -- pricing never fails a read path
        return {
            "model": None,
            "rates_per_1m": None,
            "estimated_cost": None,
            "free": None,
            "estimated": True,
            "source": "none",
        }


#: Task snippet length (Phase 1 record header). Matches the
#: TurnDelegations card rule (``TASK_SNIPPET_CHARS``) so the modal
#: header and the inline card truncate identically.
TASK_SNIPPET_CHARS = 140

#: Output summary length (Phase 1 record header). The modal needs
#: substance (response + verdict context), but the payload stays
#: bounded — longer output truncates with a marker.
OUTPUT_SUMMARY_CHARS = 2000


def _snippet(text: Any, limit: int) -> str | None:
    """Truncate *text* to *limit* chars with a marker. None in →
    None out (missing output is not empty output)."""
    if text is None:
        return None
    s = str(text)
    if len(s) <= limit:
        return s
    return s[:limit] + f"… [truncated {len(s) - limit} chars]"


def render_record_header(record: dict[str, Any] | None) -> dict[str, Any] | None:
    """Project the record header for the detail payload (Phase 1).

    Status/agent/task/output/error/stamps/blocking/attention — what
    the modal needs without a second round-trip. Never raises;
    missing record → None (same degrade contract as a missing
    trace).
    """
    if not record:
        return None
    return {
        "status": record.get("status"),
        "agent": record.get("agent"),
        "task": record.get("task"),
        "task_snippet": _snippet(record.get("task") or "", TASK_SNIPPET_CHARS),
        "output_summary": _snippet(record.get("output"), OUTPUT_SUMMARY_CHARS),
        "error": record.get("error"),
        "created_at": record.get("created_at"),
        "completed_at": record.get("completed_at"),
        "blocking": record.get("blocking"),
        "needs_attention": record.get("needs_attention"),
    }


def render_detail_view(
    delegation_id: str,
    *,
    trace_dir: Path,
    estimate: dict[str, Any] | None = None,
    created_at: Any = None,
    completed_at: Any = None,
    review_request: dict[str, Any] | None = None,
    engine_session_id: str | None = None,
    record: dict[str, Any] | None = None,
    review_bundle: dict[str, Any] | None = None,
    verdict: dict[str, Any] | None = None,
    fix_rounds: list[dict[str, Any]] | None = None,
    model: str | None = None,
    meta_entry: dict[str, Any] | None = None,
    journal_path: Path | None = None,
) -> dict[str, Any]:
    """Project a trace into the detail-view sections.

    Returns the dict the UI / CLI consume. Always returns; a missing
    trace returns a minimal record (id + empty sections).
    Record-side inputs (``estimate`` + stamps) are optional so offline
    readers (``sweave log``, which has the trace but no store) keep
    working: estimate degrades to null while actual tokens still
    project from the trace.
    """
    events = _read_trace_events(trace_dir, delegation_id)

    composed_prompt: dict[str, Any] | None = None
    tool_timeline: dict[str, dict[str, Any]] = {}
    tokens: dict[str, Any] | None = None
    status_timeline: list[dict[str, Any]] = []

    for ev in events:
        name = ev.get("event")
        if name == "composed_prompt":
            composed_prompt = {
                "memory_chars": ev.get("memory_chars", 0),
                "whats_new_chars": ev.get("whats_new_chars", 0),
                "synthesis_chars": ev.get("synthesis_chars", 0),
                "transcript_ref_chars": ev.get("transcript_ref_chars", 0),
                "user_chars": ev.get("user_chars", 0),
                "dropped_memory": ev.get("dropped_memory", 0),
                "dropped_whats_new": ev.get("dropped_whats_new", 0),
                "dropped_synthesis": ev.get("dropped_synthesis", 0),
            }
        elif name in ("tool.started", "tool.updated", "tool.completed", "tool.failed"):
            call_id = ev.get("callID")
            if not call_id:
                continue
            entry = tool_timeline.setdefault(
                call_id,
                {
                    "callID": call_id,
                    "tool": ev.get("tool"),
                    "states": [],
                    "started_at": ev.get("ts"),
                },
            )
            entry["states"].append(ev.get("state") or {})
            # Keep the latest status as the snapshot entry's status
            latest_state = ev.get("state") or {}
            entry["status"] = latest_state.get("status")
            entry["output"] = latest_state.get("output")
            entry["error"] = latest_state.get("error")
            entry["title"] = latest_state.get("title")
            entry["input"] = latest_state.get("input")
            entry["time"] = latest_state.get("time")
            # TOOL_CARDS step 2: project the additive `detail` blob from
            # the LATEST state the same backend builder the chat rows use
            # (one builder serves both renderers -- the vitest matrix pins
            # both against the same shape). The extras live on `state`
            # (window/exit/count/old-capture); absent on legacy traces ->
            # the UI degrades to the raw output card. Never raises.
            try:
                from sweave.chat.tools import build_tool_detail

                st = latest_state if isinstance(latest_state, dict) else {}
                extras = {
                    k: v
                    for k, v in st.items()
                    if k not in ("status", "input", "output", "error", "title", "time")
                }
                detail = build_tool_detail(
                    entry.get("tool"),
                    st.get("input", {}) or {},
                    extras,
                    st.get("output"),
                    st.get("error"),
                )
                if detail:
                    entry["detail"] = detail
            except Exception:  # noqa: BLE001 -- the fold must never raise
                pass
        elif name == "tokens_used":
            tokens = {
                "input": ev.get("input", 0),
                "output": ev.get("output", 0),
                "reasoning": ev.get("reasoning", 0),
                "cache_read": ev.get("cache_read", 0),
                "cache_write": ev.get("cache_write", 0),
                "context_input": ev.get("context_input", 0),
                "cost": ev.get("cost", 0),
            }
        elif name == "status_changed":
            status_timeline.append(
                {
                    "status": ev.get("status"),
                    "source": ev.get("source"),
                    "ts": ev.get("ts"),
                }
            )

    # Specialist-view plan Amendment 2026-09-16, step 2a: the
    # ADDITIVE ``transcript`` key — engine journal -> per-turn
    # blocks (prompt actually sent, assistant text, tools with
    # lifecycle, reasoning, tokens). Degrades to None when there
    # is nothing to project (opencode turns, pre-change records,
    # unknown engine session) — the fold never raises on it.
    #
    # Hygiene B6: freeze honest end-state on tool rows. An abort /
    # max_steps / timeout mid-tool-loop leaves tool.started without
    # a terminal event; latest-status-wins then shows the tool as
    # pending/running FOREVER on a terminal delegation. When the
    # record is terminal (done/failed/review — the turn is over by
    # definition), a still-open row is rewritten to "aborted". Live
    # (queued/running) delegations are untouched. Review note: the
    # DetailView liveness predicate reads delegation status, not tool
    # rows — the win here is forensic honesty (no immortal "running"
    # tool on a dead turn), plus any future row-level liveness check.
    _terminal = isinstance(record, dict) and record.get("status") in {
        "done",
        "failed",
        "review",
    }
    if _terminal:
        for _entry in tool_timeline.values():
            if _entry.get("status") in ("pending", "running"):
                _entry["status"] = "aborted"
    from sweave.web.transcript_view import render_transcript_blocks

    try:
        transcript = render_transcript_blocks(
            engine_session_id, events, journal_path=journal_path
        )
    except Exception:  # noqa: BLE001 — the fold must never raise
        transcript = None
    transcript, transcript_scoped = _scope_transcript(transcript, events)

    return {
        "delegation_id": delegation_id,
        "composed_prompt": composed_prompt,
        # Amendment 2026-09-16 step 2a: per-turn transcript blocks
        # (engine journal). Additive key; pre-change delegations
        # carry None (content absent, never a crash).
        "transcript": transcript,
        "transcript_scoped": transcript_scoped,
        "tool_timeline": list(tool_timeline.values()),
        "tokens": tokens,
        "status_timeline": status_timeline,
        "estimate_vs_actual": render_estimate_vs_actual(
            estimate=estimate,
            events=events,
            created_at=created_at,
            completed_at=completed_at,
        ),
        "review_request": dict(review_request) if review_request else None,
        "engine_session_id": engine_session_id,
        "record": render_record_header(record),
        "review_bundle": dict(review_bundle) if review_bundle else None,
        "verdict": dict(verdict) if verdict else None,
        "fix_rounds": [dict(f) for f in fix_rounds] if fix_rounds else [],
        "price": _render_price(events=events, model=model, meta_entry=meta_entry),
    }


def _scope_transcript(
    transcript: list[dict[str, Any]] | None, events: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]] | None, bool]:
    """Narrow the journal's blocks to the turns this delegation ran.

    The trace's ``engine_user_message`` events name them. When none of
    those ids is in the journal, every block is kept (unscoped) rather
    than showing nothing.
    """
    if not transcript:
        return transcript, False
    ids = {
        ev.get("id")
        for ev in events
        if ev.get("event") == "engine_user_message" and isinstance(ev.get("id"), str)
    }
    own = [b for b in transcript if b.get("user_message_id") in ids]
    if own:
        return own, True
    return transcript, False


#: Characters of each tool output the detail payload carries; the rest
#: is one request away (``GET /api/delegations/{id}/tools/{call_id}``).
#: A long run's payload was 4-7 MB, mostly tool outputs repeated in
#: every lifecycle state and again in the transcript. The UI shows a
#: call's output only once the row is opened, so the preview is short.
TOOL_OUTPUT_PREVIEW_CHARS = 500

#: ``detail`` keys that repeat output bytes (bash's excerpt, a write's
#: pre-write capture); the opened row fetches them with the whole call.
_HEAVY_DETAIL_KEYS = ("output_excerpt", "old_capture")


def _preview_tool(entry: dict[str, Any], limit: int) -> None:
    """Clip one tool entry's output in place, recording the full size."""
    out = entry.get("output")
    if out is None and isinstance(entry.get("result"), str):
        out = entry["result"]
    entry.pop("result", None)  # transcript rows carried the output twice
    entry.pop("args", None)  # ... and the input twice (``input`` stays)
    detail = entry.get("detail")
    if isinstance(detail, dict) and any(k in detail for k in _HEAVY_DETAIL_KEYS):
        entry["detail"] = {k: v for k, v in detail.items() if k not in _HEAVY_DETAIL_KEYS}
        # bash's excerpt is a clip of the output (flagged below if the
        # output itself is clipped); a write's capture is data of its own.
        if "old_capture" in detail:
            entry["output_truncated"] = True
    if not isinstance(out, str):
        entry["output"] = out
        return
    entry["output_chars"] = len(out)
    if len(out) > limit:
        entry["output"] = out[:limit]
        entry["output_truncated"] = True
    else:
        entry["output"] = out


def slim_detail(
    detail: dict[str, Any], *, limit: int = TOOL_OUTPUT_PREVIEW_CHARS
) -> dict[str, Any]:
    """The detail payload the UI loads: tool outputs as previews.

    Drops each timeline row's ``states`` (every lifecycle state with
    its own copy of the output; nothing reads them) and clips outputs
    to ``limit`` chars with ``output_chars`` / ``output_truncated`` so
    the UI can offer the rest. When the trace's timeline has calls, the
    transcript's copies of the same calls are dropped (``tool_count``
    keeps their number); the timeline is the one the UI lists. Mutates
    and returns ``detail``.
    """
    timeline = detail.get("tool_timeline") or []
    for entry in timeline:
        entry.pop("states", None)
        _preview_tool(entry, limit)
    for block in detail.get("transcript") or []:
        tools = block.get("tools") or []
        if timeline:
            block["tool_count"] = len(tools)
            block["tools"] = []
            continue
        for tool in tools:
            _preview_tool(tool, limit)
    return detail


def find_tool_call(detail: dict[str, Any], call_id: str) -> dict[str, Any] | None:
    """One tool call from an unslimmed detail: the trace's timeline row
    first (it has the error and title), else the journal's transcript row."""
    for entry in detail.get("tool_timeline") or []:
        if entry.get("callID") == call_id:
            found = {k: v for k, v in entry.items() if k != "states"}
            return found
    for block in detail.get("transcript") or []:
        for tool in block.get("tools") or []:
            if tool.get("callID") == call_id:
                found = dict(tool)
                if found.get("output") is None and found.get("result") is not None:
                    found["output"] = found["result"]
                found.pop("result", None)
                return found
    return None
