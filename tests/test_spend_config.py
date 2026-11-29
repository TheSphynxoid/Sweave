"""Spend limits Task 2: the ``spend:`` config section, billing types and
the per-session controls.

Question: where do the limits live, and can anything below the global
config loosen the global limit? Owner: ConfigManager (global-only
``spend`` section — never in OVERRIDABLE_SECTIONS); the Session record
owns the per-session arm/override/meter fields.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError


def _manager(tmp_path, monkeypatch):
    from pathlib import Path as PathCls

    from sweave.config.manager import ConfigManager

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    return ConfigManager(config_path=tmp_path / "config.yaml")


def test_spend_defaults():
    from sweave.config.schemas import SweaveConfig

    spend = SweaveConfig().spend
    assert spend.global_.limit_usd is None
    assert spend.global_.period == "month"
    assert spend.global_.warn_at == 0.8
    assert spend.global_.reset_at is None
    assert spend.per_run.limit_usd is None
    assert spend.billing == {}


@pytest.mark.parametrize("bad", [-1, True, "5"])
def test_limits_reject_negative_bool_and_string(bad):
    from sweave.config.schemas import SpendGlobalConfig, SpendPerRunConfig

    with pytest.raises(ValidationError):
        SpendGlobalConfig(limit_usd=bad)
    with pytest.raises(ValidationError):
        SpendPerRunConfig(limit_usd=bad)


@pytest.mark.parametrize("bad", [0, 1.5, -0.1])
def test_warn_at_must_be_a_fraction(bad):
    from sweave.config.schemas import SpendGlobalConfig

    with pytest.raises(ValidationError):
        SpendGlobalConfig(warn_at=bad)


def test_global_key_spelled_global_in_yaml():
    from sweave.config.schemas import SweaveConfig

    cfg = SweaveConfig(spend={"global": {"limit_usd": 5, "period": "day"}})
    assert cfg.spend.global_.limit_usd == 5.0
    assert cfg.spend.global_.period == "day"


def test_billing_defaults():
    from sweave.config.schemas import SpendConfig
    from sweave.spend.billing import billing_type

    cfg = SpendConfig()
    assert billing_type("opencode-go", cfg) == "subscription"
    assert billing_type("zai-coding-plan", cfg) == "subscription"
    assert billing_type("anthropic", cfg) == "pay_per_use"
    explicit = SpendConfig(billing={"anthropic": "subscription", "opencode-go": "pay_per_use"})
    assert billing_type("anthropic", explicit) == "subscription"
    assert billing_type("opencode-go", explicit) == "pay_per_use"


def test_bad_billing_value_rejected():
    from sweave.config.schemas import SpendConfig

    with pytest.raises(ValidationError):
        SpendConfig(billing={"anthropic": "free"})


def test_spend_is_global_only(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    manager.set_spend(global_limit_usd=10.0)
    project = tmp_path / "proj"
    (project / ".sweave").mkdir(parents=True)
    (project / ".sweave" / "config.yaml").write_text(
        "spend:\n  global:\n    limit_usd: 9999\n", encoding="utf-8"
    )
    assert manager.get_for_project(project).spend.global_.limit_usd == 10.0


def test_set_spend_round_trips_and_keeps_other_sections(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    (tmp_path / "config.yaml").write_text("titling:\n  model: opencode/x\n", encoding="utf-8")
    manager.set_spend(global_limit_usd=3.5, period="manual", warn_at=0.5, per_run_limit_usd=1.0)
    spend = manager.get().spend
    assert (spend.global_.limit_usd, spend.global_.period, spend.global_.warn_at) == (
        3.5, "manual", 0.5,
    )
    assert spend.per_run.limit_usd == 1.0
    assert manager.get().titling.model == "opencode/x"
    manager.set_spend(global_limit_usd=None)
    assert manager.get().spend.global_.limit_usd is None
    assert manager.get().spend.per_run.limit_usd == 1.0


def test_set_billing_and_reset(tmp_path, monkeypatch):
    manager = _manager(tmp_path, monkeypatch)
    manager.set_billing("anthropic", "subscription")
    assert manager.get().spend.billing == {"anthropic": "subscription"}
    with pytest.raises(ValueError):
        manager.set_billing("anthropic", "free")
    stamp = manager.reset_spend_window()
    assert manager.get().spend.global_.reset_at == stamp


def test_session_v5_round_trip_and_v4_load():
    from sweave.projects import SESSION_SCHEMA_VERSION, Session

    assert SESSION_SCHEMA_VERSION == 5
    v4 = {
        "id": "s1", "project_name": "p", "name": "n",
        "created_at": "2026-11-29T10:00:00", "updated_at": "2026-11-29T10:00:00",
        "schema_version": 4,
    }
    s = Session.from_dict(v4)
    assert s.spend_meter_visible is True
    assert s.run_limit_armed is None
    assert s.run_limit_override_usd is None
    s.run_limit_armed = False
    s.run_limit_override_usd = 2.5
    s.spend_meter_visible = False
    back = Session.from_dict(s.to_dict())
    assert (back.run_limit_armed, back.run_limit_override_usd, back.spend_meter_visible) == (
        False, 2.5, False,
    )


def test_effective_run_limit():
    from sweave.config.schemas import SpendConfig
    from sweave.projects import Session
    from sweave.spend.billing import effective_run_limit

    s = Session(id="s", project_name="p", name="n")
    off = SpendConfig()
    on = SpendConfig(per_run={"limit_usd": 2.0})
    assert effective_run_limit(s, off) is None
    assert effective_run_limit(s, on) == 2.0
    s.run_limit_override_usd = 5.0
    assert effective_run_limit(s, on) == 5.0
    # An override with no default arms nothing until armed explicitly.
    assert effective_run_limit(s, off) is None
    s.run_limit_armed = True
    assert effective_run_limit(s, off) == 5.0
    s.run_limit_armed = False
    assert effective_run_limit(s, on) is None


@pytest.fixture
def client(tmp_path, monkeypatch):
    from pathlib import Path as PathCls

    from fastapi.testclient import TestClient

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setenv("SWEAVE_MOCK_OPENCODE", "1")
    from sweave.web.server import app

    with TestClient(app) as c:
        yield c


def test_patch_session_spend_route(client, tmp_path: Path):
    from sweave.projects import project_manager

    project_manager.create_project("demo", path=tmp_path)
    session = project_manager.create_session("demo", session_name=None)
    r = client.patch(
        f"/api/sessions/{session.id}/spend",
        json={"run_limit_armed": True, "run_limit_override_usd": 1.25,
              "spend_meter_visible": False},
    )
    assert r.status_code == 200, r.text
    body = r.json()["session"]
    assert body["run_limit_armed"] is True
    assert body["run_limit_override_usd"] == 1.25
    assert body["spend_meter_visible"] is False
    # Partial patch keeps the other fields; null clears the override.
    r = client.patch(f"/api/sessions/{session.id}/spend", json={"run_limit_override_usd": None})
    assert r.json()["session"]["run_limit_override_usd"] is None
    assert r.json()["session"]["run_limit_armed"] is True
    assert client.patch(
        f"/api/sessions/{session.id}/spend", json={"run_limit_override_usd": -1}
    ).status_code == 400
    assert client.patch("/api/sessions/nope/spend", json={}).status_code == 404
