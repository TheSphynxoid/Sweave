"""Chain reservations: who reserves, who releases (ruling 2026-09-30).

Two related defects, both fixed in one change.

**The release predicate.** The chain guard reserved a specialist name
inside ``validate`` and released it only from ``JobRunner._transition``
— and only for ``{done, failed}``. Two consequences, both real:

* **Success never released.** A successful delegation lands in
  ``review`` (``job_runner.py``: ``final_status = "review"``), so it
  held its reservation until the process died. The orchestrator could
  defer to a given specialist **once per turn**; the second attempt
  came back ``409 rejected`` while the specialist was sitting in
  review, owing the chain nothing. Failure released fine — so the leak
  looked like it was on the error path when it was on the *success*
  path, and only reproduced when one turn needed the same specialist
  twice (which is why the review backstop is where it surfaced).

* **A reservation could outlive its delegation.** ``validate``
  reserved before the record existed, so anything raising in between
  (an unknown harness override -> 400, a store failure) stranded a
  target no delegation ever backed.

**The name.** The limit itself stays (one unsettled delegation per
specialist per chain) but is no longer called "loop detected": the
check is a flat per-chain set of engaged agent names, not an ancestor
walk, so the common refusal is a *busy specialist*, not a cycle. At
the shipped ``max_depth=2`` the depth cap makes a 3-cycle unreachable
before this rule can see it. See the module docstring of
``runtime/delegation_manager.py``.

These tests cover the *wiring* between those pieces, which the manager
unit tests cannot see on their own, plus the honesty of the refusal
the orchestrator is handed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

# ---------------------------------------------------------------------------
# JobRunner._transition releases on every settled status
# ---------------------------------------------------------------------------


class _StoreStub:
    def __init__(self) -> None:
        self.updates: list[dict[str, Any]] = []

    async def update(self, delegation_id: str, **fields: Any) -> None:
        self.updates.append({"delegation_id": delegation_id, **fields})


class _TraceStub:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def append(self, event: str, data: dict[str, Any]) -> None:
        self.events.append((event, data))


def _runner_with(mgr):
    """A JobRunner carrying only what ``_transition`` touches."""
    from sweave.runtime.job_runner import JobRunner

    return JobRunner(
        delegate_tool=None,
        delegation_stores=None,
        delegation_manager=mgr,
    )


@pytest.mark.parametrize(
    "status", ["done", "failed", "review"]
)
@pytest.mark.asyncio
async def test_transition_to_a_settled_status_releases_the_reservation(status: str):
    """The whole fix hinges on this gate: ``_transition`` releasing on
    ``review`` as well as the two terminal statuses. Under the old
    ``{done, failed}`` predicate the ``review`` case silently kept the
    reservation — the success-path leak."""
    from sweave.runtime.delegation_manager import DelegationManager
    from sweave.runtime.delegation_store import Delegation

    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    runner = _runner_with(mgr)

    parent = Delegation(delegation_id="R", agent="orchestrator", depth=0)
    child = mgr.validate(parent=parent, target="backend", task="do the work")
    mgr.commit(child)
    assert "backend" in mgr.snapshot()["active_sets"]["R"]

    real_child = Delegation(
        delegation_id="c1",
        agent="backend",
        task="do the work",
        parent_task_id="R",
        chain_root_id="R",
        depth=1,
        status="running",
    )
    store, trace = _StoreStub(), _TraceStub()
    await runner._transition(real_child, store, trace, status)

    assert "backend" not in mgr.snapshot()["active_sets"]["R"], (
        f"status={status!r} must release the reservation"
    )
    # And the orchestrator can defer to it again on the same chain.
    assert mgr.validate(parent=parent, target="backend", task="more work").depth == 1


@pytest.mark.asyncio
async def test_transition_to_an_unsettled_status_keeps_the_reservation():
    """The gate must not over-release: ``running`` is not settled."""
    from sweave.runtime.delegation_manager import DelegationManager
    from sweave.runtime.delegation_store import Delegation

    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    runner = _runner_with(mgr)

    parent = Delegation(delegation_id="R", agent="orchestrator", depth=0)
    mgr.commit(mgr.validate(parent=parent, target="backend", task="x"))
    real_child = Delegation(
        delegation_id="c1",
        agent="backend",
        task="x",
        parent_task_id="R",
        chain_root_id="R",
        depth=1,
        status="queued",
    )
    await runner._transition(real_child, _StoreStub(), _TraceStub(), "running")
    assert "backend" in mgr.snapshot()["active_sets"]["R"]
    with pytest.raises(Exception):
        mgr.validate(parent=parent, target="backend", task="y")


# ---------------------------------------------------------------------------
# HTTP surface: POST /api/v2/tasks
# ---------------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch, tmp_path: Path) -> TestClient:
    """A real AppState (real JobRunner + real DelegationManager) with
    ``Path.home`` redirected into tmp_path, so no delegation touches the
    developer's real projects or worktrees."""
    from sweave.web import state as state_mod

    monkeypatch.setattr(
        Path, "home", classmethod(lambda cls: tmp_path)
    )
    from tests.jobs import park_background_jobs

    park_background_jobs(monkeypatch)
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


def _submit(client: TestClient, **body: Any):
    return client.post("/api/v2/tasks", json=body)


def test_rejected_submit_reserves_nothing(client: TestClient):
    """A 400 raised AFTER the loop check must not strand a reservation.

    ``_validate_harness_override`` runs while building the ``submit``
    call, i.e. after ``validate`` passed. Under the old shape the target
    was already reserved, so this typo cost the orchestrator that
    specialist for the rest of the turn (and of the process)."""
    parent = _submit(client, task="p", agent="backend").json()["delegation_id"]
    bad = _submit(
        client,
        task="c",
        agent="backend",
        parent_task_id=parent,
        harness="not-a-real-harness",
    )
    assert bad.status_code == 400
    # The same target is immediately usable — nothing was reserved.
    ok = _submit(
        client, task="c", agent="backend", parent_task_id=parent
    )
    assert ok.status_code == 200, ok.text


def test_settled_specialist_can_be_deferred_to_again(client: TestClient):
    """The reported symptom, at the HTTP surface: one defer per
    specialist per turn.

    A live reservation blocks the second defer (409 specialist_busy —
    that limit is correct and stays, under its honest name). Once the
    delegation settles, the same specialist is available again."""
    parent = _submit(client, task="p", agent="backend").json()["delegation_id"]
    first = _submit(
        client, task="first", agent="backend", parent_task_id=parent
    )
    assert first.status_code == 200
    child_id = first.json()["delegation_id"]

    # Still unsettled -> refused, and the refusal must not blame a loop.
    blocked = _submit(
        client, task="second", agent="backend", parent_task_id=parent
    )
    assert blocked.status_code == 409
    detail = blocked.json()["detail"]
    assert "rejected: specialist busy" in detail
    assert "loop" not in detail.lower()

    # Settle it (as a finished delegation settles) and retry.
    _settle(client, child_id, "review")
    allowed = _submit(
        client, task="second", agent="backend", parent_task_id=parent
    )
    assert allowed.status_code == 200, allowed.text


def _settle(client: TestClient, delegation_id: str, status: str) -> None:
    """Release *delegation_id*'s chain reservation, as a settled
    delegation does.

    Only the release half is reproduced: the guard reads its own
    in-memory state, never the store, so writing ``status`` to the
    record would prove nothing extra. The status write + release pair
    is exactly what ``JobRunner._transition`` performs, and the
    ``_transition`` tests above pin that it fires on ``review``.
    """
    from sweave.web.routers.delegations import _all_stores

    state = client.app.state.app_state
    record = None
    for store in _all_stores(state):
        record = store.get(delegation_id)
        if record is not None:
            break
    assert record is not None, f"no record for {delegation_id}"
    record.status = status
    state.delegation_manager.record_settled(record)


class TestLifespanWiring:
    def test_production_job_runner_holds_the_route_manager(
        self, client: TestClient
    ):
        """The JobRunner the lifespan builds must hold the SAME
        DelegationManager the routes read (``state.delegation_manager``).

        2026-10-06 audit: the runner was constructed ~215 lines before
        the manager was assigned, so it held ``None`` for the life of
        the process — every defer committed a reservation via the
        routes and nothing ever released it (specialist-busy 409s
        until restart), while every direct-constructed test runner was
        correctly wired and green. No test asserted the production
        wiring itself; this one does."""
        state = client.app.state.app_state
        assert state.delegation_manager is not None
        assert state.job_runner is not None
        assert (
            state.job_runner.delegation_manager is state.delegation_manager
        )
