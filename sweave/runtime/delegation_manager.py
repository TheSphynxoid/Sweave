"""DelegationManager (M1.6 step 2).

The runtime's gate for the deferral chain. Every child delegation
submitted via the MCP ``defer`` tool (or the v2 task API with a
``parent_task_id``) flows through :meth:`DelegationManager.validate`
before reaching the JobRunner.

Three rules, in this order (first failure short-circuits):
  1. **Depth cap** (``routing.max_depth``, default 2). Orchestrator
     delegations have depth 0; a defer child has depth 1; a grandchild
     is depth 2. ``parent.depth + 1 > max_depth`` -> reject.
  2. **One engagement per specialist per chain** (was named "loop
     detect"). The new target must not already have an UNSETTLED
     delegation on this chain. Per chain_root_id in-memory
     (per-process); released when the delegation settles.
  3. **Budget** (``routing.chain_budget``, default 200K coordination
     tokens). The new delegation's ``coordination_tokens`` (tiktoken
     estimate of the defer payload + parent chain turn summaries)
     plus the chain accumulator must stay under the cap.

**Rule 2 is not a cycle detector, and the rename is the fix** (ruling
2026-09-30). The check is "is this agent name already engaged on this
chain", a flat set, not "is this an ancestor of me". Two consequences,
only one of which the old name described:

* It DOES catch ancestor cycles (A -> B -> A), because an ancestor is
  by definition unsettled while you run under it. That is a corollary.
* It also refuses a SECOND concurrent delegation to one specialist,
  which is not a cycle at all. The old message asserted a loop that
  did not exist and the MCP contract told the orchestrator to "pick
  another target", teaching it to avoid a specialist that was merely
  busy. Hence ``AgentBusyError`` / ``specialist_busy``.

At the shipped ``max_depth=2`` the depth cap makes a 3-cycle
unreachable before rule 2 can see it (verified: ``A->B->A`` returns
``depth_exceeded`` at 2, ``loop_detected`` only from 3), so rule 2 was
in practice a concurrency limit wearing a cycle detector's name.

**The real cycle check** — ``target in ancestor_path(parent)``, which
permits parallel fan-out to one specialist — is deliberately NOT
implemented. It cannot work alone: a specialist's durable conversation
is one per ``(Session, specialist)`` (``Session.specialist_sessions``,
keyed by name only), so two concurrent same-agent delegations would
resolve to the SAME engine session and the second would die with
``engine_failed_before_work: turn_active`` (observed live). Parallel
fan-out needs per-run conversations first — i.e. the ephemeral-run
ruling in ``docs/SUBAGENT_TEMPLATES_PLAN.md``, still unlocked. That plan
also explicitly rejected a spawn path that forks "past the
DelegationManager gates", so weakening rule 2 ahead of it would reopen
a hole on purpose.

**Check, then commit.** :meth:`validate` is a PURE check — it reads
the per-chain state and returns the record that *would* be created,
without touching anything. :meth:`commit` is the single writer of that
state and takes the record :meth:`validate` returned, so the agent
name and the token count cannot drift from what was checked. A caller
therefore holds no reservation while the submission is still in
flight: if the submit raises, there is nothing to unwind (this was a
real leak — a rejected harness override, or a store failure between
validate and submit, left the target reserved with no delegation
behind it, and the orchestrator could never defer to it again).

**Settled means settled** (``review`` counts, ruling 2026-09-30). The
release predicate is ``is_join_settled`` — the SAME rule the synthesis
join and the parent gate use — not a private ``{done, failed}``. A
successful delegation lands in ``review``, so the old vocabulary meant
success NEVER released: one defer per specialist per turn, refused as
"loop detected" while nothing was looping.

The budget counts **coordination traffic only** by design (see plan
§Rulings): the opencode v2 stream exposes no per-turn token count, so
specialist-internal usage is opaque. The cap targets runaway
*coordination*, not work quality.

Usage::

    from sweave.runtime.delegation_manager import DelegationManager

    mgr = DelegationManager(
        max_depth=cm.routing.max_depth,
        chain_budget=cm.routing.chain_budget,
    )
    try:
        new_delegation = mgr.validate(parent, target, task, reason)
    except ChainError as e:
        # surface as a 4xx to the MCP caller
        ...
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterable
from typing import Any

import tiktoken

from sweave.config.schemas import SweaveConfig
from sweave.runtime.delegation_store import Delegation, is_join_settled

logger = logging.getLogger(__name__)


class ChainError(Exception):
    """Base class for chain-rule violations. Subclasses set the
    specific ``code`` so the MCP tool can pick the right wording
    ('rejected: <reason>')."""


class DepthExceededError(ChainError):
    code = "depth_exceeded"


class AgentBusyError(ChainError):
    """The target already has an unsettled delegation on this chain.

    Renamed from ``LoopDetectedError`` (2026-09-30): the check is a
    flat per-chain set of engaged agent names, so the common case is
    not a cycle at all — it is a specialist that is still working.
    """

    code = "specialist_busy"


class BudgetExceededError(ChainError):
    code = "budget_exceeded"


# Lazily-instantiated encoder (cl100k_base is a stable choice that
# works for most modern models; we don't claim it matches a specific
# model — it's an estimate).
_encoder: tiktoken.Encoding | None = None
_encoder_lock = threading.Lock()


def _get_encoder() -> tiktoken.Encoding:
    global _encoder
    if _encoder is None:
        with _encoder_lock:
            if _encoder is None:
                _encoder = tiktoken.get_encoding("cl100k_base")
    return _encoder


def estimate_tokens(*texts: str) -> int:
    """Return the tiktoken estimate of total tokens for the given
    texts. Empty inputs return 0.

    Used for coordination budget accounting; the estimate is
    intentionally approximate (cl100k_base; cheap; no model
    fingerprint required).
    """
    if not texts:
        return 0
    enc = _get_encoder()
    return sum(len(enc.encode(t or "")) for t in texts)


class DelegationManager:
    """Per-process chain validator for the deferral tree.

    Holds two per-``chain_root_id`` maps (live delegations only):
    * **active counts**: agent name -> how many delegations to that
      agent are unsettled on this chain (the specialist-busy rule).
      Counted, not boolean, because two live delegations to one agent
      (a fix round while the original still awaits review) are two
      reservations and must both release before the name is free again.
    * **token accumulator**: coordination tokens committed on this
      chain so far.

    Both are in-memory and **per-process**: a restart empties them
    (the per-project delegation store is the durable record, and
    :meth:`rebuild_chain_state` can repopulate them from it — it is
    a repair tool, not an automatic step). The state only ever moves
    through :meth:`commit` (add) and :meth:`record_settled` (remove),
    so a reservation exists if and only if a delegation record does.
    """

    def __init__(self, max_depth: int = 2, chain_budget: int = 200_000) -> None:
        self.max_depth = max_depth
        self.chain_budget = chain_budget
        self._active_counts: dict[str, dict[str, int]] = {}
        self._chain_tokens: dict[str, int] = {}
        self._lock = threading.Lock()

    # -- public API ----------------------------------------------------

    def validate(
        self,
        parent: Delegation | None,
        target: str,
        task: str,
        reason: str = "",
    ) -> Delegation:
        """Check a defer and return the new (unpersisted) Delegation.

        **Pure** — it reads the per-chain state and mutates nothing.
        Call :meth:`commit` with the result once the delegation record
        actually exists.

        ``parent`` is the orchestrator's own delegation when
        ``target`` is the first defer in a chain; ``None`` means
        "no parent" (a top-level user task, not a defer).

        Raises:
          * ``DepthExceededError`` if parent.depth + 1 > max_depth
          * ``AgentBusyError`` if target already has an unsettled
            delegation on this chain (which includes ancestor cycles)
          * ``BudgetExceededError`` if the new chain tokens would
            exceed the cap
        """
        with self._lock:
            depth = (parent.depth + 1) if parent is not None else 0
            if depth > self.max_depth:
                raise DepthExceededError(
                    f"depth {depth} exceeds max_depth={self.max_depth} "
                    f"(parent depth={parent.depth if parent else 'None'})"
                )

            chain_root_id = (
                parent.chain_root_id if (parent and parent.chain_root_id) else (
                    parent.delegation_id if parent else None
                )
            )
            # Top-level delegations (no parent) carry chain_root_id=None
            # and don't participate in the chain state; they're the
            # user-initiated root and not subject to chain rules.
            # coordination_tokens=0 by design: the cap bounds the
            # *coordination* traffic between defer hops, not the
            # orchestrator's first turn (which is the user's task
            # and isn't a defer). The first defer under a top-level
            # delegation establishes the chain budget.
            if chain_root_id is None:
                return self._build_new(
                    parent=parent,
                    target=target,
                    task=task,
                    reason=reason,
                    depth=0,
                    chain_root_id=None,
                    coordination_tokens=0,
                )

            # One engagement per specialist per chain. A settled
            # delegation (done / failed / review) holds no reservation,
            # so the target is free again — that is what makes "one
            # defer per specialist" false. An unsettled one blocks a
            # second concurrent delegation, and (as a corollary) any
            # ancestor cycle, since an ancestor is unsettled by
            # definition while you run under it.
            active = self._active_counts.get(chain_root_id, {})
            if active.get(target, 0) > 0:
                raise AgentBusyError(
                    f"specialist busy: '{target}' already has an unsettled "
                    f"delegation on this chain — a chain runs one "
                    f"delegation per specialist at a time "
                    f"(chain_root_id={chain_root_id}, "
                    f"engaged={sorted(n for n, c in active.items() if c)}). "
                    f"End your turn and follow up once it settles, or pick "
                    f"another target."
                )

            # Budget
            new_tokens = estimate_tokens(task, reason)
            current = self._chain_tokens.get(chain_root_id, 0)
            if current + new_tokens > self.chain_budget:
                raise BudgetExceededError(
                    f"chain budget exceeded: current={current} + new={new_tokens} "
                    f"> chain_budget={self.chain_budget} (chain_root_id={chain_root_id})"
                )

            return self._build_new(
                parent=parent,
                target=target,
                task=task,
                reason=reason,
                depth=depth,
                chain_root_id=chain_root_id,
                coordination_tokens=new_tokens,
            )

    def commit(self, checked: Delegation) -> None:
        """Record *checked* (a record :meth:`validate` returned) as a
        live delegation on its chain.

        The single writer of the per-chain state. Called only after the
        delegation record exists, so the caches cannot name a target
        that no delegation backs. A top-level delegation (no chain)
        is a no-op.

        The chain's token accumulator is NOT freed when a chain goes
        quiet — a chain's budget is the chain's; only the root
        settling ends it (see :meth:`record_settled`).
        """
        chain_root_id = checked.chain_root_id
        if not chain_root_id:
            return
        with self._lock:
            counts = self._active_counts.setdefault(chain_root_id, {})
            counts[checked.agent] = counts.get(checked.agent, 0) + 1
            self._chain_tokens[chain_root_id] = (
                self._chain_tokens.get(chain_root_id, 0) + checked.coordination_tokens
            )

    def record_settled(self, delegation: Delegation) -> None:
        """Release *delegation*'s reservation because it settled.

        Settled is ``is_join_settled`` — ``done``, ``failed`` OR
        ``review`` (ruling 2026-09-30). That last one is the whole
        point: a successful delegation lands in ``review``, so under
        the old ``{done, failed}`` rule success never released and the
        orchestrator could only ever defer to a given specialist once
        per turn. ``review`` awaits a human promotion, and it owes no
        more work to the chain — the same reason the join treats it as
        settled.

        The **root** settling frees the whole chain (no more defers
        are possible on it). A non-root releases only its own name,
        counted, so a sibling delegation to the same agent stays
        blocked until it settles too.
        """
        if not is_join_settled(delegation.status):
            return
        with self._lock:
            # chain_root_id is None for top-level roots; in that
            # case the delegation IS the root. Otherwise the root is
            # identified by the chain_root_id field; the delegation is
            # the root iff its id == chain_root_id.
            chain_root_id = delegation.chain_root_id or delegation.delegation_id
            is_root = (
                chain_root_id == delegation.delegation_id
                and delegation.parent_task_id is None
            )
            if is_root:
                # Root settled: chain is over.
                self._active_counts.pop(chain_root_id, None)
                self._chain_tokens.pop(chain_root_id, None)
                return
            counts = self._active_counts.get(chain_root_id)
            if counts is None:
                return
            remaining = counts.get(delegation.agent, 0) - 1
            if remaining > 0:
                counts[delegation.agent] = remaining
            else:
                counts.pop(delegation.agent, None)

    def rebuild_chain_state(
        self, chain_root_id: str, records: Iterable[Delegation]
    ) -> None:
        """Repopulate the per-chain state for *chain_root_id* from
        *records* — the durable per-project store.

        A **repair tool, not an automatic step**: the caches are
        per-process, so a restart empties them and the loop/budget
        checks that follow run against an empty chain until someone
        calls this. Nothing in the request path does.

        Only **child records** (those with a non-null
        ``parent_task_id``) contribute, and only while they are
        unsettled: the root owns the chain without entering it (the
        orchestrator is the caller, not a defer target, and the root's
        coordination_tokens are not the cost the cap is bounding).
        """
        with self._lock:
            counts: dict[str, int] = {}
            tokens = 0
            for r in records:
                if not r.parent_task_id:
                    continue
                tokens += r.coordination_tokens
                if is_join_settled(r.status):
                    continue
                if r.agent:
                    counts[r.agent] = counts.get(r.agent, 0) + 1
            self._active_counts[chain_root_id] = counts
            self._chain_tokens[chain_root_id] = tokens

    def snapshot(self) -> dict[str, Any]:
        """Read-only view of the per-chain state (tests + the Children
        tab's optional "chain status" indicator).

        Returns a deep copy: callers cannot mutate the live state. The
        active counts are projected back to the plain set of reserved
        agent names (anything with a non-zero count) so callers keep
        comparing against ``{"backend", "frontend"}``.
        """
        with self._lock:
            return {
                "active_sets": {
                    k: frozenset(n for n, c in v.items() if c > 0)
                    for k, v in self._active_counts.items()
                },
                "chain_tokens": dict(self._chain_tokens),
            }


    # -- helpers --------------------------------------------------------

    def _build_new(
        self,
        *,
        parent: Delegation | None,
        target: str,
        task: str,
        reason: str,
        depth: int,
        chain_root_id: str | None,
        coordination_tokens: int,
    ) -> Delegation:
        """Construct the new (unpersisted) Delegation record. The
        caller (JobRunner integration in step 3) is responsible for
        persisting via the per-project store.
        """
        manifest: dict[str, Any] | None = None
        if reason:
            manifest = {"intent": reason, "source": "orchestrator_defer"}
        return Delegation(
            agent=target,
            task=task,
            model=parent.model if parent is not None else "",
            parent_task_id=parent.delegation_id if parent is not None else None,
            depth=depth,
            chain_root_id=chain_root_id,
            coordination_tokens=coordination_tokens,
            manifest=manifest,
        )

    @classmethod
    def from_config(cls, config: SweaveConfig) -> DelegationManager:
        """Build a manager from the loaded config. The plan's defaults
        (depth=2, budget=200K) come from
        ``SweaveConfig.routing.max_depth`` / ``chain_budget``.
        """
        routing = config.routing
        return cls(max_depth=routing.max_depth, chain_budget=routing.chain_budget)
