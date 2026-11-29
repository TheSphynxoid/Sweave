"""Usage-ledger projector + endpoint (``docs/USAGE_LEDGER_PLAN.md``).

* ``sweave.stats.ledger.build_summary`` is a pure fold over Delegation
  records + trace ``tokens_used`` events (derive, don't instrument:
  no new writes, no text collection).
* ``GET /api/stats/summary`` serves it (compute on read).
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest


def _rec(**kw):
    base = {
        "delegation_id": "d1",
        "agent": "backend",
        "model": "opencode/test-model",
        "status": "done",
        "kind": "task",
        "project_name": "demo",
        "error": None,
        "created_at": datetime(2026, 9, 14, 10, 0, 0),
        "completed_at": datetime(2026, 9, 14, 10, 5, 0),
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _tokens(**kw):
    ev = {
        "event": "tokens_used",
        "input": 0, "output": 0, "reasoning": 0,
        "cache_read": 0, "cache_write": 0, "cost": 0,
    }
    ev.update(kw)
    return ev


def test_tokens_summed_per_delegation_missing_trace_is_zero():
    from sweave.stats.ledger import build_summary

    out = build_summary(
        [_rec(delegation_id="a"), _rec(delegation_id="b", status="failed",
                                       error="[chat error: max_steps: nope]")],
        tokens_reader=lambda dep_id: (
            [_tokens(input=100, output=10, cache_read=40), _tokens(input=50)]
            if dep_id == "a" else []
        ),
        days=0,
    )
    assert out["totals"]["turns"] == 2
    assert out["totals"]["input"] == 150
    assert out["totals"]["output"] == 10
    assert out["totals"]["cache_read"] == 40
    assert out["totals"]["failed"] == 1
    assert out["by_status"] == {"done": 1, "failed": 1}
    assert out["by_error"] == [{"error": "max_steps", "count": 1}]


def test_context_input_is_peak_not_sum():
    """Billed ``input`` sums across turns; ``context_input`` maxes.

    Per-step prompts re-bill full history (steps×context), so the
    ledger keeps the billed sum on ``input`` and the peak live
    context on ``context_input`` (the fire-risk size). Pre-split
    traces without the field contribute 0 — never invented.
    """
    from sweave.stats.ledger import build_summary

    out = build_summary(
        [_rec(delegation_id="a"), _rec(delegation_id="b")],
        tokens_reader=lambda dep_id: (
            [_tokens(input=100, context_input=100),
             _tokens(input=120, context_input=120)]
            if dep_id == "a"
            else [_tokens(input=50)]  # pre-split anchor: no peak recorded
        ),
        days=0,
    )
    assert out["totals"]["input"] == 270
    assert out["totals"]["context_input"] == 120
    assert out["by_agent"][0]["context_input"] == 120


def test_error_classes():
    from sweave.stats.ledger import error_class

    assert error_class("[chat error: max_steps: max loop iterations (50) exceeded]") == "max_steps"
    assert error_class("[chat error: TypeError: boom]") == "TypeError"
    assert error_class("some plain failure") == "unspecified"
    assert error_class("") is None
    assert error_class(None) is None
    assert error_class(42) is None


def test_day_window_and_dateless_records():
    from sweave.stats.ledger import build_summary

    now = datetime(2026, 9, 14, 12, 0, 0)
    recs = [
        _rec(delegation_id="today"),
        _rec(delegation_id="old", created_at=datetime(2026, 8, 1, 0, 0, 0),
             completed_at=datetime(2026, 8, 1, 0, 1, 0)),
        _rec(delegation_id="nodate", created_at=None, completed_at=None),
    ]
    out = build_summary(recs, tokens_reader=lambda _d: [], days=30, now=now)
    assert out["totals"]["turns"] == 2  # old excluded, dateless in totals
    assert [r["day"] for r in out["by_day"]] == ["2026-09-14"]
    assert out["by_day"][0]["turns"] == 1


def test_wall_seconds_completed_only():
    from sweave.stats.ledger import build_summary

    out = build_summary(
        [_rec(delegation_id="a"),  # 300s
         _rec(delegation_id="b", status="running", completed_at=None)],
        tokens_reader=lambda _d: [],
        days=0,
    )
    assert out["totals"]["wall_seconds"] == 300.0
    assert out["totals"]["completed_turns"] == 1
    assert out["totals"]["turns"] == 2


def test_generated_at_carries_its_utc_offset():
    """A naive stamp is parsed as the browser's local time, so a UI in
    another zone mislabelled a fresh summary as an hour old."""
    from sweave.stats.ledger import build_summary

    out = build_summary([], tokens_reader=lambda _d: [], days=0)
    stamp = datetime.fromisoformat(out["generated_at"])
    assert stamp.tzinfo is not None
    assert abs((datetime.now().astimezone() - stamp).total_seconds()) < 60


def test_never_raises_on_garbage():
    from sweave.stats.ledger import build_summary

    out = build_summary(
        [SimpleNamespace(), {"not": "a record"}, None],
        tokens_reader=lambda _d: (_ for _ in ()).throw(RuntimeError("boom")),
        days=0,
    )
    assert out["totals"]["turns"] == 3


def test_default_reader_scans_only_tokens_used(tmp_path: Path):
    from sweave.stats.ledger import default_tokens_reader

    trace = tmp_path / "dx.jsonl"
    trace.write_text(
        '{"event": "tool.started", "callID": "c1"}\n'
        'not json\n'
        '{"event": "tokens_used", "input": 7, "output": 3}\n',
        encoding="utf-8",
    )
    assert default_tokens_reader("dx", trace_dir=tmp_path) == [
        {"event": "tokens_used", "input": 7, "output": 3}
    ]
    assert default_tokens_reader("missing", trace_dir=tmp_path) == []


def _step(inp, out=0, reasoning=0, cache_read=0, **extra):
    ev = {
        "event": "step.boundary", "reason": "tool", "cost": 0,
        "tokens": {"input": inp, "output": out, "reasoning": reasoning,
                   "cache": {"read": cache_read, "write": 0}},
    }
    ev.update(extra)
    return ev


def test_turn_without_end_tokens_counts_its_steps():
    """A turn that died before its END tokens_used (a provider 429, a
    crash) was billed for every step it took: the per-step tokens count
    instead of zero. A trip boundary (``handoff``) carries the turn's
    totals, not a step, and is not added again."""
    from sweave.stats.ledger import build_summary

    events = [
        _step(100, out=5, reasoning=2, cache_read=90),
        _step(200, out=7, cache_read=180),
        _step(300, handoff={"reason": "max_steps"}),
        _step(50, reason="compaction", compaction={"coveredMessages": 4}),
    ]
    out = build_summary(
        [_rec(status="failed", error="[chat error: provider_error: 429]")],
        tokens_reader=lambda _d: events,
        meta_reader=lambda _m: {"opencode/test-model": {"cost": {"input": 1.0, "output": 1.0}}},
        days=0,
    )
    t = out["totals"]
    assert t["input"] == 350  # 100 + 200 + the compaction summary call's 50
    assert t["output"] == 12
    assert t["cache_read"] == 270
    assert t["context_input"] == 200
    # Priced from rates: a per-step ``cost: 0`` is not a provider price.
    assert t["cost_source"] == "rates"
    assert t["unpriced"] is False


def test_end_tokens_win_over_steps():
    """When the END tokens_used exists it is the turn's total; the step
    boundaries are not added on top."""
    from sweave.stats.ledger import build_summary

    out = build_summary(
        [_rec()],
        tokens_reader=lambda _d: [_step(100), _step(200), _tokens(input=300, output=9)],
        days=0,
    )
    assert out["totals"]["input"] == 300
    assert out["totals"]["output"] == 9


def test_activity_counters_roll_up_per_cell():
    """Steps, tool calls (and failures), bash, compactions and
    permission asks come from run_watch.fold_run and roll up into every
    cell; by_tool counts calls per tool across the window."""
    from sweave.stats.ledger import build_summary

    def started(tool, cid, command=None):
        state = {"input": {"command": command}} if command else {"input": {}}
        return {"event": "tool.started", "tool": tool, "callID": cid, "state": state}

    traces = {
        "a": [
            started("read", "1"), {"event": "tool.completed", "tool": "read", "callID": "1"},
            started("bash", "2", "pytest -q"),
            {"event": "tool.failed", "tool": "bash", "callID": "2"},
            _step(10), _step(20),
            _step(5, reason="compaction", compaction={"coveredMessages": 3}),
            {"event": "permission.asked", "permission": "external_directory"},
        ],
        "b": [started("read", "1"), _step(10)],
    }
    out = build_summary(
        [_rec(delegation_id="a", agent="backend"), _rec(delegation_id="b", agent="reviewer")],
        tokens_reader=lambda d: traces[d],
        days=0,
    )
    t = out["totals"]
    assert (t["steps"], t["tool_calls"], t["tool_failures"]) == (3, 3, 1)
    assert (t["bash_calls"], t["bash_failures"]) == (1, 1)
    assert (t["compactions"], t["permission_asks"]) == (1, 1)
    assert out["by_tool"] == [{"tool": "read", "calls": 2}, {"tool": "bash", "calls": 1}]
    by_agent = {row["agent"]: row for row in out["by_agent"]}
    assert by_agent["backend"]["steps"] == 2
    assert by_agent["reviewer"]["tool_calls"] == 1
    # Wall time is per cell now, not only in the totals.
    assert by_agent["backend"]["wall_seconds"] == 300
    assert by_agent["backend"]["completed_turns"] == 1


def test_record_without_model_uses_the_traced_model():
    """A record with no model (the review backstop's reviewer, run 2)
    counts and prices as the model its trace says ran, not as
    "unspecified" and unpriced."""
    from sweave.stats.ledger import build_summary

    out = build_summary(
        [_rec(model=None)],
        tokens_reader=lambda _d: [
            {"event": "model_used", "model_wire": "prov/m"},
            # No cost key: a numeric cost (even 0) is a provider price.
            {"event": "tokens_used", "input": 1_000_000, "output": 0},
        ],
        meta_reader=lambda _m: {"prov/m": {"cost": {"input": 2.0, "output": 1.0}}},
        days=0,
    )
    assert [row["model"] for row in out["by_model"]] == ["prov/m"]
    assert out["totals"]["estimated_cost"] == 2.0
    assert out["totals"]["unpriced"] is False


def test_ledger_reader_skips_the_reasoning_stream(tmp_path: Path):
    """The default reader keeps every event the fold reads and drops
    the reasoning deltas, the bulk of a long run's trace."""
    from sweave.stats.ledger import default_ledger_reader

    (tmp_path / "dr.jsonl").write_text(
        '{"event": "reasoning", "text": "thinking"}\n'
        '{"event": "tool.started", "tool": "read", "callID": "c1"}\n'
        'not json\n'
        '{"event": "tokens_used", "input": 7}\n',
        encoding="utf-8",
    )
    got = default_ledger_reader("dr", trace_dir=tmp_path)
    assert [e["event"] for e in got] == ["tool.started", "tokens_used"]
    assert default_ledger_reader("missing", trace_dir=tmp_path) == []


# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch, tmp_path) -> object:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    from sweave.web import state as state_mod

    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_agents(cls, config_manager):  # type: ignore[no-untyped-def]
        state = original_build.__func__(cls, config_manager)  # type: ignore[attr-defined]
        state.dynamic_agents_path = tmp_path / "agents.yaml"
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_agents)

    from fastapi.testclient import TestClient

    from sweave.web.server import app

    with TestClient(app) as c:
        yield c


def _add_record(app_state, project_dir: Path, **kw):
    """Persist one Delegation record + optional trace into a project."""
    import asyncio

    from sweave.runtime.delegation_store import Delegation
    from sweave.runtime.trace_log import TraceLog

    rec = Delegation(
        agent=kw.get("agent", "backend"),
        model=kw.get("model", "opencode/m"),
        task="do it",
        project_name=kw.get("project_name", "stats-proj"),
        kind=kw.get("kind", "task"),
        status=kw.get("status", "done"),
        error=kw.get("error"),
    )
    store = asyncio.run(app_state.delegation_stores.for_project(project_dir))
    asyncio.run(store.add(rec))
    toks = kw.get("tokens")
    if toks:
        trace = TraceLog(rec.delegation_id)
        trace.append("tokens_used", dict(toks))
        trace.close()
    return rec


def test_stats_summary_endpoint_empty(client, tmp_path: Path):
    _ = tmp_path
    r = client.get("/api/stats/summary")
    assert r.status_code == 200, r.text
    body = r.json()
    for key in ("totals", "by_day", "by_model", "by_project",
                "by_agent", "by_kind", "by_status", "by_error"):
        assert key in body, key


def test_stats_summary_endpoint_with_records(client, tmp_path: Path):
    import tempfile

    from sweave.web.server import app

    proj_dir = Path(tempfile.mkdtemp())
    r = client.post("/api/projects", json={"name": "stats-proj", "path": str(proj_dir)})
    assert r.status_code == 200, r.text
    state = app.state.app_state
    _add_record(state, proj_dir, agent="backend",
                tokens={"input": 100, "output": 20, "cache_read": 30})
    _add_record(state, proj_dir, agent="reviewer", status="failed",
                error="[chat error: max_steps: exceeded]",
                tokens={"input": 50, "output": 5})

    r = client.get("/api/stats/summary", params={"days": 30})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["totals"]["turns"] == 2
    assert body["totals"]["input"] == 150
    assert body["totals"]["cache_read"] == 30
    assert body["totals"]["failed"] == 1
    assert body["by_error"] == [{"error": "max_steps", "count": 1}]
    assert {row["agent"] for row in body["by_agent"]} == {"backend", "reviewer"}

    r = client.get("/api/stats/summary", params={"days": 0})
    assert r.status_code == 422


def test_step_fallback_keeps_a_shared_input_basis():
    """A turn with no END event is priced from its steps; the steps'
    common input_basis rides the synthesized event so cache legs price
    at cache rates (spend limits Task 3)."""
    from sweave.stats.ledger import _turn_tokens

    step = {"event": "step.boundary", "input_basis": "inclusive",
            "tokens": {"input": 10, "output": 1, "cache": {"read": 4, "write": 0}}}
    _totals, priced = _turn_tokens([step, dict(step)])
    assert priced[0]["input_basis"] == "inclusive"
    mixed = dict(step, input_basis="exclusive")
    _totals, priced = _turn_tokens([step, mixed])
    assert "input_basis" not in priced[0]
