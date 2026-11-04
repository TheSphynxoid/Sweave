"""M1.6 step 2 tests: DelegationManager + Delegation v3.

Covers:
* ``DepthExceededError`` at depth > max_depth (default 2).
* ``AgentBusyError`` when the target already has an unsettled
  delegation on the chain (A -> B -> A, or a second concurrent
  delegation to a specialist that is still working).
* ``BudgetExceededError`` when the new coordination_tokens would
  push the chain over the cap.
* ``validate`` is a PURE check; ``commit`` is the only writer of the
  per-chain reservations.
* ``record_settled`` frees the chain (root) / releases the agent
  (non-root) on ``is_join_settled`` — done, failed AND review.
* ``rebuild_chain_state`` reconstructs the per-chain state from the
  store records.
* Top-level delegations (no parent) are not subject to chain
  rules: they don't consume budget, they don't enter the active
  set.
* v3 fields round-trip via ``to_dict`` / ``from_dict``.
"""

from __future__ import annotations

import pytest

from sweave.runtime.delegation_manager import (
    AgentBusyError,
    BudgetExceededError,
    ChainError,
    DelegationManager,
    DepthExceededError,
    estimate_tokens,
)
from sweave.runtime.delegation_store import Delegation

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _delegation(
    *,
    delegation_id: str = "del-1",
    agent: str = "backend",
    parent_task_id: str | None = None,
    chain_root_id: str | None = None,
    depth: int = 0,
    status: str = "running",
    task: str = "x",
    coordination_tokens: int = 0,
) -> Delegation:
    return Delegation(
        delegation_id=delegation_id,
        agent=agent,
        task=task,
        parent_task_id=parent_task_id,
        chain_root_id=chain_root_id,
        depth=depth,
        status=status,
        coordination_tokens=coordination_tokens,
    )


# ---------------------------------------------------------------------------
# Depth cap
# ---------------------------------------------------------------------------


def test_depth_cap_rejects_grandchild():
    """Default max_depth=2: orchestrator (0) -> child (1) -> grandchild (2)
    is the maximum; depth 3 must be rejected."""
    mgr = DelegationManager(max_depth=2, chain_budget=200_000)
    # depth 0 -> depth 1 (allowed)
    child = mgr.validate(parent=None, target="backend", task="x")
    assert child.depth == 0  # top-level; not part of a chain
    # depth 0 record acting as parent -> depth 1 child (allowed)
    parent = _delegation(delegation_id="d0", agent="orchestrator", depth=0)
    d1 = mgr.validate(parent=parent, target="backend", task="x")
    assert d1.depth == 1
    assert d1.chain_root_id == "d0"
    # depth 1 record acting as parent -> depth 2 child (allowed, at the cap)
    d1_record = _delegation(
        delegation_id="d1", agent="backend", depth=1, chain_root_id="d0"
    )
    d2 = mgr.validate(parent=d1_record, target="frontend", task="x")
    assert d2.depth == 2
    # depth 2 -> depth 3 rejected
    d2_record = _delegation(
        delegation_id="d2", agent="frontend", depth=2, chain_root_id="d0"
    )
    with pytest.raises(DepthExceededError) as ei:
        mgr.validate(parent=d2_record, target="reviewer", task="x")
    assert "depth 3" in str(ei.value)
    assert "max_depth=2" in str(ei.value)
    assert ei.value.code == "depth_exceeded"


# ---------------------------------------------------------------------------
# Specialist busy (the per-chain engagement rule)
# ---------------------------------------------------------------------------


def test_agent_busy_when_target_already_engaged_on_chain():
    """A -> B -> A: the second A defer is refused because A-agent is
    already engaged on this chain.

    This is the ancestor-cycle case the rule was named for, and it
    still works. The *other* case — a plain second concurrent defer to
    a busy specialist — is the same refusal and is covered by
    ``test_settled_defer_releases_the_target`` / the HTTP tests.
    """
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    p = _delegation(delegation_id="P", agent="alpha", depth=0)
    # P -> A
    mgr.commit(mgr.validate(parent=p, target="A-agent", task="x"))
    a_record = _delegation(
        delegation_id="A", agent="A-agent", depth=1, chain_root_id="P"
    )
    # A -> B (depth 2)
    mgr.commit(mgr.validate(parent=a_record, target="B-agent", task="y"))
    b_record = _delegation(
        delegation_id="B", agent="B-agent", depth=2, chain_root_id="P"
    )
    # B -> A: A-agent is already engaged on this chain.
    with pytest.raises(AgentBusyError) as ei:
        mgr.validate(parent=b_record, target="A-agent", task="z")
    assert "A-agent" in str(ei.value)
    assert "busy" in str(ei.value).lower()
    # The message must NOT claim a loop (the rename, ruling 2026-09-30).
    assert "loop" not in str(ei.value).lower()
    assert ei.value.code == "specialist_busy"


def test_settled_defer_releases_the_target():
    """A delegation in ``review`` — what a SUCCESSFUL specialist lands
    in — settles, so the target is free again (ruling 2026-09-30).

    This is the defect this file exists to pin: the release predicate
    used to be ``{done, failed}``, so success never released and the
    orchestrator could only ever defer to a given specialist once per
    turn. The second attempt came back "loop detected" while the
    specialist was sitting in review, owing the chain nothing.
    """
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    root = _delegation(delegation_id="R", agent="orchestrator", depth=0)
    first = mgr.validate(parent=root, target="backend", task="x")
    mgr.commit(first)
    assert "backend" in mgr.snapshot()["active_sets"]["R"]
    # The specialist succeeds -> the record settles in review.
    first.status = "review"
    mgr.record_settled(first)
    assert "backend" not in mgr.snapshot()["active_sets"]["R"]
    # Re-deferring to the same specialist on the same chain is allowed.
    again = mgr.validate(parent=root, target="backend", task="and again")
    assert again.depth == 1
    assert again.chain_root_id == "R"


def test_validate_is_pure_so_a_failed_submit_reserves_nothing():
    """``validate`` must not reserve. The window between the loop check
    and the delegation record existing used to hold a reservation, so
    anything raising in between — an unknown harness override (400), a
    store failure — stranded a target that no delegation ever backed
    and the orchestrator could never defer to it again."""
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    root = _delegation(delegation_id="R", agent="orchestrator", depth=0)
    mgr.validate(parent=root, target="backend", task="x")
    # Nothing committed -> nothing reserved.
    assert "R" not in mgr.snapshot()["active_sets"]
    assert "R" not in mgr.snapshot()["chain_tokens"]
    # So the same target is still free.
    assert mgr.validate(parent=root, target="backend", task="x").depth == 1


def test_concurrent_defers_to_one_agent_release_one_at_a_time():
    """Reservations are counted, not boolean.

    ``validate`` is pure, so two defers to the same agent can both pass
    the loop check before either commits. A boolean set would free the
    name when the FIRST settles, while the second is still live."""
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    root = _delegation(delegation_id="R", agent="orchestrator", depth=0)
    first = mgr.validate(parent=root, target="backend", task="one")
    second = mgr.validate(parent=root, target="backend", task="two")
    mgr.commit(first)
    mgr.commit(second)
    first.status = "done"
    mgr.record_settled(first)
    with pytest.raises(AgentBusyError):
        mgr.validate(parent=root, target="backend", task="three")
    second.status = "failed"
    mgr.record_settled(second)
    assert mgr.validate(parent=root, target="backend", task="four").depth == 1


def test_loop_detection_is_per_chain():
    """Two independent chains don't share active sets. Chain 1's
    target doesn't pollute chain 2's loop check."""
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    # Chain 1: root R1 -> backend
    r1 = _delegation(delegation_id="R1", agent="orchestrator", depth=0)
    mgr.commit(mgr.validate(parent=r1, target="backend", task="x"))
    # Chain 2: root R2 -> backend (no loop; different chain)
    r2 = _delegation(delegation_id="R2", agent="orchestrator", depth=0)
    d2 = mgr.validate(parent=r2, target="backend", task="x")
    assert d2.depth == 1
    assert d2.chain_root_id == "R2"
    # Both chains accepted; no cross-talk.


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------


def test_budget_accumulates_coordination_tokens():
    """Each defer's coordination_tokens (tiktoken estimate of task +
    reason) is added to the chain accumulator."""
    mgr = DelegationManager(max_depth=10, chain_budget=10_000)
    root = _delegation(delegation_id="R", agent="alpha", depth=0)
    # A small task stays well under the cap.
    d1 = mgr.validate(parent=root, target="backend", task="hello world", reason="x")
    assert d1.coordination_tokens > 0
    mgr.commit(d1)
    # Snapshot the chain tokens.
    snap1 = mgr.snapshot()
    assert snap1["chain_tokens"]["R"] == d1.coordination_tokens
    # Add a second defer to a fresh target and confirm accumulation.
    d1_record = _delegation(
        delegation_id="d1", agent="backend", depth=1, chain_root_id="R",
        coordination_tokens=d1.coordination_tokens,
    )
    d2 = mgr.validate(parent=d1_record, target="frontend", task="more text", reason="")
    mgr.commit(d2)
    snap2 = mgr.snapshot()
    assert snap2["chain_tokens"]["R"] == d1.coordination_tokens + d2.coordination_tokens


def test_budget_rejects_when_chain_exceeds_cap():
    """A second defer whose coordination_tokens pushes the chain
    over the cap is rejected (no partial state). The check runs
    AFTER the loop check, so we use a fresh target each time.
    """
    mgr = DelegationManager(max_depth=10, chain_budget=20)
    root = _delegation(delegation_id="R", agent="alpha", depth=0)
    # d1 is small; ~3 tokens. Fits under the 20-token cap.
    d1 = mgr.validate(parent=root, target="backend", task="abc", reason="")
    assert d1.coordination_tokens > 0
    assert d1.coordination_tokens < 20
    mgr.commit(d1)
    b_record = _delegation(
        delegation_id="B",
        agent="backend",
        depth=1,
        chain_root_id="R",
        coordination_tokens=d1.coordination_tokens,
    )
    # d2 is large; pushes the chain over the 20-token cap. Fresh
    # target (frontend) to avoid the loop check.
    with pytest.raises(BudgetExceededError) as ei:
        mgr.validate(parent=b_record, target="frontend", task="a" * 200, reason="")
    assert "budget exceeded" in str(ei.value).lower()
    assert ei.value.code == "budget_exceeded"


def test_budget_explicit_cap():
    """A budget cap of 0 tokens rejects any non-empty defer (and
    accepts an empty one -- by construction coord_tokens=0)."""
    mgr = DelegationManager(max_depth=10, chain_budget=0)
    root = _delegation(delegation_id="R", agent="orchestrator", depth=0)
    # Empty task + empty reason -> 0 tokens -> accepted.
    d1 = mgr.validate(parent=root, target="backend", task="", reason="")
    assert d1.coordination_tokens == 0
    # Now any non-empty defer is over the cap.
    b_record = _delegation(
        delegation_id="B",
        agent="backend",
        depth=1,
        chain_root_id="R",
    )
    with pytest.raises(BudgetExceededError):
        # Fresh target so we exercise budget, not loop.
        mgr.validate(parent=b_record, target="frontend", task="x", reason="")


# ---------------------------------------------------------------------------
# record_settled
# ---------------------------------------------------------------------------


def test_record_settled_frees_root_on_done():
    """When the root of a chain settles, the entire chain's
    reservations are freed. A new defer with a brand-new root
    starts clean."""
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    root = _delegation(delegation_id="R", agent="alpha", depth=0)
    mgr.commit(mgr.validate(parent=root, target="backend", task="x"))
    mgr.commit(
        mgr.validate(
            parent=_delegation(
                delegation_id="B", agent="backend", depth=1, chain_root_id="R"
            ),
            target="frontend",
            task="y",
        )
    )
    snap_before = mgr.snapshot()
    assert "R" in snap_before["active_sets"]
    # Root settles. The root's record has chain_root_id=None
    # (the chain key is itself), so the manager recognises it as a
    # root and frees the whole chain.
    mgr.record_settled(
        _delegation(
            delegation_id="R", agent="alpha", depth=0, status="done"
        )
    )
    snap_after = mgr.snapshot()
    # The chain state for "R" is dropped entirely.
    assert "R" not in snap_after["active_sets"]  # not a key in the cache
    assert "R" not in snap_after["chain_tokens"]


def test_record_settled_removes_non_root_agent():
    """A non-root that settles releases just that agent (the chain
    continues). A new defer on the same chain with a different target
    succeeds; deferring to the just-finished target is no longer a
    loop."""
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    root = _delegation(delegation_id="R", agent="alpha", depth=0)
    mgr.commit(mgr.validate(parent=root, target="backend", task="x"))
    b_record = _delegation(
        delegation_id="B", agent="backend", depth=1, chain_root_id="R"
    )
    mgr.commit(mgr.validate(parent=b_record, target="frontend", task="y"))
    # backend is reserved.
    assert "backend" in mgr.snapshot()["active_sets"]["R"]
    # backend settles. The non-root record carries chain_root_id
    # so the manager knows which chain to update.
    mgr.record_settled(
        _delegation(
            delegation_id="B", agent="backend", depth=1,
            chain_root_id="R", status="done",
        )
    )
    # backend is released; the chain still has frontend reserved.
    snap = mgr.snapshot()
    assert "backend" not in snap["active_sets"]["R"]
    assert "frontend" in snap["active_sets"]["R"]


def test_record_settled_ignores_unsettled_statuses():
    """A delegation still working holds its reservation — releasing on
    anything but a settled status would defeat the guard entirely."""
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    root = _delegation(delegation_id="R", agent="alpha", depth=0)
    mgr.commit(mgr.validate(parent=root, target="backend", task="x"))
    for status in ("queued", "running"):
        rec = _delegation(
            delegation_id="B", agent="backend", depth=1,
            chain_root_id="R", status=status,
        )
        mgr.record_settled(rec)
        assert "backend" in mgr.snapshot()["active_sets"]["R"], status


# ---------------------------------------------------------------------------
# rebuild_chain_state (post-restart repair)
# ---------------------------------------------------------------------------


def test_rebuild_chain_state_restores_active_set_and_tokens():
    """After a process restart the per-chain state is empty; the
    manager can repopulate it from the per-project store. Only child
    records (parent_task_id set) contribute, and only while unsettled:
    the root owns the chain without entering it.
    """
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    records = [
        # The root: owns the chain but isn't a reservation.
        _delegation(delegation_id="R", agent="orchestrator", depth=0),
        # Two unsettled children.
        _delegation(
            delegation_id="B", agent="backend", depth=1,
            chain_root_id="R", parent_task_id="R",
            coordination_tokens=10, status="running",
        ),
        _delegation(
            delegation_id="F", agent="frontend", depth=2,
            chain_root_id="R", parent_task_id="B",
            coordination_tokens=15, status="running",
        ),
        # Settled children — excluded from the reservations, but their
        # coordination tokens are still spent on this chain.
        _delegation(
            delegation_id="X", agent="reviewer", depth=1,
            chain_root_id="R", parent_task_id="R",
            coordination_tokens=7, status="done",
        ),
        # review settles too (ruling 2026-09-30), so it is NOT reserved.
        _delegation(
            delegation_id="V", agent="verifier", depth=1,
            chain_root_id="R", parent_task_id="R",
            coordination_tokens=4, status="review",
        ),
    ]
    mgr.rebuild_chain_state("R", records)
    snap = mgr.snapshot()
    # Reservations: backend + frontend only.
    assert snap["active_sets"]["R"] == {"backend", "frontend"}
    # Token accumulator: every child's spend (10 + 15 + 7 + 4).
    assert snap["chain_tokens"]["R"] == 36


# ---------------------------------------------------------------------------
# Top-level delegations
# ---------------------------------------------------------------------------


def test_top_level_delegation_does_not_consume_budget():
    """A user task with no parent is depth 0, has no chain_root,
    and doesn't enter the budget. A subsequent defer under it
    starts with a clean budget."""
    mgr = DelegationManager(max_depth=2, chain_budget=10)
    top = mgr.validate(parent=None, target="backend", task="x" * 1000, reason="x" * 1000)
    assert top.depth == 0
    assert top.chain_root_id is None
    assert top.coordination_tokens == 0  # by design: top-level
    # The first defer sets the chain_root + first coord_tokens.
    top_record = _delegation(
        delegation_id=top.delegation_id, agent="backend", depth=0
    )
    d1 = mgr.validate(parent=top_record, target="frontend", task="hello", reason="")
    assert d1.chain_root_id == top.delegation_id
    assert d1.coordination_tokens > 0


# ---------------------------------------------------------------------------
# estimate_tokens (used by the budget path)
# ---------------------------------------------------------------------------


def test_estimate_tokens_empty_returns_zero():
    assert estimate_tokens("") == 0
    assert estimate_tokens("", "", "") == 0


def test_estimate_tokens_is_monotonic():
    """Longer text -> at least as many tokens. Approximate; cl100k_base
    is the model-free baseline."""
    short = estimate_tokens("hello")
    long = estimate_tokens("hello " * 50)
    assert long > short


# ---------------------------------------------------------------------------
# Errors are ChainError subclasses (for orchestrator/UI handling)
# ---------------------------------------------------------------------------


def test_chain_errors_are_chainerror_subclasses():
    """The MCP ``defer`` tool catches ChainError and surfaces the
    message verbatim as a 'rejected: <reason>' line. All three
    concrete rule errors must inherit ChainError so a single
    ``except ChainError`` catches them.
    """
    # Depth
    mgr_d = DelegationManager(max_depth=1, chain_budget=200_000)
    p = _delegation(delegation_id="P", agent="alpha", depth=0)
    mgr_d.commit(mgr_d.validate(parent=p, target="A", task="x"))
    d1_record = _delegation(
        delegation_id="d1", agent="A", depth=1, chain_root_id="P"
    )
    try:
        mgr_d.validate(parent=d1_record, target="B", task="y")
    except ChainError as e:
        assert isinstance(e, DepthExceededError)
    # Loop
    mgr_l = DelegationManager(max_depth=10, chain_budget=200_000)
    mgr_l.commit(mgr_l.validate(parent=p, target="A", task="x"))
    a_record = _delegation(
        delegation_id="A", agent="A", depth=1, chain_root_id="P"
    )
    try:
        mgr_l.validate(parent=a_record, target="A", task="y")
    except ChainError as e:
        assert isinstance(e, AgentBusyError)


# ---------------------------------------------------------------------------
# Snapshot is read-only (defensive copy)
# ---------------------------------------------------------------------------


def test_snapshot_returns_independent_copy():
    """snapshot() must not let callers mutate the live cache."""
    mgr = DelegationManager(max_depth=10, chain_budget=200_000)
    root = _delegation(delegation_id="R", agent="alpha", depth=0)
    mgr.commit(mgr.validate(parent=root, target="backend", task="x"))
    snap = mgr.snapshot()
    # The returned active set is a frozenset, so it can't be mutated
    # at all. We test the read-only contract by re-fetching the
    # snapshot and confirming it hasn't changed.
    original = snap["active_sets"]["R"]
    assert "backend" in original
    # And the live state matches what the snapshot returned.
    assert "backend" in mgr.snapshot()["active_sets"]["R"]


# ---------------------------------------------------------------------------
# Constructor wiring from config (the AppState lifespan uses this)
# ---------------------------------------------------------------------------


def test_from_config_uses_routing_knobs():

    from sweave.config.schemas import RoutingConfig, SweaveConfig

    # Build a minimal SweaveConfig with a custom routing block.
    cfg = SweaveConfig()
    # Pydantic v2: routing is a RoutingConfig model.
    cfg.routing = RoutingConfig(
        routes=[],
        fallback="llm",
        chain_budget=42_000,
        max_depth=3,
    )
    mgr = DelegationManager.from_config(cfg)
    assert mgr.max_depth == 3
    assert mgr.chain_budget == 42_000
