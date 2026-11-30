"""Spend limits Task 3: the spend meter, a projection of trace events.

Question: how much pay-per-use money has been spent in the current
window, by a run, live — without a second spend store? Owner of the
facts: the trace events (``TraceLog.append`` is the one writer); the
meter is a named projection, and its agreement with the usage ledger
is asserted here (``test_meter_agrees_with_ledger``).
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from sweave.config.schemas import SpendConfig
from sweave.spend.meter import DelegationFacts, SpendMeter

RATES = {"cost": {"input": 2.0, "output": 10.0}}
META = {"anthropic/claude-x": RATES, "opencode-go/glm": RATES, "openrouter/q": RATES}


def _meter(facts: dict[str, DelegationFacts], now=datetime(2026, 11, 29, 16, 0)):
    return SpendMeter(
        resolve=facts.get,
        meta_of=lambda _m: META,
        clock=lambda: now,
    )


def _facts(did, model="anthropic/claude-x", root=None, session="s1"):
    return DelegationFacts(
        delegation_id=did, chain_root_id=root or did, session_id=session,
        model=model, provider=model.split("/", 1)[0],
    )


def _step(did, ts, inp, out=0, cost=0, basis="inclusive"):
    return {
        "event": "step.boundary", "delegation_id": did, "ts": ts, "reason": "tool",
        "cost": cost, "input_basis": basis,
        "tokens": {"input": inp, "output": out, "reasoning": 0, "cache": {"read": 0, "write": 0}},
    }


def _end(did, ts, inp, out=0, **kw):
    ev = {"event": "tokens_used", "delegation_id": did, "ts": ts, "input": inp, "output": out,
          "reasoning": 0, "cache_read": 0, "cache_write": 0}
    ev.update(kw)
    return ev


TS = "2026-11-29T15:00:00"
CFG_MANUAL = SpendConfig(**{"global": {"limit_usd": 10, "period": "manual"}})


def test_step_sum_then_end_event_replaces_it():
    m = _meter({"d1": _facts("d1")})
    m.observe(_step("d1", TS, 100_000))
    m.observe(_step("d1", TS, 100_000))
    assert m.window_spend(CFG_MANUAL).spent_usd == 0.4
    m.observe(_end("d1", TS, 500_000))
    assert m.window_spend(CFG_MANUAL).spent_usd == 1.0  # END wins, never both


def test_engine_placeholder_cost_zero_is_not_free():
    m = _meter({"d1": _facts("d1")})
    m.observe(_step("d1", TS, 1_000_000, cost=0))
    spend = m.run_spend("d1")
    assert spend.spent_usd == 2.0 and spend.unpriced is False


def test_subscription_spend_excluded_from_window():
    m = _meter({"d1": _facts("d1", model="opencode-go/glm")})
    m.observe(_end("d1", TS, 1_000_000))
    w = m.window_spend(CFG_MANUAL)
    assert w.spent_usd == 0.0
    assert w.subscription_usd == 2.0


def test_by_provider_breakdown():
    m = _meter({"a": _facts("a"), "b": _facts("b", model="openrouter/q")})
    m.observe(_end("a", TS, 1_000_000))
    m.observe(_end("b", TS, 500_000))
    assert m.window_spend(CFG_MANUAL).by_provider == {"anthropic": 2.0, "openrouter": 1.0}


def test_manual_reset_same_day():
    m = _meter({"d1": _facts("d1"), "d2": _facts("d2")})
    m.observe(_end("d1", "2026-11-29T13:00:00", 1_000_000))
    m.observe(_end("d2", "2026-11-29T15:00:00", 500_000))
    cfg = SpendConfig(**{"global": {"period": "manual", "reset_at": "2026-11-29T14:00:00"}})
    w = m.window_spend(cfg)
    assert w.spent_usd == 1.0
    assert w.window_start == datetime(2026, 11, 29, 14, 0)


def test_day_and_month_windows():
    m = _meter({"d1": _facts("d1"), "d2": _facts("d2")})
    m.observe(_end("d1", "2026-11-28T23:00:00", 1_000_000))
    m.observe(_end("d2", "2026-11-29T01:00:00", 500_000))
    day = SpendConfig(**{"global": {"period": "day"}})
    month = SpendConfig(**{"global": {"period": "month"}})
    assert m.window_spend(day).spent_usd == 1.0
    assert m.window_spend(month).spent_usd == 3.0
    assert m.window_spend(month).window_start == datetime(2026, 11, 1)


def test_straddling_delegation_counts_only_in_window_events():
    m = _meter({"d1": _facts("d1")})
    m.observe(_step("d1", "2026-11-28T23:59:00", 1_000_000))
    m.observe(_step("d1", "2026-11-29T00:01:00", 500_000))
    assert m.window_spend(SpendConfig(**{"global": {"period": "day"}})).spent_usd == 1.0


def test_run_spend_sums_the_chain():
    m = _meter({"root": _facts("root"), "kid": _facts("kid", root="root")})
    m.observe(_end("root", TS, 1_000_000))
    m.observe(_step("kid", TS, 500_000))
    assert m.run_spend("root").spent_usd == 3.0


def test_reseed_matches_live():
    facts = {"a": _facts("a"), "b": _facts("b", model="openrouter/q")}
    events = [
        _step("a", TS, 100_000), _end("a", TS, 300_000),
        _step("b", "2026-11-29T15:30:00", 200_000),
    ]
    live = _meter(facts)
    for ev in events:
        live.observe(ev)
    fresh = _meter(facts)
    fresh.seed(events)
    assert fresh.window_spend(CFG_MANUAL) == live.window_spend(CFG_MANUAL)
    assert fresh.run_spend("a") == live.run_spend("a")


def test_meter_agrees_with_ledger():
    """The A3 agreement: the meter and the usage ledger fold the same
    traces to the same total (manual period, no reset = all time)."""
    from sweave.stats.ledger import build_summary

    facts = {
        "a": _facts("a"),
        "b": _facts("b", model="opencode-go/glm"),
        "c": _facts("c", model="openrouter/q"),
    }
    traces = {
        "a": [_step("a", TS, 100_000), _end("a", TS, 400_000, 20_000)],
        "b": [_end("b", TS, 1_000_000, cost=0.5, input_basis="exclusive")],
        "c": [_step("c", TS, 300_000, 1_000), _step("c", TS, 200_000)],  # no END
    }
    m = _meter(facts)
    m.seed([ev for evs in traces.values() for ev in evs])
    records = [
        SimpleNamespace(delegation_id=k, model=f.model, agent="x", status="done", kind="task",
                        project_name="p", error=None, created_at=datetime(2026, 11, 29, 15),
                        completed_at=None)
        for k, f in facts.items()
    ]
    ledger = build_summary(records, tokens_reader=traces.get, meta_reader=lambda _m: META, days=0)
    w = m.window_spend(CFG_MANUAL)
    assert round(w.spent_usd + w.subscription_usd, 6) == ledger["totals"]["estimated_cost"]


def test_unpriced_model_reported():
    m = _meter({"d1": _facts("d1", model="anthropic/no-rates")})
    m.observe(_end("d1", TS, 1_000))
    assert m.run_spend("d1").unpriced is True
    assert m.unpriced_models("d1") == ["anthropic/no-rates"]
    assert m.window_spend(CFG_MANUAL).spent_usd == 0.0


def test_provider_cost_wins_and_counts():
    m = _meter({"d1": _facts("d1", model="openrouter/q")})
    m.observe(_end("d1", TS, 1_000_000, cost=0.25, input_basis="exclusive"))
    assert m.run_spend("d1").spent_usd == 0.25


def test_unknown_delegation_ignored_and_model_used_fills_a_blank_model():
    facts = {"d1": DelegationFacts("d1", "d1", "s1", "", "")}
    m = _meter(facts)
    m.observe(_end("ghost", TS, 1_000_000))
    m.observe({"event": "model_used", "delegation_id": "d1", "ts": TS,
               "model_wire": "anthropic/claude-x"})
    m.observe(_end("d1", TS, 1_000_000))
    assert m.window_spend(CFG_MANUAL).spent_usd == 2.0


def test_trace_listener_called_and_isolated(tmp_path):
    from sweave.runtime.trace_log import TraceLog, add_trace_listener

    seen: list[dict] = []

    def boom(_rec):
        raise RuntimeError("listener bug")

    remove_boom = add_trace_listener(boom)
    remove_seen = add_trace_listener(seen.append)
    try:
        TraceLog("d1", base_dir=tmp_path).append("tokens_used", {"input": 5})
    finally:
        remove_boom()
        remove_seen()
    # The first append also carries the v19 build_stamp event before the
    # caller's event — this test is about listener isolation, so look at
    # the metered event only.
    tokens = [r for r in seen if r["event"] == "tokens_used"]
    assert tokens and tokens[0]["delegation_id"] == "d1"
    assert (tmp_path / "d1.jsonl").exists()
    TraceLog("d1", base_dir=tmp_path).append("tokens_used", {"input": 6})
    assert len(seen) == 2  # removed listeners stay removed


def test_build_spend_meter_seeds_from_traces_and_listens(tmp_path):
    """Restart mid-month (Review Focus 3): a fresh meter re-reads the
    traces and lands on the same window total; later trace writes reach it."""
    import json as _json

    from sweave.runtime.trace_log import TraceLog
    from sweave.spend.wiring import build_spend_meter

    rec = SimpleNamespace(delegation_id="d1", chain_root_id=None, parent_session_id="s1",
                          model="anthropic/claude-x")

    class Store:
        def list(self):
            return [rec]

        def get(self, did):
            return rec if did == "d1" else None

    class Stores:
        def known_projects_stores(self):
            return [Store()]

    class CM:
        def get(self):
            return SimpleNamespace(spend=CFG_MANUAL)

        def get_model_meta(self):
            return META

    traces = tmp_path / "traces"
    traces.mkdir()
    lines = [_end("d1", TS, 1_000_000), {"event": "reasoning", "text": "x"}]
    (traces / "d1.jsonl").write_text("\n".join(_json.dumps(x) for x in lines) + "\n")
    meter = build_spend_meter(delegation_stores=Stores(), config_manager=CM(),
                              traces_dir=traces, clock=lambda: datetime(2026, 11, 29, 16))
    try:
        assert meter.window_spend(CFG_MANUAL).spent_usd == 2.0
        TraceLog("d1", base_dir=traces).append(
            "tokens_used", {"input": 500_000, "output": 0, "input_basis": "inclusive"})
        assert meter.window_spend(CFG_MANUAL).spent_usd == 3.0
    finally:
        meter.detach()


def test_server_lifespan_builds_the_meter(tmp_path, monkeypatch):
    from pathlib import Path as PathCls

    from fastapi.testclient import TestClient

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("SWEAVE_MOCK_OPENCODE", "1")
    from sweave.web.server import app

    with TestClient(app):
        meter = app.state.app_state.spend_meter
        assert isinstance(meter, SpendMeter)
