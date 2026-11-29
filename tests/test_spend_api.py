"""Spend limits Task 7: the spend and provider-detail endpoints.

Question: what do the Settings and session surfaces read and write?
Owners: ConfigManager (the ``spend:`` section, global-only), the spend
meter (figures), the spend gate (halted / waiting), the Session record
(meter visibility); ``sweave/web/routers/spend.py`` only projects them.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

META = {
    "anthropic/claude-x": {
        "cost": {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75},
        "limit": {"context": 200000, "output": 64000},
        "variants": ["high", "low"],
    },
}


@pytest.fixture
def client(tmp_path, monkeypatch):
    from pathlib import Path as PathCls

    from fastapi.testclient import TestClient

    # The server's ConfigManager reads a cwd-relative config.yaml: run
    # in tmp so the spend writes never reach the repo's real config.
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("SWEAVE_MOCK_OPENCODE", "1")
    from sweave.web.server import app

    with TestClient(app) as c:
        cm = app.state.app_state.config_manager
        assert Path(cm.config_path).resolve().parent == tmp_path.resolve()
        monkeypatch.setattr(cm, "get_model_meta", lambda *a: META)
        yield c


def test_status_shape(client):
    r = client.get("/api/spend/status")
    assert r.status_code == 200, r.text
    body = r.json()
    g = body["global"]
    for key in ("limit_usd", "period", "window_start", "spent_usd", "subscription_usd",
                "warn_at", "halted", "reset_at"):
        assert key in g, key
    assert g["halted"] is False
    assert "per_run_default_usd" in body
    assert body["billing"]["opencode-go"] == "subscription"
    assert body["billing"]["anthropic"] == "pay_per_use"


def test_config_put_validates_and_round_trips(client):
    assert client.put("/api/spend/config", json={"global": {"limit_usd": -1}}).status_code == 400
    assert client.put("/api/spend/config", json={"per_run": {"limit_usd": "x"}}).status_code == 400
    r = client.put("/api/spend/config", json={"global": {"limit_usd": 12.5, "period": "day"},
                                              "per_run": {"limit_usd": 2}})
    assert r.status_code == 200, r.text
    assert r.json()["global"]["limit_usd"] == 12.5
    assert r.json()["global"]["period"] == "day"
    assert r.json()["per_run_default_usd"] == 2.0
    # Partial: the per-run default is kept; null clears the global limit.
    r = client.put("/api/spend/config", json={"global": {"limit_usd": None}})
    assert r.json()["global"]["limit_usd"] is None
    assert r.json()["per_run_default_usd"] == 2.0


def test_reset_only_for_manual(client):
    assert client.post("/api/spend/reset").status_code == 400
    client.put("/api/spend/config", json={"global": {"period": "manual"}})
    r = client.post("/api/spend/reset")
    assert r.status_code == 200, r.text
    assert r.json()["global"]["reset_at"] is not None


def test_billing_put(client):
    assert client.put("/api/spend/billing/no-such-provider",
                      json={"billing": "subscription"}).status_code == 404
    assert client.put("/api/spend/billing/anthropic", json={"billing": "free"}).status_code == 400
    r = client.put("/api/spend/billing/anthropic", json={"billing": "subscription"})
    assert r.status_code == 200, r.text
    assert r.json()["billing"]["anthropic"] == "subscription"


def test_session_spend_without_turns(client, tmp_path: Path):
    from sweave.projects import project_manager

    project_manager.create_project("demo", path=tmp_path)
    session = project_manager.create_session("demo", session_name=None)
    r = client.get(f"/api/spend/session/{session.id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["run"] is None
    assert body["meter_visible"] is True
    assert "spent_usd" in body["global"]
    assert client.get("/api/spend/session/nope").status_code == 404


def test_latest_chat_root_picks_the_newest_chat_turn():
    from sweave.web.routers.spend import latest_chat_root

    recs = [
        SimpleNamespace(delegation_id="c1", kind="chat", parent_session_id="s1",
                        created_at="2026-11-29T10:00:00"),
        SimpleNamespace(delegation_id="c2", kind="chat", parent_session_id="s1",
                        created_at="2026-11-29T11:00:00"),
        SimpleNamespace(delegation_id="t1", kind="task", parent_session_id="s1",
                        created_at="2026-11-29T12:00:00"),
        SimpleNamespace(delegation_id="c9", kind="chat", parent_session_id="s2",
                        created_at="2026-11-29T13:00:00"),
    ]
    assert latest_chat_root(recs, "s1") == "c2"
    assert latest_chat_root(recs, "s3") is None


def test_provider_detail_lists_rates_with_cache(client):
    r = client.get("/api/providers/anthropic")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == "anthropic"
    assert body["billing"] == "pay_per_use"
    assert "key" not in body and "key_suffix" not in body
    model = next(m for m in body["models"] if m["id"] == "anthropic/claude-x")
    assert model["rates"] == {"input": 3, "output": 15, "cache_read": 0.3, "cache_write": 3.75}
    assert model["context"] == 200000 and model["max_output"] == 64000
    assert model["variants"] == ["high", "low"]
    for key in ("today", "month", "all_time", "source"):
        assert key in body["spend"]
    assert body["last_allowance"] is None
    assert client.get("/api/providers/no-such-provider").status_code == 404


def test_balance_route(client):
    assert client.get("/api/providers/anthropic/balance").json() == {"available": False}
    assert client.get("/api/providers/no-such-provider/balance").status_code == 404


def test_provider_all_time_folds_the_ledger_rows():
    """The ledger's by_model is a list of rows (the live 500 of Task 9)."""
    from sweave.web.routers.spend import provider_all_time

    summary = {"by_model": [
        {"model": "openrouter/a", "estimated_cost": 1.25, "cost_source": "provider"},
        {"model": "openrouter/b", "estimated_cost": 0.5, "cost_source": "rates"},
        {"model": "anthropic/c", "estimated_cost": 9.0, "cost_source": "provider"},
    ]}
    assert provider_all_time(summary, "openrouter") == (1.75, "rates")
    assert provider_all_time(summary, "anthropic") == (9.0, "provider")
    assert provider_all_time({}, "zai") == (0.0, "provider")
