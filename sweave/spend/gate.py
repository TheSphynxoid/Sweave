"""The spend gate: the one owner of the go / wait / halt verdict.

Question: before a provider call, may this delegation spend? Consumers:
the engine's pre-call check (``POST /api/engine/spend-gate``) and the
opencode backstop. Inputs: the spend meter (facts + figures), the
``spend:`` config (global-only), the run's root Session (per-run
arm/override) and the EscalationStore (the run's keep/stop question).

Order (spec "Spend gate"): subscription → go; at run start, an
unpriceable pay-per-use model with any limit armed → halt
(``spend_unpriced``); a run the human stopped → halt (``spend_stopped``);
global window at/over its limit → halt (``spend_halted``, and a pending
spend question is closed); per-run spend at/over the run's limit → one
question on the ROOT delegation's slot, every delegation of the run
waits on it (``keep going`` = another full limit, ``stop``/skip = halt);
the soft warning fires once per window. Raising a limit while a run
waits releases it (the question is closed as skipped).

Run allowances, stops and consumed answers are in-memory: runs do not
survive a restart (plan amendment 3), so nothing is lost with them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any, Literal

from sweave.spend.billing import billing_type, effective_run_limit

logger = logging.getLogger(__name__)

SPEND_OPTIONS = ["keep going", "stop"]


@dataclass(frozen=True)
class Verdict:
    verdict: Literal["go", "wait", "halt"]
    code: str | None = None  # spend_halted | spend_stopped | spend_unpriced | None
    reason: str = ""
    spent_usd: float | None = None
    limit_usd: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


GO = Verdict("go")


def _usd(value: float) -> str:
    return f"${value:,.2f}"


def question_text(spent: float, limit: float) -> str:
    """The per-run keep/stop question (exact copy, plan Task 4)."""
    return (
        f"This run has spent {_usd(spent)} of its {_usd(limit)} limit. "
        f"Keep going (another {_usd(limit)}) or stop?"
    )


def _log_abort_failure(task: asyncio.Future) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("spend backstop abort failed: %s", exc)


def _is_keep(response: Any) -> bool:
    low = str(response or "").strip().lower()
    return low.startswith("keep") or ("keep" in low and "stop" not in low)


class SpendGate:
    def __init__(
        self,
        *,
        meter: Any,
        escalation_store: Any,
        config_manager: Any,
        project_manager: Any,
        publish: Callable[[str, dict], Awaitable[Any]] | None = None,
    ) -> None:
        self._meter = meter
        self._store = escalation_store
        self._cm = config_manager
        self._pm = project_manager
        self._publish = publish
        self._lock = asyncio.Lock()
        self._allowance: dict[str, float] = {}
        self._stopped: set[str] = set()
        self._consumed: set[str] = set()
        self._warned: set[datetime] = set()
        self._backstopped: set[str] = set()
        self._abort: Callable[[str], Awaitable[Any]] | None = None
        self._engine_session_of: Callable[[str], str | None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    # -- inputs ----------------------------------------------------------

    def _spend_cfg(self) -> Any:
        return self._cm.get().spend

    def _has_rates(self, model: str) -> bool:
        from sweave.stats.pricing import rates_from_meta, strip_variant

        try:
            meta = self._cm.get_model_meta() or {}
        except Exception:  # noqa: BLE001
            meta = {}
        entry = meta.get(strip_variant(model)) if isinstance(meta, dict) else None
        in_rate, out_rate = rates_from_meta(entry)
        return in_rate is not None and out_rate is not None

    def _root_session(self, root: str, fallback: Any) -> Any:
        facts = self._meter.facts(root) or fallback
        sid = getattr(facts, "session_id", None)
        if not sid:
            return None
        try:
            return self._pm.get_session_meta(sid)
        except Exception:  # noqa: BLE001
            return None

    def base_run_limit(self, root: str, cfg: Any, fallback: Any = None) -> float | None:
        """The run's configured per-run limit (session override/arm, else
        the config default); None = not armed."""
        session = self._root_session(root, fallback)
        if session is not None:
            return effective_run_limit(session, cfg)
        return cfg.per_run.limit_usd

    def run_limit_for(self, root: str, cfg: Any, fallback: Any = None) -> float | None:
        """The per-run limit in force for a run (keep-going allowance included)."""
        base = self.base_run_limit(root, cfg, fallback)
        if base is None:
            return None
        return max(base, self._allowance.get(root, 0.0))

    def global_halted(self) -> bool:
        """True when pay-per-use spend in the window is at/over the limit."""
        cfg = self._spend_cfg()
        limit = cfg.global_.limit_usd
        return limit is not None and self._meter.window_spend(cfg).spent_usd >= limit

    def is_waiting(self, root: str) -> bool:
        """Whether a run has an unanswered spend question (UI badge)."""
        rec = getattr(self._store, "_records", {}).get(root)
        return bool(
            rec and rec.get("kind") == "spend" and rec.get("status") == "pending"
            and rec.get("escalation_id") not in self._consumed
        )

    # -- the opencode backstop -------------------------------------------

    def attach_backstop(
        self,
        *,
        abort: Callable[[str], Awaitable[Any]],
        engine_session_of: Callable[[str], str | None],
    ) -> None:
        """Watch the meter: once the global window is over its limit, abort
        each live opencode turn (``ses_*``) that spends, once. Engine turns
        (``eng_*``) stop at their own pre-call gate and are left alone.
        Call from the event loop (the abort is scheduled onto it)."""
        self._abort = abort
        self._engine_session_of = engine_session_of
        try:
            self._loop = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._meter.add_listener(self._on_metered)

    def _on_metered(self, delegation_id: str) -> None:
        if self._abort is None or delegation_id in self._backstopped:
            return
        facts = self._meter.facts(delegation_id)
        cfg = self._spend_cfg()
        if facts is None or billing_type(facts.provider, cfg) == "subscription":
            return
        if not self.global_halted():
            return
        sid = self._engine_session_of(delegation_id) if self._engine_session_of else None
        if not (sid or "").startswith("ses_"):
            return
        self._backstopped.add(delegation_id)
        abort = self._abort

        def _schedule() -> None:
            task = asyncio.ensure_future(abort(delegation_id))
            task.add_done_callback(_log_abort_failure)

        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None:
            _schedule()
        elif self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(_schedule)

    # -- the verdict -----------------------------------------------------

    async def verdict(self, delegation_id: str, *, at_start: bool = False) -> Verdict:
        facts = self._meter.facts(delegation_id)
        if facts is None:
            return GO  # not a Sweave delegation: not ours to meter
        cfg = self._spend_cfg()
        if billing_type(facts.provider, cfg) == "subscription":
            return GO
        root = facts.chain_root_id
        global_limit = cfg.global_.limit_usd
        async with self._lock:
            run_limit = self.run_limit_for(root, cfg, facts)
            if at_start and (global_limit is not None or run_limit is not None):
                unpriced = set(self._meter.unpriced_models(root, cfg))
                if not self._has_rates(facts.model):
                    unpriced.add(facts.model)
                if unpriced:
                    names = ", ".join(sorted(m for m in unpriced if m)) or "this model"
                    return Verdict(
                        "halt", "spend_unpriced",
                        f"A spending limit is armed but Sweave cannot count spend for "
                        f"{names} (no rates, no provider-reported cost). Mark the provider "
                        f"as subscription in Settings, or add its rates under "
                        f"models.custom.yaml `meta:`.",
                    )
            if root in self._stopped:
                return Verdict("halt", "spend_stopped", "You stopped this run at its spending limit.")
            window = self._meter.window_spend(cfg)
            if global_limit is not None and window.spent_usd >= global_limit:
                await self._close_question(root, "The global spending limit was reached.")
                return Verdict(
                    "halt", "spend_halted",
                    f"Global spending limit reached: {_usd(window.spent_usd)} of "
                    f"{_usd(global_limit)} this {cfg.global_.period} window.",
                    window.spent_usd, global_limit,
                )
            await self._maybe_warn(cfg, window, global_limit)
            if run_limit is None:
                return GO
            spent = self._meter.run_spend(root, cfg).spent_usd
            rec = await self._store.get(delegation_id=root)
            spend_rec = (
                rec if rec and rec.get("kind") == "spend"
                and rec.get("escalation_id") not in self._consumed else None
            )
            if spent < run_limit:
                if spend_rec and spend_rec.get("status") == "pending":
                    await self._close_question(root, "The run's limit was raised.")
                return Verdict("go", None, "", spent, run_limit)
            if spend_rec is not None:
                if spend_rec.get("status") == "pending":
                    return Verdict("wait", None, "Waiting for you: keep going or stop?",
                                   spent, run_limit)
                self._consumed.add(spend_rec.get("escalation_id"))
                if spend_rec.get("status") == "answered" and _is_keep(spend_rec.get("response")):
                    # Another full window: spent + the base limit.
                    step = self.base_run_limit(root, cfg, facts) or run_limit
                    self._allowance[root] = spent + step
                    return Verdict("go", None, "", spent, self._allowance[root])
                self._stopped.add(root)
                return Verdict("halt", "spend_stopped",
                               "You stopped this run at its spending limit.", spent, run_limit)
            if rec is not None and rec.get("status") == "pending":
                # The root's slot holds another ask: never overwrite it.
                return Verdict("wait", None, "Waiting for another question to be answered.",
                               spent, run_limit)
            await self._store.create_or_reuse(
                delegation_id=root,
                question=question_text(spent, run_limit),
                options=list(SPEND_OPTIONS),
                kind="spend",
                audience="human",
                timeout_seconds=None,
                metadata={"spend": True, "spent_usd": spent, "limit_usd": run_limit},
            )
            return Verdict("wait", None, "Waiting for you: keep going or stop?", spent, run_limit)

    async def _close_question(self, root: str, reason: str) -> None:
        rec = await self._store.get(delegation_id=root)
        if (
            rec and rec.get("kind") == "spend" and rec.get("status") == "pending"
            and rec.get("escalation_id") not in self._consumed
        ):
            self._consumed.add(rec.get("escalation_id"))
            await self._store.skip(delegation_id=root, reason=reason)

    async def _maybe_warn(self, cfg: Any, window: Any, limit: float | None) -> None:
        if limit is None or window.window_start in self._warned:
            return
        if window.spent_usd < cfg.global_.warn_at * limit:
            return
        self._warned.add(window.window_start)
        if self._publish is None:
            return
        try:
            await self._publish(
                "spend.warning",
                {"spent_usd": window.spent_usd, "limit_usd": limit,
                 "window_start": window.window_start.isoformat()},
            )
        except Exception as e:  # noqa: BLE001 -- a warning never blocks a call
            logger.warning("spend warning publish failed: %s", e)
