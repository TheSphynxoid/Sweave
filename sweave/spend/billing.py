"""Provider billing types and the effective per-run limit.

Question: which providers count toward a dollar limit, and what limit
applies to a session's runs? Owner: this module reads; ConfigManager
(``spend:``) and the Session record are the writers.

Billing defaults (user ruling 2026-11-29): the flat-fee plans are
``subscription`` (exempt from dollar limits, still measured), every
other provider ``pay_per_use``. ``spend.billing`` overrides per provider.
"""

from __future__ import annotations

from typing import Any, Literal

BillingType = Literal["pay_per_use", "subscription"]

#: Providers billed as a flat plan unless ``spend.billing`` says otherwise.
DEFAULT_SUBSCRIPTION = frozenset({"opencode-go", "zai-coding-plan"})


def billing_type(provider: str, cfg: Any) -> BillingType:
    """The provider's billing type: config override, else the default."""
    explicit = (getattr(cfg, "billing", None) or {}).get(provider)
    if explicit in ("pay_per_use", "subscription"):
        return explicit
    return "subscription" if provider in DEFAULT_SUBSCRIPTION else "pay_per_use"


def effective_run_limit(session: Any, cfg: Any) -> float | None:
    """The per-run limit in force for ``session`` (None = not armed).

    ``run_limit_armed`` None follows the config: armed iff a default
    per-run limit is set. Armed explicitly with no amount anywhere =
    nothing to enforce (None). The override, when set, wins the amount.
    """
    default = getattr(getattr(cfg, "per_run", None), "limit_usd", None)
    override = getattr(session, "run_limit_override_usd", None)
    armed = getattr(session, "run_limit_armed", None)
    if armed is None:
        armed = default is not None
    if not armed:
        return None
    return override if override is not None else default
