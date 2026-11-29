"""Spend limits: status, config, session and provider-detail routes.

Question: what do the Settings and session surfaces read and write?
Owners: ConfigManager (the global-only ``spend:`` section), the spend
meter (figures, a projection of the trace events), the spend gate
(halted / waiting), the Session record (meter visibility, arm,
override), the usage ledger (all-time provider spend). This router
only projects them. Keys never leave the server: the balance route
fetches with the stored key and returns numbers (SECURITY_PLAN).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from sweave.spend.billing import billing_type, effective_run_limit
from sweave.web.deps import get_state
from sweave.web.state import AppState

router = APIRouter()


# -- helpers ---------------------------------------------------------------


def _spend_cfg(state: AppState) -> Any:
    return state.config_manager.get().spend


def known_providers(state: AppState) -> set[str]:
    """Providers Sweave knows: the engine table and the model registry."""
    from sweave.credentials import ENGINE_PROVIDERS

    try:
        registry = set((state.config_manager.get_models().providers or {}).keys())
    except Exception:  # noqa: BLE001
        registry = set()
    return set(ENGINE_PROVIDERS) | registry


def _window(state: AppState, cfg: Any) -> dict[str, Any]:
    from sweave.spend.meter import window_start

    g = cfg.global_
    meter = getattr(state, "spend_meter", None)
    if meter is not None:
        w = meter.window_spend(cfg)
        spent, subscription, start = w.spent_usd, w.subscription_usd, w.window_start
    else:
        from datetime import datetime

        spent, subscription, start = 0.0, 0.0, window_start(cfg, datetime.now())
    gate = getattr(state, "spend_gate", None)
    halted = (
        gate.global_halted() if gate is not None
        else g.limit_usd is not None and spent >= g.limit_usd
    )
    return {
        "limit_usd": g.limit_usd,
        "period": g.period,
        "reset_at": g.reset_at.isoformat() if g.reset_at else None,
        "window_start": None if start.year < 1971 else start.isoformat(),
        "spent_usd": spent,
        "subscription_usd": subscription,
        "warn_at": g.warn_at,
        "halted": bool(halted),
    }


def _status(state: AppState) -> dict[str, Any]:
    cfg = _spend_cfg(state)
    return {
        "global": _window(state, cfg),
        "per_run_default_usd": cfg.per_run.limit_usd,
        "billing": {p: billing_type(p, cfg) for p in sorted(known_providers(state))},
    }


def _all_records(state: AppState) -> list[Any]:
    from sweave.web.routers.stats import _all_records as stats_records

    return stats_records(state)


def latest_chat_root(records: Iterable[Any], session_id: str) -> str | None:
    """The session's most recent chat turn (a chat turn is its own run root)."""
    best: tuple[str, str] | None = None
    for rec in records:
        if getattr(rec, "kind", None) != "chat":
            continue
        if getattr(rec, "parent_session_id", None) != session_id:
            continue
        stamp = str(getattr(rec, "created_at", "") or "")
        if best is None or stamp > best[0]:
            best = (stamp, str(rec.delegation_id))
    return best[1] if best else None


# -- spend -----------------------------------------------------------------


@router.get("/api/spend/status")
async def spend_status(state: AppState = Depends(get_state)) -> dict[str, Any]:
    return _status(state)


@router.put("/api/spend/config")
async def spend_config(
    payload: dict[str, Any] = Body(default={}), state: AppState = Depends(get_state)
) -> dict[str, Any]:
    """Set the global limit / period / warn threshold and the default
    per-run limit. Absent fields are kept; null clears a limit."""
    g = payload.get("global") or {}
    run = payload.get("per_run") or {}
    if not isinstance(g, dict) or not isinstance(run, dict):
        raise HTTPException(400, "global and per_run must be objects")
    kwargs: dict[str, Any] = {}
    for src, dst in (("limit_usd", "global_limit_usd"), ("period", "period"),
                     ("warn_at", "warn_at")):
        if src in g:
            kwargs[dst] = g[src]
    if "limit_usd" in run:
        kwargs["per_run_limit_usd"] = run["limit_usd"]
    try:
        state.config_manager.set_spend(**kwargs)
    except ValueError as e:
        raise HTTPException(400, f"invalid spend config: {e}") from e
    return _status(state)


@router.post("/api/spend/reset")
async def spend_reset(state: AppState = Depends(get_state)) -> dict[str, Any]:
    """Start a new window now (the manual period's Reset button)."""
    if _spend_cfg(state).global_.period != "manual":
        raise HTTPException(400, "reset applies only to the manual period")
    state.config_manager.reset_spend_window()
    return _status(state)


@router.put("/api/spend/billing/{provider}")
async def spend_billing(
    provider: str,
    payload: dict[str, Any] = Body(default={}),
    state: AppState = Depends(get_state),
) -> dict[str, Any]:
    if provider not in known_providers(state):
        raise HTTPException(404, f"unknown provider: {provider}")
    try:
        state.config_manager.set_billing(provider, payload.get("billing"))
    except ValueError as e:
        raise HTTPException(400, "billing must be pay_per_use or subscription") from e
    return _status(state)


@router.get("/api/spend/session/{session_id}")
async def spend_session(session_id: str, state: AppState = Depends(get_state)) -> dict[str, Any]:
    from sweave.projects import project_manager

    session = project_manager.get_session_meta(session_id)
    if session is None:
        raise HTTPException(404, f"unknown session: {session_id}")
    cfg = _spend_cfg(state)
    run = None
    root = latest_chat_root(_all_records(state), session_id)
    meter = getattr(state, "spend_meter", None)
    gate = getattr(state, "spend_gate", None)
    if root is not None:
        limit = (
            gate.run_limit_for(root, cfg) if gate is not None
            else effective_run_limit(session, cfg)
        )
        run = {
            "chain_root_id": root,
            "spent_usd": meter.run_spend(root, cfg).spent_usd if meter is not None else 0.0,
            "limit_usd": limit,
            "armed": limit is not None,
            "waiting": bool(gate.is_waiting(root)) if gate is not None else False,
        }
    return {
        "run": run,
        "global": _window(state, cfg),
        "meter_visible": bool(getattr(session, "spend_meter_visible", True)),
        "run_limit_armed": getattr(session, "run_limit_armed", None),
        "run_limit_override_usd": getattr(session, "run_limit_override_usd", None),
    }


# -- provider detail -------------------------------------------------------


def _model_rows(provider: str, models: list[str], meta: dict[str, Any]) -> list[dict[str, Any]]:
    ids = {f"{provider}/{m}" for m in models}
    ids |= {k for k, v in meta.items() if k.startswith(f"{provider}/") and isinstance(v, dict)}
    rows = []
    for mid in sorted(ids):
        entry = meta.get(mid) if isinstance(meta.get(mid), dict) else {}
        cost = entry.get("cost") if isinstance(entry.get("cost"), dict) else {}
        limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
        rows.append({
            "id": mid,
            "context": limit.get("context"),
            "max_output": limit.get("output"),
            "rates": {k: cost.get(k) for k in ("input", "output", "cache_read", "cache_write")},
            "variants": list(entry.get("variants") or []),
        })
    return rows


def _all_time_spend(state: AppState, provider: str) -> tuple[float, str]:
    from sweave.stats.ledger import build_summary, default_ledger_reader
    from sweave.web.routers.stats import model_meta_reader

    traces_dir = getattr(state, "traces_dir", None)
    summary = build_summary(
        _all_records(state),
        lambda did: default_ledger_reader(did, trace_dir=traces_dir),
        days=0,
        meta_reader=model_meta_reader(state),
    )
    return provider_all_time(summary, provider)


def provider_all_time(summary: dict[str, Any], provider: str) -> tuple[float, str]:
    """Sum a provider's rows of the ledger's ``by_model`` (a list of
    ``{model, estimated_cost, cost_source, ...}`` rows)."""
    total, source = 0.0, "provider"
    for row in summary.get("by_model") or []:
        if not isinstance(row, dict) or not str(row.get("model", "")).startswith(f"{provider}/"):
            continue
        total += float(row.get("estimated_cost") or 0.0)
        if row.get("cost_source") not in (None, "provider"):
            source = "rates"
    return round(total, 6), source


@router.get("/api/providers/{provider}")
async def provider_detail(provider: str, state: AppState = Depends(get_state)) -> dict[str, Any]:
    from sweave.config.schemas import SpendConfig
    from sweave.credentials import CredentialStore, credential_source

    if provider not in known_providers(state):
        raise HTTPException(404, f"unknown provider: {provider}")
    cfg = _spend_cfg(state)
    try:
        models = (state.config_manager.get_models().providers or {}).get(provider) or []
    except Exception:  # noqa: BLE001
        models = []
    try:
        meta = state.config_manager.get_model_meta() or {}
    except Exception:  # noqa: BLE001
        meta = {}
    via = credential_source(provider, CredentialStore())
    meter = getattr(state, "spend_meter", None)
    today = month = 0.0
    if meter is not None:
        for period in ("day", "month"):
            window_cfg = SpendConfig(**{"global": {"period": period}})
            got = meter.window_spend(window_cfg).by_provider.get(provider, 0.0)
            if period == "day":
                today = got
            else:
                month = got
    all_time, source = await asyncio.to_thread(_all_time_spend, state, provider)
    return {
        "id": provider,
        "connected": via is not None,
        "via": via,
        "billing": billing_type(provider, cfg),
        "models": _model_rows(provider, list(models) if isinstance(models, list) else [],
                              meta if isinstance(meta, dict) else {}),
        "spend": {"today": today, "month": month, "all_time": all_time, "source": source},
        # OpenCode's per-response billing_source / allowance does not reach
        # the trace today (plan Task 7 ruling): shown when it does.
        "last_allowance": None,
    }


@router.get("/api/providers/{provider}/balance")
async def provider_balance_route(
    provider: str, state: AppState = Depends(get_state)
) -> dict[str, Any]:
    from sweave.credentials import CredentialStore, resolve_key
    from sweave.spend.balances import provider_balance

    if provider not in known_providers(state):
        raise HTTPException(404, f"unknown provider: {provider}")
    key = resolve_key(provider, CredentialStore()) if provider == "openrouter" else None
    return await provider_balance(provider, key)
