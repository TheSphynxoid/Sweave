"""A deferred child inherits its PARENT's project, not the active one.

Incident (2026-10-03, session ``Sweave-20260927-160116-a03dec``): a chat
turn in the **Sweave** project deferred to ``backend-specialist`` and the
child landed in **EspritMarket**::

    child 45e900379d3d  project_name="EspritMarket"
    parent_task_id=chat-3c798a4aa246  chain_root_id=chat-3c798a4aa246

It was filed in ``EspritMarket/.sweave/delegations.json``, so with
``worktree_policy: none`` (where the project root *is* the working
directory) the specialist spent its whole turn inside an unrelated repo::

    bash: cd "C:\\Users\\user\\source\\repos\\Esprit-PIDEV-4SE1-2526-EspritMarket"
    bash: ls sweave 2>/dev/null; ls sweave-engine 2>/dev/null   # the Sweave repo

**The mechanism is a missing pin, not a wrong one.** The MCP ``defer``
tool posts ``{task, agent, parent_task_id}`` and no ``project_name``
(``sweave/mcp/__init__.py``), and ``POST /api/v2/tasks`` fell back to
``state.active_project_name()`` — so a child took the project that
happened to be *focused in the UI*, which has nothing to do with the
chain that spawned it. The parent is already looked up (across every
store) a few lines later, so the fix is ordering, not new logic.

Whichever project is active is a property of the *browser*, not of the
chain, so it must never decide where a delegation is filed.

Pre-existing (the fallback dates to M1.1 step 4, ``d55ea8d``), and in
the same family as the 2026-09-27 specialist-session leak: a runtime
fact landing on the wrong owner.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def client(monkeypatch, tmp_path: Path):
    """A real AppState (real JobRunner + DelegationManager) with
    ``Path.home`` redirected into tmp_path, so nothing touches the
    developer's real projects or worktrees."""
    from sweave.web import state as state_mod

    monkeypatch.setattr(
        Path, "home", classmethod(lambda cls: tmp_path)
    )
    original_build = state_mod.AppState.build

    @classmethod
    def build_with_stub_agents(cls, config_manager):
        state = original_build.__func__(cls, config_manager)
        state.dynamic_agents_path = tmp_path / "agents.yaml"

        from sweave.tools import DelegationResult

        class _StubDelegateTool:
            async def execute(self, agent, task, model=None, task_id=None):
                return DelegationResult(
                    success=True,
                    agent=agent,
                    task_id=task_id or "stub",
                    output="stub output",
                    error=None,
                )

        state.delegate_tool = _StubDelegateTool()
        return state

    monkeypatch.setattr(state_mod.AppState, "build", build_with_stub_agents)
    from sweave.web.server import app

    with TestClient(app) as c:
        yield c


def _mk_project(client: TestClient, name: str, tmp_path: Path) -> Path:
    path = tmp_path / name
    path.mkdir(parents=True, exist_ok=True)
    r = client.post("/api/projects", json={"name": name, "path": str(path)})
    assert r.status_code == 200, r.text
    return path


def _submit(client: TestClient, **body: Any):
    return client.post("/api/v2/tasks", json=body)


def _records(client: TestClient) -> dict[str, dict[str, Any]]:
    """Every filed delegation, keyed by id (the submit response carries
    only the id, so the project has to be read off the record)."""
    listed = client.get("/api/delegations").json()["delegations"]
    return {r["delegation_id"]: r for r in listed}


def test_defer_inherits_the_parents_project_not_the_active_one(
    client: TestClient, tmp_path: Path
):
    """The regression: a child of a chain in project A must be filed in
    A, whatever the UI has focused."""
    _mk_project(client, "alpha", tmp_path)
    _mk_project(client, "beta", tmp_path)

    # A chat turn in alpha, explicitly pinned (this is what the chat
    # loop's own submit does — the chain's project is known here).
    parent = _submit(
        client, task="drive", agent="orchestrator", project_name="alpha",
    ).json()["delegation_id"]

    # The UI is focused on beta. That is a property of the browser.
    assert client.post("/api/projects/beta/active").status_code == 200

    # The MCP defer tool sends no project_name at all.
    child = _submit(
        client, task="implement it", agent="backend-specialist",
        parent_task_id=parent,
    ).json()["delegation_id"]

    records = _records(client)
    assert records[child]["project_name"] == "alpha"
    assert records[parent]["project_name"] == "alpha"


def test_defer_child_is_stored_in_the_parents_store(
    client: TestClient, tmp_path: Path
):
    """Storage follows the project, so the worktree/cwd resolution the
    JobRunner does from the project's path is the right one. Before the
    fix the record lived in the focused project's store and the
    specialist ran in that repo's directory."""
    import json

    alpha = _mk_project(client, "alpha", tmp_path)
    _mk_project(client, "beta", tmp_path)

    parent = _submit(
        client, task="drive", agent="orchestrator", project_name="alpha",
    ).json()["delegation_id"]
    assert client.post("/api/projects/beta/active").status_code == 200
    child = _submit(
        client, task="implement it", agent="backend-specialist",
        parent_task_id=parent,
    ).json()["delegation_id"]

    alpha_store = alpha / ".sweave" / "delegations.json"
    assert alpha_store.exists(), "parent's project must hold the child's record"
    filed = {d["delegation_id"] for d in json.loads(
        alpha_store.read_text(encoding="utf-8"))["delegations"]}
    assert child in filed
    assert parent in filed


def test_top_level_submit_still_falls_back_to_the_active_project(
    client: TestClient, tmp_path: Path
):
    """Control: with no parent there is no chain to inherit, so the
    active project remains the right default. This is the behaviour the
    active-project fallback exists for — it is only wrong as a default
    for a CHILD."""
    _mk_project(client, "alpha", tmp_path)
    _mk_project(client, "beta", tmp_path)
    assert client.post("/api/projects/beta/active").status_code == 200

    top = _submit(client, task="standalone", agent="backend-specialist").json()
    assert _records(client)[top["delegation_id"]]["project_name"] == "beta"


def test_explicit_project_name_still_wins(client: TestClient, tmp_path: Path):
    """An explicit pin is the caller's decision and outranks both the
    parent and the active project."""
    _mk_project(client, "alpha", tmp_path)
    _mk_project(client, "beta", tmp_path)
    parent = _submit(
        client, task="drive", agent="orchestrator", project_name="alpha",
    ).json()["delegation_id"]
    assert client.post("/api/projects/beta/active").status_code == 200

    child = _submit(
        client, task="cross-project on purpose", agent="backend-specialist",
        parent_task_id=parent, project_name="beta",
    ).json()

    assert _records(client)[child["delegation_id"]]["project_name"] == "beta"
