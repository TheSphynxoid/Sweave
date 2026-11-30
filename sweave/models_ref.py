"""Model references: the one reader of legacy ``+variant`` strings.

Question: what does a model string ``provider/model[+variant]`` mean?
Owner: this module (model variants spec, docs/superpowers/specs/
2026-11-30-model-variants-design.md §6.4). A variant is stored as its own
field next to the model (never a ``+`` in a newly written value); this is
where an old string is read, once, at the load boundary.

The rule (the specialist store's, the strictest of the seven parsers it
replaces): the provider is everything before the FIRST ``/``; the variant is
the tail after the LAST ``+`` of the model part, only when non-empty and free
of ``/`` (so a ``+`` inside a model id survives).
"""

from __future__ import annotations

from typing import Any

from sweave.harness.base import ModelRef


def split_variant(model_part: str) -> tuple[str, str | None]:
    """Split a legacy ``+variant`` tail off a model id part (no provider)."""
    head, sep, tail = model_part.rpartition("+")
    if sep and tail and "/" not in tail:
        return head, tail
    return model_part, None


def parse_model_string(raw: str | None) -> ModelRef | None:
    """Read a model string (``provider/model``, legacy ``+variant`` allowed)."""
    if raw is None or raw == "":
        return None
    if "/" in raw:
        provider, _, rest = raw.partition("/")
        model_id, variant = split_variant(rest)
        ref = ModelRef(provider=provider.strip() or None, model_id=model_id.strip() or None)
    else:
        model_id, variant = split_variant(raw)
        ref = ModelRef(provider=None, model_id=model_id)
    if variant:
        ref["variant"] = variant
    return ref


def parse_model_ref(raw: str | dict[str, Any] | None) -> ModelRef | None:
    """Coerce a string-or-dict to a :class:`ModelRef` (unknown keys dropped)."""
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        ref = ModelRef(provider=raw.get("provider"), model_id=raw.get("model_id"))
        if raw.get("variant"):
            ref["variant"] = raw["variant"]
        return ref
    return parse_model_string(raw)


def ref_from_api(model: str | None, variant: str | None) -> ModelRef | None:
    """A request's ``model`` (+ optional ``variant``) as a ModelRef.

    An explicit ``variant`` wins; a legacy ``+variant`` in ``model`` is
    accepted once (old clients) and split here.
    """
    ref = parse_model_string(model)
    if ref is not None and variant:
        ref["variant"] = variant
    return ref


def qualified(ref: ModelRef | None) -> str:
    """``provider/model_id`` (or the bare id without a provider); never a ``+``."""
    if not ref:
        return ""
    provider = ref.get("provider")
    model_id = ref.get("model_id") or ""
    return f"{provider}/{model_id}" if provider and model_id else model_id
