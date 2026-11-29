"""Server wiring for the spend meter: resolve records, seed, subscribe.

Question: how does the meter learn which delegation an event belongs to
and what was spent before this process started? Owner of the records:
the per-project delegation stores (read here, never written); owner of
the events: the trace files (``TraceLog``), re-read once at start.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from sweave.spend.meter import METERED_EVENTS, DelegationFacts, SpendMeter


def facts_from_record(rec: Any) -> DelegationFacts:
    """A Delegation record's meter facts. A chat turn is its own chain
    root (``chain_root_id`` None); children carry the turn's id."""
    did = str(rec.delegation_id)
    model = str(getattr(rec, "model", "") or "")
    return DelegationFacts(
        delegation_id=did,
        chain_root_id=str(getattr(rec, "chain_root_id", None) or did),
        session_id=getattr(rec, "parent_session_id", None),
        model=model,
        provider=model.split("/", 1)[0] if "/" in model else "",
    )


def make_resolver(delegation_stores: Any) -> Callable[[str], DelegationFacts | None]:
    """Look a delegation id up across every loaded per-project store."""

    def _resolve(delegation_id: str) -> DelegationFacts | None:
        try:
            stores = delegation_stores.known_projects_stores()
        except Exception:  # noqa: BLE001
            return None
        for store in stores:
            try:
                rec = store.get(delegation_id)
            except Exception:  # noqa: BLE001
                continue
            if rec is not None:
                return facts_from_record(rec)
        return None

    return _resolve


def seed_since(cfg: Any, now: datetime) -> datetime:
    """The earliest moment any window can reach back to: the month start
    or a manual reset stamp, whichever is earlier."""
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    reset = cfg.global_.reset_at
    if reset is not None:
        reset = reset.replace(tzinfo=None) if reset.tzinfo else reset
        return min(month, reset)
    return month


def read_metered_events(
    traces_dir: Path, delegation_ids: Iterable[str], since: datetime
) -> Iterator[dict[str, Any]]:
    """The metered events of each trace modified at/after ``since``.
    Line-filtered (the reasoning stream is the bulk of a trace); never
    raises — an unreadable trace contributes nothing."""
    cutoff = since.timestamp() if since > datetime(1971, 1, 2) else 0.0
    needles = tuple(f'"{name}"' for name in METERED_EVENTS)
    for did in delegation_ids:
        path = Path(traces_dir) / f"{did}.jsonl"
        try:
            if path.stat().st_mtime < cutoff:
                continue
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for raw in text.splitlines():
            if not any(n in raw for n in needles):
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if isinstance(ev, dict) and ev.get("event") in METERED_EVENTS:
                ev.setdefault("delegation_id", did)
                yield ev


def build_spend_meter(
    *,
    delegation_stores: Any,
    config_manager: Any,
    traces_dir: Path,
    clock: Callable[[], datetime] = datetime.now,
) -> SpendMeter:
    """Build the meter, seed it from the traces, subscribe it to new
    trace records. The remover rides ``meter.detach`` (lifespan exit)."""
    from sweave.runtime.trace_log import add_trace_listener

    def _meta(_model: str) -> dict:
        try:
            whole = config_manager.get_model_meta()
        except Exception:  # noqa: BLE001
            return {}
        return whole if isinstance(whole, dict) else {}

    meter = SpendMeter(resolve=make_resolver(delegation_stores), meta_of=_meta, clock=clock)
    ids: list[str] = []
    try:
        for store in delegation_stores.known_projects_stores():
            ids.extend(str(r.delegation_id) for r in store.list())
    except Exception:  # noqa: BLE001
        pass
    meter.seed(read_metered_events(traces_dir, ids, seed_since(config_manager.get().spend, clock())))
    meter.detach = add_trace_listener(meter.observe)  # type: ignore[attr-defined]
    return meter


def _find_record(delegation_stores: Any, delegation_id: str) -> tuple[Any, Any]:
    try:
        stores = delegation_stores.known_projects_stores()
    except Exception:  # noqa: BLE001
        return None, None
    for store in stores:
        try:
            rec = store.get(delegation_id)
        except Exception:  # noqa: BLE001
            continue
        if rec is not None:
            return store, rec
    return None, None


def make_engine_session_lookup(delegation_stores: Any) -> Callable[[str], str | None]:
    """The engine session a delegation runs in (bound at bind time, so a
    live turn's record already carries it): ``ses_*`` opencode, ``eng_*``
    engine."""

    def _lookup(delegation_id: str) -> str | None:
        _, rec = _find_record(delegation_stores, delegation_id)
        return getattr(rec, "engine_session_id", None) if rec is not None else None

    return _lookup


def make_backstop_abort(delegation_stores: Any, chat_loop: Any) -> Callable[[str], Any]:
    """Kill one live turn's work (never its session) for the opencode
    backstop: a chat turn through the ChatLoop's own kill path (it knows
    the session's workspace), a task through the runtime with the
    record's worktree."""

    async def _abort(delegation_id: str) -> str:
        store, rec = _find_record(delegation_stores, delegation_id)
        if rec is None or chat_loop is None:
            return "no_live_turn"
        if getattr(rec, "kind", "task") == "chat" and getattr(rec, "parent_session_id", None):
            return await chat_loop._kill_parent_turn(rec.parent_session_id, delegation_id)
        wt = getattr(rec, "worktree_path", None)
        worktree = Path(wt) if wt else Path(getattr(store, "project_dir", "."))
        return await chat_loop.runtime.abort_live_turn(
            specialist_name=getattr(rec, "agent", None) or "orchestrator",
            worktree_path=worktree,
            engine_session_id=getattr(rec, "engine_session_id", None),
        )

    return _abort
