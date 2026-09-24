"""Session usage projector + endpoint (chat detail header).

* ``sweave.stats.session_usage.build_session_usage`` is a pure fold
  over Delegation records + trace ``tokens_used`` events, scoped to
  one session (direct ``parent_session_id`` + transitive
  ``parent_task_id`` children — MCP defer children carry no session
  id).
* ``GET /api/sessions/{id}/usage`` serves it (compute on read).
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace


def _rec(**kw):
    base = {
        "delegation_id": "d1",
        "agent": "orchestrator",
        "model": "prov/m",
        "status": "done",
        "kind": "chat",
        "project_name": "demo",
        "parent_session_id": "sess-1",
        "parent_task_id": None,
        "error": None,
        "created_at": datetime(2026, 9, 20, 10, 0, 0),
        "completed_at": datetime(2026, 9, 20, 10, 5, 0),
    }
    base.update(kw)
    return SimpleNamespace(**base)


def _tokens(**kw):
    ev = {
        "event": "tokens_used",
        "input": 0, "output": 0, "reasoning": 0,
        "cache_read": 0, "cache_write": 0,
    }
    ev.update(kw)
    return ev


META = {
    "prov/m": {
        "cost": {"input": 1.0, "output": 4.0},
        "limit": {"context": 1_000_000, "output": 8000},
    },
    "prov/other": {
        "cost": {"input": 2.0, "output": 2.0},
        "limit": {"context": 200_000, "output": 8000},
    },
}


def test_membership_direct_plus_transitive():
    from sweave.stats.session_usage import build_session_usage

    chat = _rec(delegation_id="chat-1")
    # MCP defer child: NO session id, only the parent link.
    child = _rec(delegation_id="task-1", kind="task", agent="backend",
                 parent_session_id=None, parent_task_id="chat-1")
    grandchild = _rec(delegation_id="task-2", kind="task", agent="frontend",
                      parent_session_id=None, parent_task_id="task-1")
    other = _rec(delegation_id="other-1", parent_session_id="sess-OTHER")
    out = build_session_usage(
        "sess-1", [chat, child, grandchild, other],
        tokens_reader=lambda _d: [],
    )
    assert out["session_id"] == "sess-1"
    assert out["turns"] == 3
    assert out["chat_turns"] == 1
    assert out["task_turns"] == 2


def test_tokens_summed_context_peak():
    from sweave.stats.session_usage import build_session_usage

    a = _rec(delegation_id="a")
    b = _rec(delegation_id="b", kind="task", agent="backend")
    out = build_session_usage(
        "sess-1", [a, b],
        tokens_reader=lambda dep_id: (
            [_tokens(input=100, output=10, context_input=245_000),
             _tokens(input=120, context_input=100_000)]
            if dep_id == "a"
            else [_tokens(input=50, context_input=10_000)]
        ),
    )
    assert out["tokens"]["input"] == 270
    assert out["tokens"]["output"] == 10
    assert out["tokens"]["context_input"] == 245_000
    assert out["context"]["used"] == 245_000


def test_price_via_rates_and_provider_wins():
    from sweave.stats.session_usage import build_session_usage

    a = _rec(delegation_id="a")
    out = build_session_usage(
        "sess-1", [a],
        tokens_reader=lambda _d: [_tokens(input=1_000_000, output=500_000)],
        meta_reader=lambda _m: META,
    )
    assert out["price"]["estimated_cost"] == 3.0
    assert out["price"]["cost_source"] == "rates"
    assert out["price"]["unpriced"] is False

    out2 = build_session_usage(
        "sess-1", [a],
        tokens_reader=lambda _d: [_tokens(input=10, output=5, cost=0)],
        meta_reader=lambda _m: META,
    )
    assert out2["price"]["cost_source"] == "provider"
    assert out2["price"]["free"] is True


def test_unpriced_never_zero():
    from sweave.stats.session_usage import build_session_usage

    a = _rec(delegation_id="a", model="unknown/m")
    out = build_session_usage(
        "sess-1", [a],
        tokens_reader=lambda _d: [_tokens(input=10, output=5)],
        meta_reader=lambda _m: META,
    )
    assert out["price"]["unpriced"] is True
    assert out["price"]["cost_source"] == "none"
    cost_item = next(i for i in out["items"] if i["key"] == "cost")
    assert cost_item["display"] == "unpriced"


def test_all_limits_tracked_headline_is_latest_chat():
    from sweave.stats.session_usage import build_session_usage

    old = _rec(delegation_id="old", model="prov/other",
               created_at=datetime(2026, 9, 20, 9, 0, 0))
    new = _rec(delegation_id="new", model="prov/m",
               created_at=datetime(2026, 9, 20, 11, 0, 0))
    out = build_session_usage(
        "sess-1", [old, new],
        tokens_reader=lambda dep_id: (
            [_tokens(input=10, context_input=100_000)]
            if dep_id == "old"
            else [_tokens(input=10, context_input=245_000)]
        ),
        meta_reader=lambda _m: META,
    )
    # Headline: most recent chat model (prov/m → 1M).
    assert out["context"]["model"] == "prov/m"
    assert out["context"]["limit"] == 1_000_000
    assert out["context"]["used"] == 245_000
    # But ALL limits stay visible per model.
    by_model = {r["model"]: r for r in out["context"]["per_model"]}
    assert by_model["prov/m"]["context_limit"] == 1_000_000
    assert by_model["prov/other"]["context_limit"] == 200_000
    assert by_model["prov/other"]["context_used"] == 100_000
    ctx_item = next(i for i in out["items"] if i["key"] == "context")
    assert ctx_item["display"] == "245K/1.0M"


def test_items_extendible_shape():
    from sweave.stats.session_usage import build_session_usage

    out = build_session_usage("sess-1", [], tokens_reader=lambda _d: [])
    assert out["turns"] == 0
    assert out["price"]["unpriced"] is True
    keys = [i["key"] for i in out["items"]]
    assert keys == ["context", "cost", "turns"]
    for item in out["items"]:
        assert set(item) >= {"key", "label", "value", "display"}
        assert item.get("tone", "default") in ("default", "warning", "critical")


def test_context_tone_thresholds():
    from sweave.stats.session_usage import build_session_usage

    rec = _rec(delegation_id="a")
    # 850K / 1M → warning.
    out = build_session_usage(
        "sess-1", [rec],
        tokens_reader=lambda _d: [_tokens(input=10, context_input=850_000)],
        meta_reader=lambda _m: META,
    )
    assert next(i for i in out["items"] if i["key"] == "context")["tone"] == "warning"
    # 960K / 1M → critical.
    out2 = build_session_usage(
        "sess-1", [rec],
        tokens_reader=lambda _d: [_tokens(input=10, context_input=960_000)],
        meta_reader=lambda _m: META,
    )
    assert next(i for i in out2["items"] if i["key"] == "context")["tone"] == "critical"


def test_usage_endpoint_empty_session_and_404():
    from fastapi.testclient import TestClient

    from sweave.web.server import app

    with TestClient(app) as c:
        r = c.get("/api/sessions/does-not-exist/usage")
        assert r.status_code == 404, r.text
        # A real session with no turns degrades to zeros (never 500).
        sessions = c.get("/api/sessions").json().get("sessions", [])
        if not sessions:
            import tempfile
            from pathlib import Path

            proj_dir = Path(tempfile.mkdtemp())
            pr = c.post("/api/projects", json={"name": "usage-proj", "path": str(proj_dir)})
            assert pr.status_code == 200, pr.text
            sr = c.post("/api/sessions", json={"name": "usage-sess", "project_name": "usage-proj"})
            assert sr.status_code == 200, sr.text
            sid = sr.json()["session"]["id"]
        else:
            sid = sessions[0]["id"]
        r = c.get(f"/api/sessions/{sid}/usage")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["session_id"] == sid
        assert set(body) >= {"turns", "tokens", "price", "context", "items", "generated_at"}
        assert [i["key"] for i in body["items"]] == ["context", "cost", "turns"]
        # In-depth keys ride the same payload (additive, null-safe).
        assert set(body) >= {"prompt_composition", "tools", "by_model"}


def _composed(**kw):
    ev = {
        "event": "composed_prompt",
        "memory_chars": 0, "whats_new_chars": 0, "synthesis_chars": 0,
        "transcript_ref_chars": 0, "instructions_chars": 0,
        "skills_chars": 0, "user_chars": 0,
        "dropped_memory": 0, "dropped_whats_new": 0, "dropped_synthesis": 0,
        "dropped_instructions": 0, "dropped_skills": 0,
    }
    ev.update(kw)
    return ev


def _tool_ev(name, call_id, tool, status, output=None):
    return {
        "event": name, "callID": call_id, "tool": tool,
        "state": {"status": status, "output": output},
    }


def test_prompt_composition_latest_chat_wins():
    from sweave.stats.session_usage import build_session_usage

    old = _rec(delegation_id="old", created_at=datetime(2026, 9, 20, 9, 0, 0))
    new = _rec(delegation_id="new", created_at=datetime(2026, 9, 20, 11, 0, 0))
    traces = {
        "old": [_composed(memory_chars=100, user_chars=100)],
        "new": [_composed(memory_chars=600, user_chars=200, synthesis_chars=200,
                          dropped_memory=2)],
    }
    out = build_session_usage(
        "sess-1", [old, new],
        tokens_reader=lambda _d: [],
        trace_reader=lambda dep_id: traces.get(dep_id, []),
    )
    comp = out["prompt_composition"]
    assert comp["delegation_id"] == "new"
    assert comp["total_chars"] == 1000
    by_key = {s["key"]: s for s in comp["sections"]}
    assert by_key["memory_chars"] == {"key": "memory_chars", "label": "Memory",
                                      "chars": 600, "pct": 0.6}
    assert by_key["user_chars"]["pct"] == 0.2
    assert comp["dropped"] == {"Memory": 2}


def test_prompt_composition_absent_is_none():
    from sweave.stats.session_usage import build_session_usage

    out = build_session_usage(
        "sess-1", [_rec(delegation_id="a")],
        tokens_reader=lambda _d: [],
        trace_reader=lambda _d: [{"event": "tokens_used", "input": 1}],
    )
    assert out["prompt_composition"] is None


def test_tool_breakdown_shares():
    from sweave.stats.session_usage import build_session_usage

    rec = _rec(delegation_id="a", kind="task", agent="backend")
    traces = {
        "a": [
            _tool_ev("tool.started", "c1", "read", "running"),
            _tool_ev("tool.completed", "c1", "read", "completed", output="x" * 800),
            _tool_ev("tool.completed", "c2", "bash", "completed", output="y" * 200),
            _tool_ev("tool.failed", "c3", "edit", "error", output=None),
            _tool_ev("tool.completed", "c1", "read", "completed", output="x" * 800),
        ],
    }
    out = build_session_usage(
        "sess-1", [rec],
        tokens_reader=lambda _d: [],
        trace_reader=lambda dep_id: traces.get(dep_id, []),
    )
    tools = out["tools"]
    assert tools["total_calls"] == 3
    assert tools["total_errors"] == 1
    assert tools["output_chars"] == 1000
    by_tool = {r["tool"]: r for r in tools["by_tool"]}
    assert by_tool["read"]["share"] == 0.8
    assert by_tool["bash"] == {"tool": "bash", "calls": 1, "errors": 0,
                               "output_chars": 200, "share": 0.2}
    assert by_tool["edit"]["errors"] == 1


def test_tool_breakdown_other_bucket_and_empty():
    from sweave.stats.session_usage import build_session_usage

    rec = _rec(delegation_id="a", kind="task", agent="backend")
    evs = [
        _tool_ev("tool.completed", f"c{i}", f"tool-{i}", "completed", output="z" * 10)
        for i in range(10)
    ]
    out = build_session_usage(
        "sess-1", [rec], tokens_reader=lambda _d: [],
        trace_reader=lambda _d: evs,
    )
    tools = out["tools"]
    assert tools["total_calls"] == 10
    assert len(tools["by_tool"]) == 9  # top 8 + other
    assert tools["by_tool"][-1]["tool"] == "other"
    assert tools["by_tool"][-1]["calls"] == 2

    empty = build_session_usage("sess-1", [rec], tokens_reader=lambda _d: [])
    assert empty["tools"] == {"total_calls": 0, "total_errors": 0,
                              "output_chars": 0, "by_tool": []}
    assert empty["prompt_composition"] is None


def test_by_model_carries_cost():
    from sweave.stats.session_usage import build_session_usage

    a = _rec(delegation_id="a", model="prov/m")
    b = _rec(delegation_id="b", model="prov/other", kind="task", agent="backend")
    out = build_session_usage(
        "sess-1", [a, b],
        tokens_reader=lambda dep_id: (
            [_tokens(input=1_000_000, output=0)]
            if dep_id == "a" else [_tokens(input=1_000_000, output=0)]
        ),
        meta_reader=lambda _m: META,
    )
    by_model = {r["model"]: r for r in out["by_model"]}
    assert by_model["prov/m"]["estimated_cost"] == 1.0
    assert by_model["prov/m"]["unpriced"] is False
    assert by_model["prov/other"]["estimated_cost"] == 2.0
