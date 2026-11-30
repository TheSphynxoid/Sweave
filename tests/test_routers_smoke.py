"""Router smoke tests via FastAPI TestClient.

These tests build the real ``sweave.web.server:app`` and use
``starlette.testclient.TestClient`` to drive it. They DO NOT touch the
real ~/.sweave state — they point ProjectManager at a temp dir via
the lifespan override.

The goal is to exercise every router module's import path and verify
that the basic shape of each endpoint is correct. Behavioural tests
for individual routes (e.g. /api/tasks) live in the dedicated test
files; this is just the wiring smoke.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch, tmp_path) -> TestClient:
    """A TestClient backed by a fresh temp home and stubbed dynamic-agents."""
    from pathlib import Path as PathCls

    monkeypatch.setattr(PathCls, "home", classmethod(lambda cls: tmp_path))

    # Also stub the dynamic-agents path inside AppState so it doesn't
    # touch the real agents.yaml.
    from sweave.web import state as state_mod

    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_agents(cls, config_manager):  # type: ignore[no-untyped-def]
        state = original_build.__func__(cls, config_manager)  # type: ignore[attr-defined]
        state.dynamic_agents_path = tmp_path / "agents.yaml"
        # Replace the delegate_tool with a stub so the legacy /api/tasks
        # endpoint doesn't actually try to spawn opencode (which can hang
        # in environments where the harness reaches a real serve but the
        # configured LLM provider is unreachable). M1.prep step 6 added
        # JobRunner as the recommended path; the legacy sync endpoint is
        # here only for backward compat.
        from sweave.tools import DelegationResult

        class _StubDelegateTool:
            async def execute(self, agent, task, model=None, task_id=None):
                return DelegationResult(
                    success=False, agent=agent, task_id=task_id or "stub",
                    output="", error="stubbed in test",
                )

        state.delegate_tool = _StubDelegateTool()
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_agents)

    # The lifespan builds ConfigManager() from the CWD's config.yaml,
    # and its registry is the generated, gitignored models.yaml: the
    # /api/models assertions held only on a dev machine that had synced
    # one. Point it at the fresh-clone-safe tmp pair instead.
    import sweave.web.server as server_mod
    from sweave.config.manager import ConfigManager
    from tests.conftest import repo_config_pair

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    cfg_path = repo_config_pair(cfg_dir)
    monkeypatch.setattr(
        server_mod, "ConfigManager",
        lambda config_path=cfg_path: ConfigManager(config_path=config_path),
    )

    # Import the app AFTER the monkeypatches so the AppState.build override
    # is in place when lifespan runs.
    from sweave.web.server import app

    with TestClient(app) as c:
        yield c


def test_app_loads(client: TestClient):
    r = client.get("/")
    assert r.status_code == 200


def test_api_agents_list(client: TestClient):
    r = client.get("/api/agents")
    assert r.status_code == 200
    data = r.json()
    assert "builtin" in data
    assert "dynamic" in data


def test_api_models(client: TestClient):
    r = client.get("/api/models")
    assert r.status_code == 200
    data = r.json()
    assert "providers" in data
    # Single global registry: qualified default present, all entries qualified.
    assert "default" in data and "/" in data["default"]
    assert "all_models" in data
    assert all("/" in m for m in data["all_models"])
    assert data["default"] in data["all_models"]
    # Variant dropdown contract (model variants, 2026-11-30): per
    # harness, then per qualified id from all_models, a non-empty list.
    assert "variants" in data and isinstance(data["variants"], dict)
    all_set = set(data["all_models"])
    for _harness, per_model in data["variants"].items():
        for qualified_id, names in per_model.items():
            assert qualified_id in all_set
            assert isinstance(names, list) and names


def test_large_responses_are_gzipped_small_ones_are_not(client: TestClient):
    """Responses over 1 KB are compressed for a client that accepts gzip
    (a remote UI over a slow link); tiny ones are not worth it.

    /api/config is the probe because its size comes from the repo's own
    config pair; /api/models depends on the machine's model registry."""
    plain = client.get("/api/config", headers={"Accept-Encoding": "identity"})
    assert plain.status_code == 200
    assert plain.headers.get("content-encoding") is None
    assert len(plain.content) > 1024  # the probe is over the threshold
    big = client.get("/api/config", headers={"Accept-Encoding": "gzip"})
    assert big.status_code == 200
    assert big.headers.get("content-encoding") == "gzip"
    assert big.json() == plain.json()  # the client decodes it transparently
    small = client.get("/api/version", headers={"Accept-Encoding": "gzip"})
    assert small.status_code == 200
    assert small.headers.get("content-encoding") is None


def test_api_rules(client: TestClient):
    r = client.get("/api/rules")
    assert r.status_code == 200


def test_api_config(client: TestClient):
    r = client.get("/api/config")
    assert r.status_code == 200


def test_api_fs_drives(client: TestClient):
    r = client.get("/api/fs/drives")
    assert r.status_code == 200


def test_api_projects(client: TestClient):
    r = client.get("/api/projects")
    assert r.status_code == 200


def test_api_sessions(client: TestClient):
    r = client.get("/api/sessions")
    assert r.status_code == 200


def test_api_memory_banks(client: TestClient):
    r = client.get("/api/memory/banks")
    assert r.status_code == 200


def test_api_route_decision(client: TestClient):
    r = client.post("/api/route", json={"task": "build a REST API"})
    assert r.status_code == 200
    data = r.json()
    assert "agent" in data


def test_api_delegations_list(client: TestClient):
    r = client.get("/api/delegations")
    assert r.status_code == 200
    assert r.json() == {"delegations": []}


def test_api_v2_tasks_returns_delegation_id(client: TestClient):
    r = client.post("/api/v2/tasks", json={"task": "test", "agent": "backend"})
    assert r.status_code == 200
    data = r.json()
    assert "delegation_id" in data
    assert data["status"] == "queued"
    assert data["agent"] == "backend"


def test_api_v2_tasks_routes_when_no_agent(client: TestClient):
    r = client.post("/api/v2/tasks", json={"task": "fix a sql bug"})
    assert r.status_code == 200
    data = r.json()
    assert "delegation_id" in data


def test_api_delegation_get_unknown_returns_404(client: TestClient):
    r = client.get("/api/delegations/does-not-exist")
    assert r.status_code == 404


def test_legacy_tasks_endpoint_still_works(client: TestClient):
    """POST /api/tasks is the deprecated sync path; it must still return a result.

    The fixture stubs ``delegate_tool`` so the harness call returns
    immediately (success=False) instead of trying to spawn opencode.
    The endpoint shape (TaskResponse) is what we care about.
    """
    r = client.post("/api/tasks", json={"task": "x", "agent": "backend"})
    assert r.status_code == 200
    data = r.json()
    assert data["success"] is False
    assert "agent" in data and "task_id" in data
