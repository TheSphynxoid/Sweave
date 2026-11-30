"""Model registry sync tests: deterministic generation contract.

Covers the pure parts of ``sweave.models_sync`` (no serve is
spawned here — the serve fetch is thin I/O over /config/providers):
* provider/model ordering is sorted (re-syncs are no-op diffs when
  nothing changed upstream)
* one row per model, never a ``{id}+{variant}`` row (model variants,
  2026-11-30: reasoning facts live in the meta sidecar only)
* diff reports per-provider added/removed sets
* write -> reload round-trips through ConfigManager's registry shape
"""

from __future__ import annotations

from pathlib import Path

import yaml

from sweave.models_sync import (
    _normalize_providers,
    apply_serve_overlay,
    build_metadata,
    build_registry,
    build_upstream_registry,
    diff_registries,
    drop_variant_rows,
    effort_variants,
    ensure_nonempty,
    merge_custom_rows,
    write_registry,
)

PAYLOAD = {
    "openrouter": {
        "thinkingmachines/inkling:free": {
            "variants": {"low": {}, "none": {}},
        },
        "openai/gpt-5": {
            "variants": {"minimal": {}, "low": {}, "medium": {}, "high": {}},
        },
        "plain/model": {},
        "weird": "not-a-dict",
    },
    "ollama": {
        "qwen3:8b": {},
    },
    "empty-provider": "not-a-dict",
}


def test_build_registry_sorted_one_row_per_model():
    registry = build_registry(PAYLOAD)
    assert list(registry) == ["ollama", "openrouter"]
    assert registry["ollama"] == ["qwen3:8b"]
    assert registry["openrouter"] == [
        "openai/gpt-5",
        "plain/model",
        "thinkingmachines/inkling:free",
        "weird",
    ]


def test_build_registry_deterministic():
    assert build_registry(PAYLOAD) == build_registry(PAYLOAD)


def test_normalize_list_shape():
    payload = {
        "providers": [
            {
                "id": "openrouter",
                "name": "OpenRouter",
                "models": {
                    "thinkingmachines/inkling:free": {"variants": {"low": {}}},
                },
            },
            {"id": "empty", "name": "Empty"},
        ]
    }
    assert _normalize_providers(payload) == {
        "openrouter": {"thinkingmachines/inkling:free": {"variants": {"low": {}}}},
        "empty": {},
    }


def test_normalize_rejects_garbage():
    import pytest

    with pytest.raises(RuntimeError):
        _normalize_providers({"providers": []})
    with pytest.raises(RuntimeError):
        _normalize_providers({"unexpected": True})
    with pytest.raises(RuntimeError):
        ensure_nonempty({})
    with pytest.raises(RuntimeError):
        ensure_nonempty({"p": []})


def test_diff_reports_added_removed():
    old = {"openrouter": ["a", "b"], "ollama": ["qwen3:8b"]}
    new = {"openrouter": ["b", "c"], "zai": ["glm"]}
    diff = diff_registries(old, new)
    assert diff["openrouter"] == {"added": ["c"], "removed": ["a"]}
    assert diff["ollama"] == {"added": [], "removed": ["qwen3:8b"]}
    assert diff["zai"] == {"added": ["glm"], "removed": []}


def test_write_reload_round_trip(tmp_path: Path):
    registry = build_registry(PAYLOAD)
    target = tmp_path / "models.yaml"
    write_registry(target, registry)

    data = yaml.safe_load(target.read_text(encoding="utf-8"))
    # Fast-track 2026-09-11: sync output is providers-only — no
    # ``default`` key is ever written (the user default lives in
    # config.yaml).
    assert "default" not in data["models"]
    assert data["models"]["providers"] == registry


def test_no_builder_writes_a_variant_row():
    upstream = build_upstream_registry(UPSTREAM)
    merged, overlay = apply_serve_overlay(upstream, SERVE)
    for registry in (build_registry(PAYLOAD), upstream, merged, overlay):
        for rows in registry.values():
            assert not [r for r in rows if "+" in r]


UPSTREAM = {
    "openrouter": {
        "thinkingmachines/inkling:free": {
            "reasoning_options": [{"type": "effort", "values": ["low", "none"]}],
            "limit": {"context": 8, "output": 2},
            "modalities": {"input": ["text"], "output": ["text"]},
            "cost": {"input": 0, "output": 0},
        },
        "plain/model": {"limit": {"context": 4, "output": 1}},
        "toggle/model": {"reasoning_options": [{"type": "toggle"}]},
    },
    "ollama": "not-a-dict",
}

SERVE = {
    "openrouter": {
        "thinkingmachines/inkling:free": {"variants": {"low": {}, "none": {}}},
        "plain/model": {},
        "toggle/model": {},
        "custom/extra": {"variants": {"high": {}}},
    },
    "gmi": {
        "MiniMaxAI/MiniMax-M3": {"variants": {"none": {}, "thinking": {}}},
    },
}


def test_effort_variants_only_from_effort_type():
    assert effort_variants(
        {"reasoning_options": [{"type": "effort", "values": ["low", "none"]}]}
    ) == ["low", "none"]
    assert effort_variants({"reasoning_options": [{"type": "toggle"}]}) == []
    assert effort_variants({"reasoning_options": [{"type": "budget_tokens"}]}) == []
    assert effort_variants({}) == []
    assert effort_variants("not-a-dict") == []


def test_build_upstream_registry():
    registry = build_upstream_registry(UPSTREAM)
    assert list(registry) == ["openrouter"]
    assert registry["openrouter"] == [
        "plain/model",
        "thinkingmachines/inkling:free",
        "toggle/model",
    ]


def test_apply_serve_overlay_appends_only():
    upstream = build_upstream_registry(UPSTREAM)
    merged, overlay = apply_serve_overlay(upstream, SERVE)
    # Custom provider copied whole.
    assert merged["gmi"] == ["MiniMaxAI/MiniMax-M3"]
    # Serve-only model under a known provider copied.
    assert "custom/extra" in merged["openrouter"]
    # Upstream rows never removed.
    for row in upstream["openrouter"]:
        assert row in merged["openrouter"]
    # Overlay report lists only what it added.
    assert overlay["gmi"] == ["MiniMaxAI/MiniMax-M3"]
    assert "openrouter" in overlay
    # Deterministic + sorted.
    assert merged["openrouter"] == sorted(merged["openrouter"])
    # Overlay providers merge into alphabetical provider order
    # (not appended at the end — that showed a relocation diff).
    assert list(merged) == sorted(merged)


def test_build_metadata_unions_variants():
    meta = build_metadata(UPSTREAM, SERVE)
    inkling = meta["openrouter/thinkingmachines/inkling:free"]
    assert inkling["variants"] == ["low", "none"]
    assert inkling["limit"] == {"context": 8, "output": 2}
    assert inkling["modalities"] == {"input": ["text"], "output": ["text"]}
    assert inkling["reasoning_options"] == [{"type": "effort", "values": ["low", "none"]}]
    custom = meta["openrouter/custom/extra"]
    assert custom["variants"] == ["high"]
    assert "reasoning_options" not in custom


def test_merge_custom_rows_additive():
    registry = {"openrouter": ["a", "a+low"], "ollama": ["qwen3:8b"]}
    customs = {"providers": {"openrouter": ["a+high", "a"], "mine": ["m+max"]}}
    merged = merge_custom_rows(registry, customs)
    assert merged["openrouter"] == ["a", "a+high", "a+low"]
    assert merged["mine"] == ["m+max"]
    assert merged["ollama"] == ["qwen3:8b"]
    assert merge_custom_rows(registry, None) == registry
    assert merge_custom_rows(registry, {}) == registry


def test_drop_variant_rows_keeps_provider_keys():
    registry = {
        "openrouter": ["a", "a+high", "a+low", "b", "x/y+z/w"],
        "ollama": ["qwen3:8b"],
        "only-variants": ["m+max"],
        "empty": [],
    }
    kept, dropped = drop_variant_rows(registry)
    assert kept == {
        "openrouter": ["a", "b", "x/y+z/w"],  # a + inside a model id stays
        "ollama": ["qwen3:8b"],
        "only-variants": ["m"],  # the + is ignored, the model stays known
        "empty": [],
    }
    assert dropped == 3
    assert drop_variant_rows({}) == ({}, 0)
