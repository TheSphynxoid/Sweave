"""Live run observation (HARNESS_HARDENING_PLAN Step W).

Question: what is a running delegation doing and costing right now?

Owner: :func:`fold_run`, a pure fold over one delegation's trace (the
runtime's ``TraceLog`` is the only writer). The session usage
projector (``session_usage.py``) reads ``tokens_used``, which a turn
writes once at its END, so a running specialist showed nothing; the
per-step numbers already sit in ``step.boundary`` / ``tool.*`` /
``permission.asked``. This module is the one owner of "what a run
measured" (the hardening plan's Measurement fields); the watch
endpoints, ``scripts/watch_run.py`` and later the Stats page consume
it. Never writes, never raises on bad rows, never reads prompt or
response text (tool *inputs* are read only for the bash command: to
spot repeats, and to name the open call in the watcher's stall line;
it is truncated). A4 adds the detector's own events:
``loop_repeat_asked`` / ``loop_repeat_answered`` count into
``repeat_command_asked`` / ``repeat_command_answered`` (orchestrator
trace vocabulary is free-form — GOTCHAS #8).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from sweave.stats.session_usage import _created_of, _limit_of, _session_members
from sweave.timestamps import parse_stamp, stamp

#: Terminal statuses: a delegation in one of these has ended.
_ENDED = frozenset({"done", "failed", "review", "cancelled", "canceled"})

#: Characters of a bash command kept for the repeat count / display.
_COMMAND_CHARS = 200

#: Characters of an open bash command shown to a human (the watcher's
#: stall line, the soft-limit question's "last did").
_OPEN_DETAIL_CHARS = 120


def shorten_command(cmd: str) -> str:
    """A bash command for display: whitespace collapsed, cut to
    :data:`_OPEN_DETAIL_CHARS`. One owner for the shape every surface
    that names an in-flight command shows."""
    return " ".join(cmd.split())[:_OPEN_DETAIL_CHARS]

#: The A1 annotation (``runBash``): an earlier pipeline stage failed.
_STAGE_MARK = "[pipeline stages exited:"


def _num(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, int | float):
        return float(value)
    return 0.0


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return parse_stamp(value)
    except ValueError:
        return None


def _share(read: float, total: float) -> float | None:
    return round(read / total, 3) if total > 0 else None


def fold_run(
    events: Iterable[dict[str, Any]],
    *,
    record: Any = None,
    pending: dict[str, Any] | None = None,
    context_limit: float | None = None,
    now: datetime | None = None,
    recent: int = 20,
) -> dict[str, Any]:
    """Fold one delegation's trace into its live measurements.

    ``record`` (the Delegation) wins for identity, status and the end
    reason; ``pending`` is the delegation's escalation record when one
    is open (the trace has no "answered" event, the store does);
    ``context_limit`` is the model's ``limit.context`` (None = unknown).
    """
    status: str | None = None
    agent: str | None = None
    model: str | None = None
    tripped: str | None = None
    boundaries: list[tuple[float, float, float]] = []  # input, cache read, context
    fallback: dict[str, float] | None = None
    tool_calls = bash_calls = bash_failures = masked = asks = ceiling_asked = 0
    # A4: the detector's own trace events. The engine emits
    # ``loop_repeat_asked`` at the step boundary (once per key per
    # turn) and ``loop_repeat_answered`` when the human settles it;
    # the fold counts them so the watcher can surface a live loop.
    repeat_asked = repeat_answered = 0
    last_repeat: dict[str, Any] | None = None
    # A4 small fix (2026-11-23): a compaction boundary (reason
    # "compaction", engine loop.js) carries the SUMMARY call's tokens,
    # not a model step's — counted separately, excluded from the step
    # count and per-step window, billed into the run totals. last_compaction mirrors the newest one for the
    # watcher's ``compact:`` line (same pattern as last_repeat).
    compactions = 0
    last_compaction: dict[str, Any] | None = None
    # The summary calls are billed: their tokens join the run's totals
    # (never the per-step window or the step count).
    compaction_in = compaction_cache = 0.0
    commands: Counter[str] = Counter()
    # Calls per tool name and failed calls of any tool (the Stats page's
    # tools breakdown; the watcher reads only the bash counters).
    tools: Counter[str] = Counter()
    tool_failures = 0
    # callID -> (tool, detail): the open bash call's shortened command
    # rides beside its tool so the stall line can name what the agent
    # is stuck in (``open_tool`` stays the bare tool name — the
    # watcher's WAITING_TOOLS check compares against it).
    open_calls: dict[str, tuple[str, str | None]] = {}
    first_ts: datetime | None = None
    last_ts: datetime | None = None
    last_event: str | None = None

    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        name = ev.get("event")
        ts = _parse_ts(ev.get("ts"))
        if ts is not None:
            first_ts = first_ts or ts
            last_ts = ts
        if name != "reasoning" and isinstance(name, str):
            last_event = name
        try:
            if name == "status_changed":
                status = ev.get("status") or status
                agent = ev.get("agent") or agent
            elif name == "model_used":
                model = ev.get("model_wire") or model
            elif name == "step.boundary":
                tokens = ev.get("tokens") or {}
                if ev.get("handoff") is not None:
                    # Trip boundary: it carries the TURN totals, not a step.
                    tripped = str(ev.get("reason") or "trip")
                    continue
                if ev.get("reason") == "compaction":
                    # Not a step: its tokens belong to the summary call.
                    comp = ev.get("compaction") or {}
                    compactions += 1
                    compaction_in += _num(tokens.get("input"))
                    compaction_cache += _num((tokens.get("cache") or {}).get("read"))
                    last_compaction = {
                        "covered": int(_num(comp.get("coveredMessages"))),
                        "fallback": bool(comp.get("fallback")),
                    }
                    continue
                cache = tokens.get("cache") or {}
                inp = _num(tokens.get("input"))
                boundaries.append(
                    (inp, _num(cache.get("read")), max(inp, _num(tokens.get("context_input"))))
                )
            elif name == "tokens_used":
                fallback = {
                    "input": _num(ev.get("input")),
                    "cache_read": _num(ev.get("cache_read")),
                    "context": _num(ev.get("context_input")),
                }
            elif name == "tool.started":
                tool_calls += 1
                tools[str(ev.get("tool") or "?")] += 1
                detail: str | None = None
                if ev.get("tool") == "bash":
                    bash_calls += 1
                    cmd = ((ev.get("state") or {}).get("input") or {}).get("command")
                    if isinstance(cmd, str) and cmd.strip():
                        commands[cmd.strip()[:_COMMAND_CHARS]] += 1
                        detail = shorten_command(cmd)
                open_calls[str(ev.get("callID") or tool_calls)] = (
                    str(ev.get("tool") or "?"), detail
                )
            elif name == "tool.failed":
                open_calls.pop(str(ev.get("callID") or ""), None)
                tool_failures += 1
                if ev.get("tool") == "bash":
                    bash_failures += 1
            elif name == "tool.completed":
                open_calls.pop(str(ev.get("callID") or ""), None)
                if ev.get("tool") == "bash":
                    out = (ev.get("state") or {}).get("output")
                    if isinstance(out, str) and _STAGE_MARK in out:
                        masked += 1
            elif name == "permission.asked":
                asks += 1
            elif name == "turn_ceiling_asked":
                ceiling_asked += 1
            elif name == "loop_repeat_asked":
                repeat_asked += 1
                last_repeat = {
                    "command": ev.get("command"),
                    "count": ev.get("count"),
                    "outcome": ev.get("outcome"),
                }
            elif name == "loop_repeat_answered":
                repeat_answered += 1
        except Exception:  # noqa: BLE001 — a bad row never breaks the fold
            continue

    if boundaries:
        input_tokens = sum(b[0] for b in boundaries) + compaction_in
        cache_read = sum(b[1] for b in boundaries) + compaction_cache
        context_peak = max(b[2] for b in boundaries)
    elif fallback is not None:
        # The turn totals (engine loop.js) already include the summary calls.
        input_tokens = fallback["input"]
        cache_read = fallback["cache_read"]
        context_peak = fallback["context"]
    else:
        input_tokens, cache_read, context_peak = compaction_in, compaction_cache, 0.0
    window = boundaries[-recent:] if recent > 0 else boundaries

    error = None
    if record is not None:
        status = getattr(record, "status", None) or status
        agent = getattr(record, "agent", None) or agent
        model = model or (getattr(record, "model", None) or None)
        error = getattr(record, "error", None)
    ended = None
    if status in _ENDED:
        ended = error or status

    top = commands.most_common(1)
    reference = now or datetime.now()
    pend = None
    if isinstance(pending, dict) and pending.get("status") == "pending":
        question = pending.get("question")
        batch = pending.get("questions")
        if not question and isinstance(batch, list) and batch:
            # Batched ask (ask_human questions[]): name the first and the count.
            first = batch[0].get("question") if isinstance(batch[0], dict) else None
            question = f"{first} (+{len(batch) - 1} more)" if len(batch) > 1 else first
        pend = {"kind": pending.get("kind"), "question": question}

    return {
        "delegation_id": getattr(record, "delegation_id", None) if record is not None else None,
        "agent": agent,
        "status": status,
        "model": model,
        "steps": len(boundaries),
        "input_tokens": int(input_tokens),
        "cache_read": int(cache_read),
        "cache_share": _share(cache_read, input_tokens),
        "recent_cache_share": _share(sum(b[1] for b in window), sum(b[0] for b in window)),
        "context_peak": int(context_peak),
        "context_limit": int(context_limit) if context_limit else None,
        "context_pct": (
            round(context_peak / context_limit, 3) if context_limit and context_peak else None
        ),
        "tool_calls": tool_calls,
        "tool_failures": tool_failures,
        "tools": dict(tools),
        "bash_calls": bash_calls,
        "bash_failures": bash_failures,
        "masked_failures": masked,
        "asks": asks,
        "ceiling_asked": ceiling_asked,
        # A4: the repeated-command detector's asks (and their answers).
        # last_repeat names the CURRENT loop so a live card can show it;
        # None when the detector has not fired.
        "repeat_command_asked": repeat_asked,
        "repeat_command_answered": repeat_answered,
        "last_repeat": last_repeat,
        # A4 small fix: compactions are counted apart from steps (their
        # tokens belong to the summary call); last_compaction mirrors
        # the newest one ({covered, fallback}) for the watcher's line.
        "compactions": compactions,
        "last_compaction": last_compaction,
        "pending": pend,
        "top_command": {"command": top[0][0], "count": top[0][1]} if top else None,
        # The newest tool call still in flight (None = between calls).
        # A parent inside a joined ``defer`` is waiting, not stalled.
        # open_detail is that SAME call's bash command (shortened,
        # whitespace collapsed) or None — the stall line's "in:" clause.
        "open_tool": list(open_calls.values())[-1][0] if open_calls and not ended else None,
        "open_detail": (
            list(open_calls.values())[-1][1] if open_calls and not ended else None
        ),
        "last_event": last_event,
        "last_event_ts": stamp(last_ts) if last_ts else None,
        "idle_seconds": int((reference - last_ts).total_seconds()) if last_ts else None,
        "wall_seconds": int((last_ts - first_ts).total_seconds()) if first_ts and last_ts else None,
        "tripped": tripped,
        "ended": ended,
    }


def build_watch(
    records: Iterable[Any],
    *,
    session_id: str | None = None,
    delegation_id: str | None = None,
    trace_reader: Callable[[str], list[dict[str, Any]]],
    meta_reader: Callable[[str], dict[str, Any]] | None = None,
    pending_reader: Callable[[str], dict[str, Any] | None] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Live measurements for one session's tree, or one delegation.

    Rows are ordered by creation. Every reader is best-effort: a
    failing one degrades that field, never the payload.
    """
    rows = list(records)
    if session_id is not None:
        members = _session_members(session_id, rows)
    else:
        members = [r for r in rows if getattr(r, "delegation_id", None) == delegation_id]
    members.sort(key=lambda r: _created_of(r) or datetime.min)

    def _safe(fn: Callable[[str], Any] | None, arg: str, default: Any) -> Any:
        if fn is None:
            return default
        try:
            return fn(arg)
        except Exception:  # noqa: BLE001
            return default

    out = []
    for rec in members:
        did = str(getattr(rec, "delegation_id", "") or "")
        events = _safe(trace_reader, did, [])
        row = fold_run(
            events if isinstance(events, list) else [],
            record=rec,
            pending=_safe(pending_reader, did, None),
            now=now,
        )
        limit = None
        if row["model"] and meta_reader is not None:
            limit = _limit_of(row["model"], meta_reader)
        if limit:
            row["context_limit"] = int(limit)
            row["context_pct"] = (
                round(row["context_peak"] / limit, 3) if row["context_peak"] else None
            )
        out.append(row)
    return {
        "session_id": session_id,
        "generated_at": stamp(now or datetime.now()),
        "delegations": out,
    }
