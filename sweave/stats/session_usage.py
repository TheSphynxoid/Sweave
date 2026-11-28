"""Session usage projector (chat session detail header).

A pure read-side fold over Delegation records + per-delegation trace
``tokens_used`` events, scoped to ONE chat session. Design rule (same
as the usage ledger): everything needed already persists — records
carry agent/model/status/kind/parent links, traces carry the token
audit anchor. The projector never writes, never raises on bad rows,
and never collects prompt/response TEXT (counts and shapes only).

Session membership (user ruling: price covers ALL session work):
* direct: ``parent_session_id == session_id`` (chat turns + task
  children that propagate the session id, incl. fix rounds).
* transitive: any delegation whose ``parent_task_id`` chain leads to
  a member (MCP ``defer`` children carry no session id — only the
  parent link — so without the walk they would be invisible).
* every record counts (retries linked by parent, not merged — the
  ledger's stated rule).

Token rules (ledger precedent):
* ``input``/``output``/``reasoning``/``cache_*`` SUM across every
  ``tokens_used`` event (billed sum, steps×context).
* ``context_input`` is the peak live context (MAX, not sum).
* missing trace / no events degrades to zeros, never an error.

Price rules (shared ``sweave/stats/pricing.py`` fold per delegation,
summed): ``estimated_cost`` (never invented), ``cost_source``
(worst of the member turns: none > rates > provider), ``unpriced``
(True when no member priced). Compute-on-read; unpriced never
renders as $0 (the Free-never-$0 display rule lives in ``items``
+ the frontend ``fmtCost`` twin).

Context rules (user ruling: track ALL the limits):
* ``used`` = peak ``context_input`` across member delegations.
* ``per_model`` = per-model peak + that model's
  ``models.meta.json`` ``limit.context`` (null = unknown — never
  invented; mixed-model sessions keep every limit visible).
* headline ``limit``/``model`` = the most recent chat-kind member's
  model (the live orchestrator context the bar describes), falling
  back to the most recent member of any kind. ``pct`` = used/limit
  when both known.

``items`` (extendible contract): the ordered pill list the chat
header renders GENERICALLY — ``{key, label, value, display, hint?,
tone?}``. New backend metrics append here with zero frontend
changes; the frontend renders unknown keys as plain pills and
ignores unknown tones. ``value`` is the raw number (or null),
``display`` the pre-formatted string (the frontend falls back to
its own formatting when absent — stale-server degrade).

In-depth breakdown (the context pill's drill-down — all ADDITIVE,
all degrade to null/[] and never raise):
* ``prompt_composition`` — the freshest chat turn's
  ``composed_prompt`` audit (section chars + share of the composed
  total + dropped counts): what the prompt is MADE of — memory,
  what's-new, synthesis, transcript ref, instructions, skills, user
  message. Latest chat member carrying the event wins; None when no
  member has one yet.
* ``tools`` — tool-call share across member traces: per-tool calls,
  errors, output chars + share of total tool-output volume (the
  "tool calls percentage"), top 8 + an ``other`` bucket.
* ``by_model`` rows also carry ``estimated_cost`` +
  ``unpriced_turns`` (per-model price needs no extra reads — the
  shared fold already prices each member).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import datetime
from typing import Any

from sweave.timestamps import parse_stamp, stamp


def _num(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, int | float):
        return float(value)
    return 0.0


def _compact(n: float | None) -> str:
    """Compact token scale (1.2K / 3.4M) — mirrors the web fmtTok."""
    if n is None:
        return "—"
    v = float(n)
    if v >= 1_000_000:
        s = v / 1_000_000
        return f"{s:.0f}M" if v >= 10_000_000 else f"{s:.1f}M"
    if v >= 1_000:
        s = v / 1_000
        return f"{s:.0f}K" if v >= 10_000 else f"{s:.1f}K"
    return str(int(round(v)))


def _fmt_cost_display(estimated: float | None, source: str, unpriced: bool) -> str:
    """Cost pill text: Free-never-$0, unpriced-never-$0."""
    if unpriced and (estimated is None or estimated <= 0):
        return "unpriced"
    est = estimated or 0.0
    if est <= 0:
        return "Free"
    return f"${est:.4f}"


def _context_tone(pct: float | None) -> str:
    if pct is None:
        return "default"
    if pct >= 0.95:
        return "critical"
    if pct >= 0.8:
        return "warning"
    return "default"


def _created_of(rec: Any) -> datetime | None:
    created = getattr(rec, "created_at", None)
    if isinstance(created, datetime):
        return created
    if isinstance(created, str):
        try:
            return parse_stamp(created)
        except ValueError:
            return None
    return None


def _session_members(session_id: str, records: Iterable[Any]) -> list[Any]:
    """Direct + transitive session members (see module docstring)."""
    rows = list(records)
    by_id: dict[str, Any] = {}
    for r in rows:
        try:
            did = str(getattr(r, "delegation_id", "") or "")
        except Exception:  # noqa: BLE001 — bad rows never break the fold
            continue
        if did:
            by_id[did] = r
    members: dict[str, Any] = {}
    for r in rows:
        try:
            if str(getattr(r, "parent_session_id", "") or "") == session_id:
                members[str(getattr(r, "delegation_id", ""))] = r
        except Exception:  # noqa: BLE001
            continue
    # Transitive walk: children whose parent chain reaches a member.
    # Fixed-point loop (delegation trees are shallow; chains cap at
    # depth 2 by the DelegationManager, fix rounds add one more).
    changed = True
    while changed:
        changed = False
        for r in rows:
            try:
                did = str(getattr(r, "delegation_id", "") or "")
                parent = str(getattr(r, "parent_task_id", "") or "")
            except Exception:  # noqa: BLE001
                continue
            if not did or did in members:
                continue
            if parent and parent in members:
                members[did] = r
                changed = True
    return list(members.values())


def _sum_tokens_used(events: Iterable[dict[str, Any]]) -> dict[str, float]:
    total = {
        "input": 0.0, "output": 0.0, "reasoning": 0.0,
        "cache_read": 0.0, "cache_write": 0.0,
        "context_input": 0.0,
    }
    for ev in events:
        if not isinstance(ev, dict) or ev.get("event") != "tokens_used":
            continue
        for key in ("input", "output", "reasoning", "cache_read", "cache_write"):
            total[key] += _num(ev.get(key))
        total["context_input"] = max(total["context_input"], _num(ev.get("context_input")))
    return total


_SOURCE_RANK = {"provider": 2, "rates": 1, "none": 0}


def _worse_source(have: str, got: str) -> str:
    if _SOURCE_RANK.get(have, 0) <= _SOURCE_RANK.get(got, 0):
        return have
    return got


def _limit_of(model: str, meta_of: Callable[[str], dict[str, Any]]) -> float | None:
    """The model's ``limit.context`` from the sidecar (None = unknown)."""
    try:
        from sweave.stats.pricing import strip_variant

        meta = meta_of(model)
        entry = meta.get(strip_variant(model)) if meta else None
        if not isinstance(entry, dict):
            return None
        limit = entry.get("limit")
        if not isinstance(limit, dict):
            return None
        ctx = limit.get("context")
        if isinstance(ctx, bool) or not isinstance(ctx, int | float):
            return None
        return float(ctx)
    except Exception:  # noqa: BLE001 — limits never fail the fold
        return None


def default_trace_reader(
    delegation_id: str, trace_dir: Any = None,
) -> list[dict[str, Any]]:
    """Full trace events for one delegation (the breakdown source).

    Lighter contract than ``read_trace`` (no materialised view): raw
    event dicts. Missing file / bad lines degrade to []. Never
    raises — breakdowns degrade to null, never 500.
    """
    import json as _json
    from pathlib import Path as _Path

    base = _Path(trace_dir) if trace_dir else _Path.home() / ".sweave" / "traces"
    path = base / f"{delegation_id}.jsonl"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            ev = _json.loads(raw)
        except ValueError:
            continue
        if isinstance(ev, dict):
            out.append(ev)
    return out


#: ``composed_prompt`` section keys in render order + their labels.
_COMPOSITION_SECTIONS: tuple[tuple[str, str], ...] = (
    ("memory_chars", "Memory"),
    ("whats_new_chars", "What's new"),
    ("synthesis_chars", "Synthesis"),
    ("transcript_ref_chars", "Transcript ref"),
    ("instructions_chars", "Instructions"),
    ("skills_chars", "Skills"),
    ("user_chars", "User message"),
)

#: ``composed_prompt`` dropped-count keys per section.
_COMPOSITION_DROPPED: tuple[tuple[str, str], ...] = (
    ("dropped_memory", "Memory"),
    ("dropped_whats_new", "What's new"),
    ("dropped_synthesis", "Synthesis"),
    ("dropped_instructions", "Instructions"),
    ("dropped_skills", "Skills"),
)


def _prompt_composition(
    ordered: list[Any],
    full_events_of: Callable[[str], list[dict[str, Any]]],
) -> dict[str, Any] | None:
    """Freshest chat turn's prompt makeup (None = no telemetry yet).

    ``ordered`` is members oldest-first; the latest chat-kind member
    carrying a ``composed_prompt`` event wins (one audit per turn —
    the freshest picture of what fills the prompt NOW). Unknown
    section keys pass through generically so newer composers never
    break the fold.
    """
    for rec in reversed(ordered):
        try:
            if str(getattr(rec, "kind", "") or "task") != "chat":
                continue
            dep_id = str(getattr(rec, "delegation_id", "") or "")
            if not dep_id:
                continue
            events = full_events_of(dep_id)
        except Exception:  # noqa: BLE001
            continue
        payload: dict[str, Any] | None = None
        for ev in events:
            try:
                if isinstance(ev, dict) and ev.get("event") == "composed_prompt":
                    payload = ev
            except Exception:  # noqa: BLE001
                continue
        if not isinstance(payload, dict):
            continue
        sections: list[dict[str, Any]] = []
        for key, label in _COMPOSITION_SECTIONS:
            try:
                chars = int(_num(payload.get(key)))
            except Exception:  # noqa: BLE001
                chars = 0
            sections.append({"key": key, "label": label, "chars": chars, "pct": None})
        # Forward-compatible: surface any extra ``*_chars`` keys the
        # composer added since this fold was written.
        known = {k for k, _ in _COMPOSITION_SECTIONS}
        for key in sorted(payload):
            if key.endswith("_chars") and key not in known and not key.startswith("dropped_"):
                try:
                    chars = int(_num(payload.get(key)))
                except Exception:  # noqa: BLE001
                    continue
                label = key[:-len("_chars")].replace("_", " ").capitalize()
                sections.append({"key": key, "label": label, "chars": chars, "pct": None})
        total = sum(s["chars"] for s in sections)
        for s in sections:
            s["pct"] = round(s["chars"] / total, 4) if total > 0 else 0.0
        dropped: dict[str, int] = {}
        for key, label in _COMPOSITION_DROPPED:
            try:
                n = int(_num(payload.get(key)))
            except Exception:  # noqa: BLE001
                n = 0
            if n > 0:
                dropped[label] = n
        return {
            "delegation_id": dep_id,
            "sections": sections,
            "total_chars": total,
            "dropped": dropped,
        }
    return None


def _output_chars(value: Any) -> int:
    """Best-effort output volume (chars) for one tool state."""
    if value is None:
        return 0
    if isinstance(value, str):
        return len(value)
    try:
        import json as _json

        return len(_json.dumps(value, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001
        try:
            return len(str(value))
        except Exception:  # noqa: BLE001
            return 0


def _tool_breakdown(
    members: list[Any],
    full_events_of: Callable[[str], list[dict[str, Any]]],
    *,
    top_n: int = 8,
) -> dict[str, Any]:
    """Tool-call share across member traces (the "tool %" answer).

    Per-callID latest-status-wins (the detail-view snapshot rule);
    output volume is the context proxy (results ride back into
    history). ``share`` = output_chars / total tool-output volume.
    Empty traces → zeros + [], never an error.
    """
    latest: dict[str, dict[str, Any]] = {}
    for rec in members:
        try:
            dep_id = str(getattr(rec, "delegation_id", "") or "")
            if not dep_id:
                continue
            events = full_events_of(dep_id)
        except Exception:  # noqa: BLE001
            continue
        for ev in events:
            try:
                if not isinstance(ev, dict):
                    continue
                if ev.get("event") not in (
                    "tool.started", "tool.updated", "tool.completed", "tool.failed",
                ):
                    continue
                call_id = ev.get("callID")
                if not call_id:
                    continue
                state = ev.get("state")
                state = dict(state) if isinstance(state, dict) else {}
                latest[str(call_id)] = {
                    "tool": ev.get("tool") or state.get("tool") or "(unknown)",
                    "status": state.get("status"),
                    "output": state.get("output"),
                    "error": state.get("error"),
                }
            except Exception:  # noqa: BLE001
                continue
    by_tool: dict[str, dict[str, Any]] = {}
    for snap in latest.values():
        try:
            name = str(snap.get("tool") or "(unknown)")
            cell = by_tool.setdefault(name, {"calls": 0, "errors": 0, "output_chars": 0})
            cell["calls"] += 1
            if str(snap.get("status") or "") in ("error", "failed", "aborted"):
                cell["errors"] += 1
            cell["output_chars"] += _output_chars(snap.get("output"))
        except Exception:  # noqa: BLE001
            continue
    total_out = sum(c["output_chars"] for c in by_tool.values())
    rows = [
        {
            "tool": name,
            "calls": int(c["calls"]),
            "errors": int(c["errors"]),
            "output_chars": int(c["output_chars"]),
            "share": round(c["output_chars"] / total_out, 4) if total_out > 0 else 0.0,
        }
        for name, c in by_tool.items()
    ]
    rows.sort(key=lambda r: (-r["output_chars"], -r["calls"], r["tool"]))
    kept, rest = rows[:top_n], rows[top_n:]
    if rest:
        kept.append({
            "tool": "other",
            "calls": sum(r["calls"] for r in rest),
            "errors": sum(r["errors"] for r in rest),
            "output_chars": sum(r["output_chars"] for r in rest),
            "share": round(sum(r["share"] for r in rest), 4),
        })
    return {
        "total_calls": sum(c["calls"] for c in by_tool.values()),
        "total_errors": sum(c["errors"] for c in by_tool.values()),
        "output_chars": total_out,
        "by_tool": kept,
    }


def build_session_usage(
    session_id: str,
    records: Iterable[Any],
    tokens_reader: Callable[[str], list[dict[str, Any]]] | None = None,
    *,
    meta_reader: Callable[[str], dict[str, Any]] | None = None,
    trace_reader: Callable[[str], list[dict[str, Any]]] | None = None,
    trace_dir: Any = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Fold one session's delegations + traces into the usage payload."""
    from sweave.stats.ledger import default_tokens_reader

    read = tokens_reader or default_tokens_reader

    def _full(delegation_id: str) -> list[dict[str, Any]]:
        if delegation_id in _full_cache:
            return _full_cache[delegation_id]
        out: list[dict[str, Any]] = []
        if trace_reader is not None:
            try:
                got = trace_reader(delegation_id)
            except Exception:  # noqa: BLE001
                got = []
            out = [e for e in got if isinstance(e, dict)] if isinstance(got, list) else []
        elif trace_dir is not None:
            try:
                out = default_trace_reader(delegation_id, trace_dir=trace_dir)
            except Exception:  # noqa: BLE001
                out = []
        _full_cache[delegation_id] = out
        return out

    _full_cache: dict[str, list[dict[str, Any]]] = {}

    def _meta(model: str) -> dict[str, Any]:
        if meta_reader is None:
            return {}
        try:
            got = meta_reader(model)
        except Exception:  # noqa: BLE001
            return {}
        return got if isinstance(got, dict) else {}

    members = _session_members(session_id, records)

    totals = {"input": 0.0, "output": 0.0, "reasoning": 0.0,
              "cache_read": 0.0, "cache_write": 0.0, "context_input": 0.0}
    estimated_cost = 0.0
    cost_source = "provider"
    unpriced_turns = 0
    chat_turns = 0
    per_model: dict[str, dict[str, Any]] = {}

    # Per-member peak (for per-model context peaks) + billed sums.
    member_peaks: list[tuple[Any, float]] = []
    for rec in members:
        try:
            kind = str(getattr(rec, "kind", "") or "task")
            model = str(getattr(rec, "model", "") or "unspecified")
            dep_id = str(getattr(rec, "delegation_id", "") or "")
            events = read(dep_id) if dep_id else []
        except Exception:  # noqa: BLE001
            continue
        toks = _sum_tokens_used(events)
        for key in ("input", "output", "reasoning", "cache_read", "cache_write"):
            totals[key] += toks[key]
        totals["context_input"] = max(totals["context_input"], toks["context_input"])
        member_peaks.append((rec, toks["context_input"]))
        if kind == "chat":
            chat_turns += 1
        cell = per_model.setdefault(model, {"turns": 0, "input": 0.0,
                                            "output": 0.0, "context_input": 0.0,
                                            "estimated_cost": 0.0,
                                            "unpriced_turns": 0})
        cell["turns"] += 1
        cell["input"] += toks["input"]
        cell["output"] += toks["output"]
        cell["context_input"] = max(cell["context_input"], toks["context_input"])
        # Price this member via the shared fold (never raises).
        try:
            from sweave.stats.pricing import price_for_events, strip_variant

            meta = _meta(model)
            entry = meta.get(strip_variant(model)) if meta else None
            price = price_for_events(events, model, entry)
        except Exception:  # noqa: BLE001
            price = {"estimated_cost": None, "source": "none"}
        if price.get("estimated_cost") is not None:
            estimated_cost += float(price["estimated_cost"])
            cell["estimated_cost"] += float(price["estimated_cost"])
        else:
            unpriced_turns += 1
            cell["unpriced_turns"] += 1
        cost_source = _worse_source(cost_source, str(price.get("source", "none")))

    # Per-model limits (track ALL the limits — user ruling).
    per_model_out: list[dict[str, Any]] = []
    for model in sorted(per_model):
        cell = per_model[model]
        limit = _limit_of(model, _meta)
        used = cell["context_input"]
        pct = (used / limit) if limit else None
        per_model_out.append({
            "model": model,
            "turns": int(cell["turns"]),
            "input": int(cell["input"]),
            "output": int(cell["output"]),
            "context_used": int(used),
            "context_limit": int(limit) if limit else None,
            "context_pct": round(pct, 4) if pct is not None else None,
            "estimated_cost": round(float(cell["estimated_cost"]), 6),
            "unpriced": bool(cell["unpriced_turns"] > 0),
        })

    # Headline context: most recent chat member, else most recent member.
    def _sort_key(rec: Any) -> float:
        ts = _created_of(rec)
        try:
            return ts.timestamp() if ts is not None else float("-inf")
        except Exception:  # noqa: BLE001
            return float("-inf")

    ordered = sorted(members, key=_sort_key)
    headline_model: str | None = None
    for rec in reversed(ordered):
        try:
            if str(getattr(rec, "kind", "") or "task") == "chat":
                headline_model = str(getattr(rec, "model", "") or "") or None
                break
        except Exception:  # noqa: BLE001
            continue
    if headline_model is None and ordered:
        try:
            headline_model = str(getattr(ordered[-1], "model", "") or "") or None
        except Exception:  # noqa: BLE001
            headline_model = None
    headline_limit = _limit_of(headline_model, _meta) if headline_model else None
    used = totals["context_input"]
    pct = (used / headline_limit) if headline_limit else None

    unpriced = unpriced_turns > 0
    # A session with NO priced turns and NO cost reads as unpriced
    # (never $0); a session with zero turns is unpriced too.
    if not members:
        unpriced = True
    price = {
        "estimated_cost": round(estimated_cost, 6) if not unpriced else round(estimated_cost, 6),
        "cost_source": cost_source if members else "none",
        "unpriced": unpriced,
        "free": bool(not unpriced and estimated_cost == 0 and (totals["input"] + totals["output"]) > 0),
    }

    context = {
        "used": int(used),
        "limit": int(headline_limit) if headline_limit else None,
        "model": headline_model,
        "pct": round(pct, 4) if pct is not None else None,
        "per_model": per_model_out,
    }

    # Extendible items: the chat header renders these generically.
    if headline_limit:
        ctx_display = f"{_compact(used)}/{_compact(headline_limit)}"
        ctx_hint = f"peak live context vs {headline_model} limit"
    elif used:
        ctx_display = _compact(used)
        ctx_hint = "peak live context (model limit unknown)"
    else:
        ctx_display = "—"
        ctx_hint = "no token telemetry yet"
    cost_display = _fmt_cost_display(
        None if unpriced and estimated_cost == 0 else estimated_cost,
        price["cost_source"], unpriced and estimated_cost == 0,
    )
    # Free-never-$0 tweak: provider-reported 0 with tokens is Free,
    # unpriced-with-0 stays "unpriced" (handled above).
    if not unpriced and estimated_cost == 0 and (totals["input"] + totals["output"]) > 0:
        cost_display = "Free"
    elif not unpriced and estimated_cost > 0:
        cost_display = f"${estimated_cost:.4f}"
    items: list[dict[str, Any]] = [
        {
            "key": "context",
            "label": "Context",
            "value": int(used),
            "display": ctx_display,
            "hint": ctx_hint,
            "tone": _context_tone(pct),
        },
        {
            "key": "cost",
            "label": "Cost",
            "value": round(estimated_cost, 6),
            "display": cost_display,
            "hint": ("provider-reported" if price["cost_source"] == "provider"
                     else "estimated from rates" if price["cost_source"] == "rates"
                     else "no rates for these models"),
            "tone": "default",
        },
        {
            "key": "turns",
            "label": "Turns",
            "value": len(members),
            "display": str(len(members)),
            "hint": f"{chat_turns} chat · {len(members) - chat_turns} task",
            "tone": "default",
        },
    ]

    return {
        "session_id": session_id,
        "turns": len(members),
        "chat_turns": chat_turns,
        "task_turns": len(members) - chat_turns,
        "tokens": {
            "input": int(totals["input"]),
            "output": int(totals["output"]),
            "reasoning": int(totals["reasoning"]),
            "cache_read": int(totals["cache_read"]),
            "cache_write": int(totals["cache_write"]),
            "context_input": int(totals["context_input"]),
        },
        "price": price,
        "context": context,
        "by_model": per_model_out,
        "prompt_composition": _prompt_composition(ordered, _full),
        "tools": _tool_breakdown(members, _full),
        "items": items,
        "generated_at": stamp(now or datetime.now()),
    }
