"""The harness offers the variant list; saves refuse what it does not offer.

Question: which variant names may be saved for a model?
Owner: the harness that runs the model (engine: ``POST /variants`` over
``src/variants.js``; opencode: the serve's advertised list in the meta
sidecar). The backend asks it through ``Harness.offered_variants`` and
refuses a name outside the answer; with no answer (sidecar not running)
the save is accepted and the engine's run-time refusal is the guard.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from sweave.harness.base import harness_registry
from tests.test_m1_2_step3 import _create_project, client  # noqa: F401 — fixture

GLM_OPTIONS = [{"type": "effort", "values": ["low", "high"]}]


def _stub_offer(monkeypatch, answer):
    """Make every registered harness answer ``answer`` for every model
    asked about (a save resolves to whichever harness the record names)."""

    async def offered(models):
        if answer is None:
            return None
        if isinstance(answer, Exception):
            raise answer
        return {f"{m['provider']}/{m['model_id']}": list(answer) for m in models}

    for name in harness_registry.list():
        monkeypatch.setattr(harness_registry.get(name), "offered_variants", offered)


def _registry(monkeypatch, models=("zai/glm-5",), default="zai/glm-5"):
    """Pin the model registry the routes read. The real one is the
    gitignored ``models.yaml``, so a test that reads it passes only on a
    machine that has one (it failed on every fresh checkout until
    2026-11-30)."""
    from sweave.config.manager import ConfigManager

    monkeypatch.setattr(ConfigManager, "get_all_models", lambda self: list(models))
    monkeypatch.setattr(ConfigManager, "get_default_model", lambda self: default)


# --- runtime -> engine body -------------------------------------------------


def test_runtime_metadata_carries_reasoning_options():
    from sweave.runtime.specialist_runtime import SpecialistRuntime

    rt = SpecialistRuntime.__new__(SpecialistRuntime)
    rt.model_meta = lambda q: {"reasoning_options": GLM_OPTIONS} if q == "zai/glm-5" else {}
    assert rt._reasoning_options_metadata({"provider": "zai", "model_id": "glm-5"}) == {
        "reasoning_options": GLM_OPTIONS
    }
    assert rt._reasoning_options_metadata({"provider": "x", "model_id": "y"}) == {}
    assert rt._reasoning_options_metadata(None) == {}


# --- harness answers --------------------------------------------------------


def test_opencode_offers_serve_variants():
    harness = harness_registry.get("opencode")
    import asyncio

    out = asyncio.run(
        harness.offered_variants(
            [
                {"provider": "opencode-go", "model_id": "glm-5", "variants": ["low", "max"]},
                {"provider": "p", "model_id": "unknown"},
            ]
        )
    )
    assert out == {"opencode-go/glm-5": ["low", "max"]}


def test_engine_offers_nothing_without_a_running_sidecar(monkeypatch):
    """A settings read must never start the sidecar as a side effect."""
    import asyncio

    from sweave.harness import engine as engine_mod

    monkeypatch.delenv("SWEAVE_ENGINE_URL", raising=False)
    monkeypatch.setattr(engine_mod, "_sidecar", None)

    async def boom():
        raise AssertionError("offered_variants must not spawn the sidecar")

    monkeypatch.setattr(engine_mod, "_ensure_sidecar", boom)
    harness = harness_registry.get(engine_mod.ENGINE_HARNESS_NAME)
    assert asyncio.run(harness.offered_variants([{"provider": "p", "model_id": "m"}])) is None


# --- save paths --------------------------------------------------------------


def test_save_refuses_unoffered_variant(client: TestClient, tmp_path: Path, monkeypatch):  # noqa: F811
    _stub_offer(monkeypatch, ["high"])
    _create_project(client, tmp_path)
    client.post("/api/specialists", json={"name": "alpha", "scope": "project"})
    r = client.put("/api/specialists/alpha/model", json={"model": "opencode/claude-3", "variant": "turbo"})
    assert r.status_code == 400, r.text
    assert "offered: high" in r.json()["detail"]
    ok = client.put("/api/specialists/alpha/model", json={"model": "opencode/claude-3", "variant": "high"})
    assert ok.status_code == 200, ok.text


def test_agents_put_refuses_unoffered_variant(client: TestClient, tmp_path: Path, monkeypatch):  # noqa: F811
    _stub_offer(monkeypatch, ["high"])
    _create_project(client, tmp_path)
    r = client.put("/api/agents/backend-specialist", json={"model": "zai-coding-plan/glm-5.3-flash", "variant": "turbo"})
    assert r.status_code == 400, r.text
    assert "offered: high" in r.json()["detail"]


def test_save_accepts_when_list_unavailable(client: TestClient, tmp_path: Path, monkeypatch):  # noqa: F811
    _stub_offer(monkeypatch, None)
    _create_project(client, tmp_path)
    client.post("/api/specialists", json={"name": "alpha", "scope": "project"})
    r = client.put("/api/specialists/alpha/model", json={"model": "opencode/claude-3", "variant": "turbo"})
    assert r.status_code == 200, r.text


def test_save_without_variant_never_asks(client: TestClient, tmp_path: Path, monkeypatch):  # noqa: F811
    _stub_offer(monkeypatch, AssertionError("no variant, no question"))
    _create_project(client, tmp_path)
    client.post("/api/specialists", json={"name": "alpha", "scope": "project"})
    r = client.put("/api/specialists/alpha/model", json={"model": "opencode/claude-3"})
    assert r.status_code == 200, r.text


# --- the models listing -----------------------------------------------------


def test_models_endpoint_lists_variants_per_harness(client: TestClient, monkeypatch):  # noqa: F811
    _stub_offer(monkeypatch, ["high"])
    _registry(monkeypatch)
    body = client.get("/api/models").json()
    by_harness = body["variants"]
    assert set(by_harness) == set(harness_registry.list())
    some = next(iter(by_harness["sweave-engine"].values()))
    assert some == ["high"]


@pytest.mark.parametrize("answer", [None, RuntimeError("sidecar down")])
def test_models_endpoint_survives_sidecar_down(client: TestClient, monkeypatch, answer):  # noqa: F811
    _stub_offer(monkeypatch, answer)
    _registry(monkeypatch)
    r = client.get("/api/models")
    assert r.status_code == 200, r.text
    assert r.json()["variants"] == {}


def test_default_model_save_refuses_unoffered_variant(client: TestClient, monkeypatch):  # noqa: F811
    _stub_offer(monkeypatch, ["high"])
    _registry(monkeypatch)
    model = client.get("/api/models").json()["default"]
    r = client.post("/api/models", json={"model": f"{model}+turbo"})
    assert r.status_code == 400, r.text
    assert "offered: high" in r.json()["detail"]


def test_models_endpoint_reads_the_metadata_file_once(client: TestClient, monkeypatch):  # noqa: F811
    """GET /api/models parsed models.meta.json once per model per harness
    (635 models x 2 harnesses took ~7s and tripped run.py's 5s smoke
    timeout, 2026-11-30). The whole map is read once per request."""
    from sweave.config.manager import ConfigManager

    _registry(monkeypatch, models=tuple(f"zai/m{i}" for i in range(50)))
    reads: list[object] = []
    real = ConfigManager.get_model_meta

    def counting(self, qualified_id=None):
        reads.append(qualified_id)
        return real(self, qualified_id)

    monkeypatch.setattr(ConfigManager, "get_model_meta", counting)
    assert client.get("/api/models").status_code == 200
    assert len(reads) <= 1, f"{len(reads)} metadata reads for one request"
