"""Listed is not available: sync leaves out models nobody can chat with.

models.dev still lists deprecated, image, embedding and speech models.
These pins cover the exclusion, the serve overlay not bringing a row back,
the sidecar keeping rates for past turns, and the route naming what it
removed and which saved selections still point at it.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

import sweave.models_sync as models_sync
from sweave.config.manager import ConfigManager
from sweave.web.routers import config as config_router
from sweave.web.state import AppState

UPSTREAM = {
    "prov": {
        "models": {
            "live": {"id": "live"},
            "beta": {"id": "beta", "status": "beta"},
            "old": {"id": "old", "status": "deprecated", "cost": {"input": 1}},
            "pic": {"id": "pic", "type": "image"},
            "chatty": {"id": "chatty", "type": "chat"},
            "future": {"id": "future", "type": "something-new"},
        }
    }
}


def _sync(tmp_path: Path, monkeypatch, serve: dict | None = None) -> tuple[dict, dict]:
    monkeypatch.setattr(models_sync, "fetch_models_dev", lambda: UPSTREAM)
    if serve is None:
        monkeypatch.setattr(models_sync, "resolve_opencode_binary", lambda: None)
    else:
        monkeypatch.setattr(models_sync, "resolve_opencode_binary", lambda: "opencode")
        monkeypatch.setattr(models_sync, "pick_free_port", lambda *_a: 1)
        monkeypatch.setattr(models_sync, "spawn_scratch_serve", lambda *_a: None)
        monkeypatch.setattr(models_sync, "stop_scratch_serve", lambda *_a: None)
        monkeypatch.setattr(models_sync, "fetch_serve_providers", lambda *_a: serve)
    registry = tmp_path / "models.yaml"
    registry.write_text(
        yaml.safe_dump({"models": {"providers": {"prov": ["live", "old", "pic"]}}}),
        encoding="utf-8",
    )
    report = models_sync.sync_registry(registry)
    written = yaml.safe_load(registry.read_text(encoding="utf-8"))
    return report, written["models"]["providers"]


def test_deprecated_and_non_chat_rows_are_removed_and_reported(tmp_path, monkeypatch):
    report, providers = _sync(tmp_path, monkeypatch)
    assert providers["prov"] == ["beta", "chatty", "future", "live"]
    assert report["excluded"] == {"deprecated": 1, "non_chat": 1}
    assert report["diff"]["prov"]["removed"] == ["old", "pic"]


def test_serve_overlay_cannot_bring_an_excluded_row_back(tmp_path, monkeypatch):
    serve = {
        "prov": {
            "old": {"id": "old"},
            "pic": {"id": "pic"},
            "local-only": {"id": "local-only"},
            "serve-dead": {"id": "serve-dead", "status": "deprecated"},
        },
        "all-dead": {"gone": {"id": "gone", "status": "deprecated"}},
    }
    _report, providers = _sync(tmp_path, monkeypatch, serve=serve)
    assert providers["prov"] == ["beta", "chatty", "future", "live", "local-only"]
    assert "all-dead" not in providers


def test_sidecar_keeps_excluded_models_for_past_pricing(tmp_path, monkeypatch):
    report, _providers = _sync(tmp_path, monkeypatch)
    meta = Path(report["meta_path"]).read_text(encoding="utf-8")
    assert '"prov/old"' in meta


def test_engine_providers_are_in_scope_without_being_in_the_registry(tmp_path, monkeypatch):
    """A provider the native engine can call (here `anthropic`) is synced
    from models.dev even when the registry never listed it: rows, effort
    levels and rates arrive like any first-class provider. Upstream
    providers the engine cannot call stay out of the curated scope."""
    upstream = {
        "keep": {"models": {"k": {"id": "k"}}},
        "anthropic": {"models": {"claude-x": {
            "id": "claude-x", "reasoning": True,
            "reasoning_options": {"effort": ["low", "high"]},
            "cost": {"input": 4, "output": 20},
        }}},
        "elsewhere": {"models": {"e": {"id": "e"}}},
    }
    monkeypatch.setattr(models_sync, "fetch_models_dev", lambda: upstream)
    monkeypatch.setattr(models_sync, "resolve_opencode_binary", lambda: None)
    registry = tmp_path / "models.yaml"
    registry.write_text(
        yaml.safe_dump({"models": {"providers": {"keep": ["k"]}}}), encoding="utf-8"
    )
    report = models_sync.sync_registry(registry)
    written = yaml.safe_load(registry.read_text(encoding="utf-8"))["models"]["providers"]
    assert written["anthropic"] == ["claude-x"]
    assert "elsewhere" not in written
    import json

    meta = json.loads(Path(report["meta_path"]).read_text(encoding="utf-8"))
    assert meta["anthropic/claude-x"]["cost"]["input"] == 4


def test_fully_excluded_provider_stays_in_scope_across_syncs(tmp_path, monkeypatch):
    upstream = {
        "keep": {"models": {"k": {"id": "k"}}},
        "dead": {"models": {"old": {"id": "old", "status": "deprecated", "cost": {"input": 1}}}},
    }
    monkeypatch.setattr(models_sync, "fetch_models_dev", lambda: upstream)
    monkeypatch.setattr(models_sync, "resolve_opencode_binary", lambda: None)
    registry = tmp_path / "models.yaml"
    registry.write_text(
        yaml.safe_dump({"models": {"providers": {"keep": ["k"], "dead": ["old"]}}}),
        encoding="utf-8",
    )
    for _ in range(2):
        report = models_sync.sync_registry(registry)
        assert '"dead/old"' in Path(report["meta_path"]).read_text(encoding="utf-8")
    written = yaml.safe_load(registry.read_text(encoding="utf-8"))["models"]["providers"]
    assert written == {"dead": [], "keep": ["k"]}

    upstream["dead"]["models"]["new"] = {"id": "new"}
    models_sync.sync_registry(registry)
    written = yaml.safe_load(registry.read_text(encoding="utf-8"))["models"]["providers"]
    assert written["dead"] == ["new"]


def test_route_does_not_call_a_row_kept_in_customs_removed(tmp_path, monkeypatch):
    _stub_selections(monkeypatch, tmp_path)
    client = _client(tmp_path, "prov/old")
    (tmp_path / "models.custom.yaml").write_text(
        yaml.safe_dump({"models": {"providers": {"prov": ["old"]}}}), encoding="utf-8"
    )
    body = client.post("/api/models/regenerate").json()
    assert body["removed_models"] == {"prov": ["pic"]}
    assert body["removed"] == 1
    assert body["still_selected"] == [{"used_by": "writer", "model": "prov/pic"}]


def _client(tmp_path: Path, default: str) -> TestClient:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {"models": {"default": default, "registry_path": str(tmp_path / "models.yaml")}}
        ),
        encoding="utf-8",
    )
    (tmp_path / "models.yaml").write_text(
        yaml.safe_dump({"models": {"providers": {"prov": ["live", "old", "pic"]}}}),
        encoding="utf-8",
    )
    state = AppState.__new__(AppState)
    state.config_manager = ConfigManager(config_path=config_path)
    state.config_manager.load()
    app = FastAPI()
    app.include_router(config_router.router)
    app.dependency_overrides[config_router.get_state] = lambda: state
    return TestClient(app)


def _specialist(name: str, model_id: str | None, scope: str = "global") -> SimpleNamespace:
    ref = {"provider": "prov", "model_id": model_id, "variant": "max"} if model_id else None
    return SimpleNamespace(name=name, model_ref=ref, scope=scope)


def _stub_selections(monkeypatch, tmp_path, *, by_project=None, projects=()):
    """Global specialists, per-project records, and the project list."""
    import sweave.projects as projects_module
    import sweave.web.routers.specialists as specialists_router

    monkeypatch.setattr(models_sync, "fetch_models_dev", lambda: UPSTREAM)
    monkeypatch.setattr(models_sync, "resolve_opencode_binary", lambda: None)

    def list_resolved(project_dir=None, include_seeds=True):
        if project_dir is None:
            return [
                _specialist("writer", "pic"),
                _specialist("coder", "live"),
                _specialist("unset", None),
            ]
        return (by_project or {}).get(Path(project_dir).name, [])

    resolver = SimpleNamespace(list_resolved=list_resolved)
    monkeypatch.setattr(specialists_router, "_resolver", lambda _state: resolver)
    monkeypatch.setattr(projects_module.project_manager, "list_projects", lambda: list(projects))


def test_route_names_removed_rows_and_selections_still_using_them(tmp_path, monkeypatch):
    _stub_selections(monkeypatch, tmp_path)
    body = _client(tmp_path, "prov/old+high").post("/api/models/regenerate").json()

    assert body["removed_models"] == {"prov": ["old", "pic"]}
    assert body["excluded"] == {"deprecated": 1, "non_chat": 1}
    assert body["still_selected"] == [
        {"used_by": "Default model", "model": "prov/old+high"},
        {"used_by": "writer", "model": "prov/pic"},
    ]


def test_warning_covers_project_defaults_and_specialists_in_every_project(tmp_path, monkeypatch):
    alpha = tmp_path / "alpha"
    beta = tmp_path / "beta"
    (alpha / ".sweave").mkdir(parents=True)
    beta.mkdir()
    (alpha / ".sweave" / "config.yaml").write_text(
        yaml.safe_dump({"models": {"default": "prov/old"}}), encoding="utf-8"
    )
    _stub_selections(
        monkeypatch,
        tmp_path,
        by_project={
            "alpha": [
                _specialist("local", "live", scope="project"),
                # A global record the project view repeats: reported once.
                _specialist("writer", "pic"),
            ],
            "beta": [_specialist("reviewer", "old", scope="project")],
        },
        projects=[
            SimpleNamespace(name="alpha", path=str(alpha)),
            SimpleNamespace(name="beta", path=str(beta)),
        ],
    )
    body = _client(tmp_path, "prov/live").post("/api/models/regenerate").json()
    assert body["still_selected"] == [
        {"used_by": "writer", "model": "prov/pic"},
        {"used_by": "Default model (alpha)", "model": "prov/old"},
        {"used_by": "reviewer (beta)", "model": "prov/old"},
    ]


def test_one_unreadable_project_does_not_hide_the_others(tmp_path, monkeypatch):
    beta = tmp_path / "beta"
    (beta / ".sweave").mkdir(parents=True)
    (beta / ".sweave" / "config.yaml").write_text(
        yaml.safe_dump({"models": {"default": "prov/old"}}), encoding="utf-8"
    )
    _stub_selections(
        monkeypatch,
        tmp_path,
        projects=[
            SimpleNamespace(name="broken", path=None),
            SimpleNamespace(name="beta", path=str(beta)),
        ],
    )
    body = _client(tmp_path, "prov/live").post("/api/models/regenerate").json()
    assert {"used_by": "Default model (beta)", "model": "prov/old"} in body["still_selected"]


def _offline_sync(tmp_path, monkeypatch, serve):
    def offline():
        raise ConnectionError("no route")

    monkeypatch.setattr(models_sync, "fetch_models_dev", offline)
    monkeypatch.setattr(models_sync, "resolve_opencode_binary", lambda: "opencode")
    monkeypatch.setattr(models_sync, "pick_free_port", lambda *_a: 1)
    monkeypatch.setattr(models_sync, "spawn_scratch_serve", lambda *_a: None)
    monkeypatch.setattr(models_sync, "stop_scratch_serve", lambda *_a: None)
    monkeypatch.setattr(models_sync, "fetch_serve_providers", lambda *_a: serve)
    registry = tmp_path / "models.yaml"
    report = models_sync.sync_registry(registry)
    written = yaml.safe_load(registry.read_text(encoding="utf-8"))
    return report, written["models"]["providers"]


def _seed_offline(tmp_path):
    (tmp_path / "models.yaml").write_text(
        yaml.safe_dump({"models": {"providers": {"prov": ["live"], "other": ["x"]}}}),
        encoding="utf-8",
    )
    (tmp_path / "models.meta.json").write_text(
        json.dumps(
            {
                "prov/live": {"provider": "prov", "model": "live", "cost": {"input": 1}},
                "prov/pic": {"provider": "prov", "model": "pic", "cost": {"input": 2}},
                "other/x": {"provider": "other", "model": "x"},
            }
        ),
        encoding="utf-8",
    )


def test_outage_keeps_existing_rows_and_adds_what_the_serve_adds(tmp_path, monkeypatch):
    _seed_offline(tmp_path)
    serve = {"prov": {"live": {"id": "live"}, "new": {"id": "new"}}, "local": {"m": {"id": "m"}}}
    report, providers = _offline_sync(tmp_path, monkeypatch, serve)
    assert providers == {"local": ["m"], "other": ["x"], "prov": ["live", "new"]}
    assert report["removed"] == 0
    assert report["source"] == "serve-only-fallback"


def test_outage_does_not_bring_back_a_row_left_out_earlier(tmp_path, monkeypatch):
    _seed_offline(tmp_path)
    serve = {"prov": {"pic": {"id": "pic"}}}
    _report, providers = _offline_sync(tmp_path, monkeypatch, serve)
    assert providers["prov"] == ["live"]


def test_outage_keeps_upstream_metadata(tmp_path, monkeypatch):
    _seed_offline(tmp_path)
    serve = {"prov": {"live": {"id": "live"}, "new": {"id": "new"}}}
    _offline_sync(tmp_path, monkeypatch, serve)
    meta = json.loads((tmp_path / "models.meta.json").read_text(encoding="utf-8"))
    assert meta["prov/live"]["cost"] == {"input": 1}
    assert meta["prov/pic"]["cost"] == {"input": 2}
    assert "prov/new" in meta


def test_outage_with_no_serve_still_fails_and_leaves_the_registry(tmp_path, monkeypatch):
    def offline():
        raise ConnectionError("no route")

    _seed_offline(tmp_path)
    before = (tmp_path / "models.yaml").read_text(encoding="utf-8")
    monkeypatch.setattr(models_sync, "fetch_models_dev", offline)
    monkeypatch.setattr(models_sync, "resolve_opencode_binary", lambda: None)
    with pytest.raises(RuntimeError, match="empty registry"):
        models_sync.sync_registry(tmp_path / "models.yaml")
    assert (tmp_path / "models.yaml").read_text(encoding="utf-8") == before
