"""Backend side of the offered variant list (model variants, Task 6).

Question: may this variant name be saved for this model?
Owner: the harness that will run it (``Harness.offered_variants``). This
module only asks: it hands the harness the registry's facts for each
model (``reasoning_options``, ``variants`` from the meta sidecar), and
turns the answer into a refusal or a listing. It never decides which
names exist — an unanswered question (``None``, a model the harness left
out, an error) accepts, and the engine's run-time refusal is the guard.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import HTTPException

from sweave.harness.base import ModelRef, harness_registry, resolve_harness_name

logger = logging.getLogger(__name__)


def _facts(meta_reader: Any, provider: str, model_id: str) -> dict[str, Any]:
    entry: Any = {}
    try:
        entry = meta_reader(f"{provider}/{model_id}") if callable(meta_reader) else {}
    except Exception:  # noqa: BLE001 — metadata is never load-bearing
        entry = {}
    item: dict[str, Any] = {"provider": provider, "model_id": model_id}
    if isinstance(entry, dict):
        for key in ("reasoning_options", "variants"):
            if isinstance(entry.get(key), list):
                item[key] = entry[key]
    return item


async def ask_harness(
    harness_name: str | None, qualified_ids: list[str], meta_reader: Any
) -> dict[str, list[str]] | None:
    """The harness's answer for *qualified_ids*, or ``None`` for no answer."""
    harness = harness_registry.get(harness_name) if harness_name else None
    if harness is None:
        return None
    models = []
    for q in qualified_ids:
        provider, sep, model_id = q.partition("/")
        if sep and provider and model_id:
            models.append(_facts(meta_reader, provider, model_id))
    if not models:
        return {}
    try:
        return await harness.offered_variants(models)
    except Exception as err:  # noqa: BLE001 — no answer, not a failure
        logger.debug("offered_variants(%s) failed: %s", harness_name, err)
        return None


def harness_for(state: Any, specialist_harness: str | None = None) -> str | None:
    """The harness a save will run on (same tiers as a turn, minus the
    per-task override and the project overlay, which a save does not
    know)."""
    runtime = getattr(getattr(state, "job_runner", None), "specialist_runtime", None)
    default = getattr(runtime, "harness_default", None)
    if default is None:
        try:
            default = state.config_manager.get().harness.default
        except Exception:  # noqa: BLE001
            default = None
    name, _source = resolve_harness_name(None, specialist_harness, default)
    return name


async def check_variant(
    state: Any, ref: ModelRef | None, specialist_harness: str | None = None
) -> None:
    """Refuse (400) a variant the harness does not offer for the model."""
    if not ref or not ref.get("variant") or not ref.get("provider") or not ref.get("model_id"):
        return
    qualified = f"{ref['provider']}/{ref['model_id']}"
    answer = await ask_harness(
        harness_for(state, specialist_harness), [qualified], state.config_manager.get_model_meta
    )
    offered = (answer or {}).get(qualified)
    if offered is None or ref["variant"] in offered:
        return
    raise HTTPException(
        400,
        f"unknown variant {ref['variant']!r} for {qualified} "
        f"(offered: {', '.join(offered) if offered else '(none)'})",
    )
