"""The spend meter: a live projection of trace events.

Question: how much has been spent — in the current global window, and
by one run — right now? Owner of the facts: the trace events
(``TraceLog.append``, the one writer; the meter subscribes through
``add_trace_listener``). The meter is a NAMED PROJECTION, never a store:
it is rebuilt from the traces at start (:meth:`SpendMeter.seed`) and
kept current from the same events afterwards (:meth:`SpendMeter.observe`).

Fold rule = the usage ledger's (``sweave.stats.ledger._turn_tokens``,
imported, not copied, so the two cannot drift): per delegation the END
``tokens_used`` events win; without one the per-step ``step.boundary``
sum is priced (the engine's per-step ``cost: 0`` is a placeholder, not
a provider price). Prices come from ``sweave.stats.pricing``. The
agreement with the ledger is pinned by ``test_meter_agrees_with_ledger``.

Windows (server-local calendar): ``day`` from midnight, ``month`` from
the 1st, ``manual`` from ``spend.global.reset_at`` (all time when unset).
A delegation straddling the window start contributes only its in-window
events.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sweave.spend.billing import billing_type
from sweave.timestamps import parse_stamp

#: The trace events the meter folds.
METERED_EVENTS = frozenset({"step.boundary", "tokens_used", "model_used"})


@dataclass(frozen=True)
class DelegationFacts:
    """What the meter needs to know about a delegation (from its record)."""

    delegation_id: str
    chain_root_id: str
    session_id: str | None
    model: str
    provider: str


@dataclass(frozen=True)
class WindowSpend:
    spent_usd: float  # pay-per-use spend in the window (the global-limit figure)
    window_start: datetime
    by_provider: dict[str, float] = field(default_factory=dict)
    subscription_usd: float = 0.0  # measured, never limited


@dataclass(frozen=True)
class RunSpend:
    spent_usd: float
    unpriced: bool  # some pay-per-use delegation in the run could not be priced


def window_start(cfg: Any, now: datetime) -> datetime:
    """Start of the current global window for ``cfg`` (a SpendConfig)."""
    g = cfg.global_
    if g.period == "day":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if g.period == "month":
        return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    reset = g.reset_at
    if reset is None:
        return datetime.min
    return reset.replace(tzinfo=None) if reset.tzinfo else reset


def _provider_of(model: str) -> str:
    return model.split("/", 1)[0] if "/" in model else ""


class SpendMeter:
    """In-memory spend projection; thread-safe (trace writes may come
    from worker threads)."""

    def __init__(
        self,
        *,
        resolve: Callable[[str], DelegationFacts | None],
        meta_of: Callable[[str], dict],
        clock: Callable[[], datetime] = datetime.now,
    ) -> None:
        self._resolve = resolve
        self._meta_of = meta_of
        self._clock = clock
        self._lock = threading.RLock()
        self._events: dict[str, list[dict[str, Any]]] = {}
        self._facts: dict[str, DelegationFacts] = {}
        self._roots: dict[str, set[str]] = {}
        # (delegation_id, window start) -> (cost | None, priced?)
        self._cache: dict[tuple[str, datetime], tuple[float | None, bool]] = {}
        self._listeners: list[Callable[[str], None]] = []

    # -- feeding ---------------------------------------------------------

    def add_listener(self, fn: Callable[[str], None]) -> None:
        """``fn(delegation_id)`` after each metered event (the gate's
        opencode backstop subscribes here)."""
        self._listeners.append(fn)

    def seed(self, events: Iterable[dict[str, Any]]) -> None:
        """Fold already-written trace events (server start)."""
        for ev in events:
            self._fold(ev)

    def observe(self, record: dict[str, Any]) -> None:
        """Fold one live trace record (the trace listener)."""
        did = self._fold(record)
        if did is None:
            return
        for fn in list(self._listeners):
            try:
                fn(did)
            except Exception:  # noqa: BLE001 -- a listener never breaks metering
                pass

    def _facts_for(self, did: str) -> DelegationFacts | None:
        facts = self._facts.get(did)
        if facts is None:
            try:
                facts = self._resolve(did)
            except Exception:  # noqa: BLE001
                facts = None
            if facts is not None:
                self._facts[did] = facts
                self._roots.setdefault(facts.chain_root_id, set()).add(did)
        return facts

    def _fold(self, record: dict[str, Any]) -> str | None:
        if not isinstance(record, dict) or record.get("event") not in METERED_EVENTS:
            return None
        did = record.get("delegation_id")
        if not isinstance(did, str) or not did:
            return None
        with self._lock:
            facts = self._facts_for(did)
            if facts is None:
                return None
            if record["event"] == "model_used":
                wire = record.get("model_wire") or record.get("model")
                if not facts.model and isinstance(wire, str) and wire:
                    self._facts[did] = DelegationFacts(
                        did, facts.chain_root_id, facts.session_id, wire, _provider_of(wire),
                    )
                    self._invalidate(did)
                return None
            try:
                at = parse_stamp(str(record.get("ts")))
            except (TypeError, ValueError):
                at = self._clock()
            self._events.setdefault(did, []).append({**record, "_at": at})
            self._invalidate(did)
        return did

    def _invalidate(self, did: str) -> None:
        for key in [k for k in self._cache if k[0] == did]:
            del self._cache[key]

    # -- pricing ---------------------------------------------------------

    def _price(self, did: str, start: datetime) -> tuple[float | None, bool]:
        """(cost, priced) of one delegation's events at/after ``start``."""
        key = (did, start)
        hit = self._cache.get(key)
        if hit is not None:
            return hit
        from sweave.stats.ledger import _turn_tokens
        from sweave.stats.pricing import price_for_events, strip_variant

        events = [e for e in self._events.get(did, []) if e["_at"] >= start]
        if not events:
            result: tuple[float | None, bool] = (0.0, True)
        else:
            model = self._facts[did].model
            _totals, priced_events = _turn_tokens(events)
            try:
                meta = self._meta_of(model) or {}
            except Exception:  # noqa: BLE001
                meta = {}
            entry = meta.get(strip_variant(model)) if isinstance(meta, dict) else None
            price = price_for_events(priced_events, model, entry)
            cost = price.get("estimated_cost")
            result = (cost, cost is not None)
        self._cache[key] = result
        return result

    # -- queries ---------------------------------------------------------

    def window_spend(self, cfg: Any) -> WindowSpend:
        """Spend in the current global window (pay-per-use vs subscription)."""
        start = window_start(cfg, self._clock())
        spent = 0.0
        subscription = 0.0
        by_provider: dict[str, float] = {}
        with self._lock:
            for did in self._events:
                facts = self._facts[did]
                cost, _priced = self._price(did, start)
                if not cost:
                    continue
                by_provider[facts.provider] = by_provider.get(facts.provider, 0.0) + cost
                if billing_type(facts.provider, cfg) == "subscription":
                    subscription += cost
                else:
                    spent += cost
        return WindowSpend(
            spent_usd=round(spent, 6),
            window_start=start,
            by_provider={k: round(v, 6) for k, v in sorted(by_provider.items())},
            subscription_usd=round(subscription, 6),
        )

    def run_spend(self, chain_root_id: str, cfg: Any = None) -> RunSpend:
        """All-time spend of one run (every delegation under the root).
        With ``cfg``, subscription providers are left out (they are
        exempt from dollar limits)."""
        spent = 0.0
        unpriced = False
        with self._lock:
            for did in self._roots.get(chain_root_id, ()):
                facts = self._facts[did]
                if cfg is not None and billing_type(facts.provider, cfg) == "subscription":
                    continue
                cost, priced = self._price(did, datetime.min)
                if not priced:
                    unpriced = True
                    continue
                spent += cost or 0.0
        return RunSpend(spent_usd=round(spent, 6), unpriced=unpriced)

    def unpriced_models(self, chain_root_id: str, cfg: Any = None) -> list[str]:
        """Models in the run whose spend cannot be counted."""
        out: set[str] = set()
        with self._lock:
            for did in self._roots.get(chain_root_id, ()):
                facts = self._facts[did]
                if cfg is not None and billing_type(facts.provider, cfg) == "subscription":
                    continue
                if not self._price(did, datetime.min)[1]:
                    out.add(facts.model)
        return sorted(out)

    def facts(self, delegation_id: str) -> DelegationFacts | None:
        """The delegation's facts (resolving it when not yet seen)."""
        with self._lock:
            return self._facts_for(delegation_id)
