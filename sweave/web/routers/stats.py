"""Usage-ledger endpoint (``docs/USAGE_LEDGER_PLAN.md`` surface 2).

``GET /api/stats/summary`` projects Delegation records + trace
``tokens_used`` events into per-day / per-model / per-project /
per-agent / per-kind / per-status cells. Compute-on-read (the plan's
no-daemon rule); counts and shapes only, never prompt/response text.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, Query

from sweave.stats.ledger import build_summary
from sweave.web.deps import get_state
from sweave.web.state import AppState

router = APIRouter()


def _all_records(state: AppState) -> list:
    """Every Delegation record in every known per-project store."""
    stores = []
    if state.delegation_stores is not None:
        try:
            stores = state.delegation_stores.known_projects_stores()
        except Exception:  # noqa: BLE001 — degrade to empty, never 500
            stores = []
    records: list = []
    for store in stores:
        try:
            records.extend(store.list())
        except Exception:  # noqa: BLE001
            continue
    return records


def model_meta_reader(state: AppState) -> Callable[[str], dict]:
    """The pricing/limits reader every usage surface passes on: the
    whole models.meta.json sidecar via the config manager, {} when it
    is missing or fails. One owner for the three stats consumers (the
    summary, the watch and the session usage route)."""

    def _meta(_model: str) -> dict:
        try:
            cm = getattr(state, "config_manager", None)
            get_meta = getattr(cm, "get_model_meta", None) if cm else None
            whole = get_meta() if callable(get_meta) else {}
        except Exception:  # noqa: BLE001 — pricing inputs never fail a read
            return {}
        return whole if isinstance(whole, dict) else {}

    return _meta


@router.get("/api/stats/summary")
async def stats_summary(
    days: int = Query(default=30, ge=1, le=365),
    state: AppState = Depends(get_state),
) -> dict:
    """Usage summary over the trailing ``days`` (default 30, max 365).

    The projector never raises on bad rows/traces (degrades to
    zeros); unknown projects/traces simply contribute nothing. The
    pricing reader is passed here: without it every cost cell read
    "unpriced" (it was missing until 2026-11-26).
    """
    from sweave.stats.ledger import default_ledger_reader

    traces_dir = getattr(state, "traces_dir", None)
    return build_summary(
        _all_records(state),
        lambda did: default_ledger_reader(did, trace_dir=traces_dir),
        days=days,
        meta_reader=model_meta_reader(state),
    )


@router.get("/api/stats/watch")
async def stats_watch(
    session_id: str | None = Query(default=None),
    delegation_id: str | None = Query(default=None),
    state: AppState = Depends(get_state),
) -> dict:
    """Live run measurements (HARNESS_HARDENING_PLAN Step W).

    One chat session's delegation tree (``session_id``) or one
    delegation (``delegation_id``), folded from the traces by
    :func:`sweave.stats.run_watch.build_watch` while the turn still
    runs. Counts and shapes only (SECURITY_PLAN F1); ids are
    validated before they can reach a trace path (B1).
    """
    from fastapi import HTTPException

    from sweave.projects import project_manager as _pm
    from sweave.security import UnsafeIdentifier, require_strict_identifier
    from sweave.stats.run_watch import _ENDED, build_watch
    from sweave.stats.session_usage import default_trace_reader

    if not session_id and not delegation_id:
        raise HTTPException(400, "give session_id or delegation_id")
    try:
        if delegation_id:
            require_strict_identifier(delegation_id, field="delegation_id")
    except UnsafeIdentifier as e:
        raise HTTPException(400, str(e)) from e
    if session_id and _pm.get_session_meta(session_id) is None:
        raise HTTPException(404, f"Session '{session_id}' not found")

    records = _all_records(state)
    # The trace has no "answered" event; the escalation store knows
    # which question is still open. Only live rows can hold one.
    pending: dict[str, dict] = {}
    store = getattr(state, "escalation_store", None)
    if store is not None:
        for rec in records:
            if getattr(rec, "status", None) in _ENDED:
                continue
            did = getattr(rec, "delegation_id", None)
            try:
                got = await store.get(delegation_id=did)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(got, dict):
                pending[did] = got

    traces_dir = getattr(state, "traces_dir", None)

    return build_watch(
        records,
        session_id=session_id or None,
        delegation_id=delegation_id if not session_id else None,
        trace_reader=lambda did: default_trace_reader(did, trace_dir=traces_dir),
        meta_reader=model_meta_reader(state),
        pending_reader=pending.get,
    )
