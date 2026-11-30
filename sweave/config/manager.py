from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

import yaml
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

from .schemas import (
    HarnessSettings,
    LimitsConfig,
    ModelsConfig,
    PermissionsConfig,
    RoutingConfig,
    RoutingRule,
    SweaveConfig,
)

#: "Not given" for keyword updates where None is a real value (clear).
_UNSET: object = object()


def _set_models_default_line(text: str, scalar: str) -> str | None:
    """Splice ``default: <scalar>`` into the top-level ``models:`` block.

    Returns the edited text, or None when the file has no anchorable
    block (an inline ``models: {...}`` or no ``models:`` key at all —
    the caller falls back to a YAML rewrite). Comment- and
    key-preserving: every other line is byte-identical, including the
    original indent style of an existing ``default:`` line.
    """
    import re

    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, ln in enumerate(lines) if re.match(r"^models:\s*(#.*)?$", ln)),
        None,
    )
    if start is None:
        return None
    # The block is the run of indented/blank lines after `models:`.
    # An inline value (`models: {...}`) never matches the anchor
    # regex above, so reaching here with a scalar on the anchor line
    # is impossible — but guard anyway.
    end = start + 1
    while end < len(lines) and (
        lines[end].strip() == "" or lines[end][:1] in (" ", "\t")
    ):
        existing = re.match(r"^(\s*)default\s*:.*$", lines[end])
        if existing:
            lines[end] = f"{existing.group(1)}default: {scalar}\n"
            return "".join(lines)
        end += 1
    lines.insert(start + 1, f"  default: {scalar}\n")
    return "".join(lines)


def _set_harness_default_line(text: str, scalar: str) -> str | None:
    """Splice ``default: <scalar>`` into the top-level ``harness:`` block.

    Same contract as :func:`_set_models_default_line`: comment- and
    key-preserving, None when the file has no anchorable block (the
    caller falls back to a YAML rewrite).
    """
    import re

    lines = text.splitlines(keepends=True)
    start = next(
        (i for i, ln in enumerate(lines) if re.match(r"^harness:\s*(#.*)?$", ln)),
        None,
    )
    if start is None:
        return None
    end = start + 1
    while end < len(lines) and (
        lines[end].strip() == "" or lines[end][:1] in (" ", "\t")
    ):
        existing = re.match(r"^(\s*)default\s*:.*$", lines[end])
        if existing:
            lines[end] = f"{existing.group(1)}default: {scalar}\n"
            return "".join(lines)
        end += 1
    lines.insert(start + 1, f"  default: {scalar}\n")
    return "".join(lines)


class ConfigReloader(FileSystemEventHandler):
    """Watches config files and triggers reload callbacks."""

    def __init__(self, config_path: Path, callback: callable):
        self.config_path = config_path
        self.callback = callback
        self.observer = Observer()
        self.observer.schedule(self, config_path.parent, recursive=False)

    def on_modified(self, event):
        if event.src_path.endswith(self.config_path.name):
            self.callback()

    def start(self):
        self.observer.start()

    def stop(self):
        self.observer.stop()
        self.observer.join()


#: Logged once per process: a legacy models.yaml / models.custom.yaml
#: still carries ``model+variant`` rows (model variants, 2026-11-30).
_VARIANT_ROWS_LOGGED = False


def _rows_without_variants(providers: dict[str, Any]) -> dict[str, Any]:
    """Registry rows with any legacy ``+variant`` ignored (``m+max`` -> ``m``).

    A variant is a selection beside the model, not a registry row; the
    next ``sweave models sync`` rewrites the file without them. The
    reading rule is :func:`sweave.models_sync.drop_variant_rows`.
    """
    global _VARIANT_ROWS_LOGGED
    from sweave.models_sync import drop_variant_rows

    rows, dropped = drop_variant_rows(
        {p: r for p, r in (providers or {}).items() if isinstance(r, list)}
    )
    if dropped and not _VARIANT_ROWS_LOGGED:
        _VARIANT_ROWS_LOGGED = True
        logging.getLogger(__name__).warning(
            "models registry: ignoring %d legacy variant rows (model+variant); "
            "variants are chosen beside the model now. Re-run `sweave models "
            "sync` and drop them from models.custom.yaml.",
            dropped,
        )
    return {**(providers or {}), **rows}


class ConfigManager:
    """Manages configuration with hot-reload support."""

    def __init__(self, config_path: Path = Path("config.yaml")):
        self.config_path = config_path
        self._config: SweaveConfig | None = None
        self._models_config: ModelsConfig | None = None
        self._routing_config: RoutingConfig | None = None
        self._reload_callbacks: list[callable] = []
        self._reloader: ConfigReloader | None = None

    def load(self) -> SweaveConfig:
        """Load configuration from YAML files.

        User-default home (fast-track 2026-09-11): the user's model
        selection lives in ``config.yaml`` (``models.default``), NOT in
        the generated registry. Stored-default precedence:
        config.yaml ``default`` > ``models.custom.yaml`` overlay >
        legacy ``models.yaml`` ``default`` (adopted once, below).
        """
        # Load main config
        if self.config_path.exists():
            self._config = SweaveConfig.from_yaml(self.config_path)
        else:
            self._config = SweaveConfig()
        file_default = self._config.models.default

        # Load models config
        models_path = Path(self._config.models.registry_path)
        if models_path.exists():
            with open(models_path, encoding="utf-8") as f:
                models_data = yaml.safe_load(f) or {}
            # Handle both formats: {models: {providers: {...}}} and {providers: {...}}.
            # The registry stores BARE model ids per provider; the
            # qualified "provider/model" form is built by get_all_models().
            models_dict = models_data.get("models") or models_data
            default = models_dict.get("default")
            providers_data = models_dict.get("providers") or {
                k: v for k, v in models_dict.items() if k != "default"
            }
            self._models_config = ModelsConfig(
                providers=providers_data, default=default
            )
        else:
            self._models_config = ModelsConfig()

        # Customs layer (models.custom.yaml, hand-maintained): entries
        # neither models.dev nor the serve knows — local-only models,
        # extra variant rows, project-specific additions. Additive and
        # never overwritten by `sweave models sync`.
        customs_default = self._merge_custom_registry(models_path)
        if customs_default:
            self._models_config.default = customs_default
        self._models_config.providers = _rows_without_variants(
            self._models_config.providers
        )

        # Fast-track migration (once, idempotent): a legacy
        # models.yaml ``default`` with no config.yaml home is adopted
        # into config.yaml — but never from under a live customs
        # layer (customs stays dynamic; freezing it into config would
        # silently pin the user's hand-maintained file, and a later
        # customs ``default`` edit is shadowed by an adopted config
        # value by the precedence above). The models.yaml key is left
        # in place but henceforth ignored — no destructive rewrite of
        # user data. No file is ever created from load(): a missing
        # config file adopts in memory only.
        registry_default = self._models_config.default
        if (
            not file_default
            and customs_default is None
            and registry_default
            and self.config_path.exists()
            and self._is_selectable_model(
                registry_default, set(self.get_all_models())
            )
        ):
            file_default = registry_default
            self._persist_config_default(registry_default)

        # Load routing config
        rules_path = Path(self._config.models.rules_path)
        if rules_path.exists():
            with open(rules_path, encoding="utf-8") as f:
                rules_data = yaml.safe_load(f) or {}
            self._routing_config = RoutingConfig(**rules_data)
        else:
            self._routing_config = RoutingConfig()

        # Merge into main config
        self._config.models.providers = self._models_config.providers
        self._config.models.default = file_default or registry_default
        self._models_config.default = self._config.models.default
        self._config.routing = self._routing_config

        return self._config

    def get(self) -> SweaveConfig:
        """Get current configuration, loading if needed."""
        if self._config is None:
            return self.load()
        return self._config

    def get_models(self) -> ModelsConfig:
        """Get models configuration."""
        if self._models_config is None:
            self.load()
        return self._models_config

    def _merge_custom_registry(self, models_path: Path) -> str | None:
        """Merge models.custom.yaml into the loaded registry (additive).

        Returns a default override when the customs file sets one,
        else None. Missing/invalid customs file -> no-op (never fail
        startup over the optional layer).
        """
        from sweave.models_sync import CUSTOMS_FILENAME, merge_custom_rows

        customs_path = models_path.parent / CUSTOMS_FILENAME
        if not customs_path.exists():
            return None
        try:
            with open(customs_path, encoding="utf-8") as f:
                customs_data = yaml.safe_load(f) or {}
        except Exception:
            return None
        customs_models = customs_data.get("models") or customs_data
        if not isinstance(customs_models, dict):
            return None
        merged = merge_custom_rows(
            dict(self._models_config.providers), customs_models
        )
        self._models_config.providers = merged
        default = customs_models.get("default")
        return default if isinstance(default, str) and default else None

    def get_model_meta(self, qualified_id: str | None = None) -> dict:
        """Return metadata for a qualified model id (or the whole map).

        Reads the models.meta.json sidecar written by `sweave models
        sync` (variants, reasoning options, limits, modalities, cost).
        Absent sidecar -> {} (utilities must treat metadata as
        best-effort, never load-bearing).
        """
        import json

        from sweave.models_sync import CUSTOMS_FILENAME, META_FILENAME, overlay_custom_meta

        sidecar: dict = {}
        try:
            registry_path = Path(
                self._config.models.registry_path if self._config else "models.yaml"
            )
            meta_path = registry_path.parent / META_FILENAME
            if meta_path.exists():
                with open(meta_path, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    sidecar = loaded
            # Hand entries (models.custom.yaml `meta:`) over the generated sidecar.
            sidecar = overlay_custom_meta(sidecar, registry_path.parent / CUSTOMS_FILENAME)
        except Exception:
            sidecar = {}
        if qualified_id is None:
            return sidecar
        entry = sidecar.get(qualified_id)
        return entry if isinstance(entry, dict) else {}

    @staticmethod
    def _qualify(provider: str, model: str) -> str:
        """Return the qualified ``provider/model`` form.

        Always prefixes: registry rows are BARE model ids, even when
        a bare id itself starts with ``provider/`` (nvidia and
        openrouter list models like ``nvidia/active-speaker`` /
        ``openrouter/auto`` — those prefixes are part of the model
        id, and the qualified form is the doubled
        ``nvidia/nvidia/active-speaker``). The old defensive
        passthrough (skip when the row "already" starts with the
        provider) silently produced single-prefixed ids whose wire
        modelID no longer matched the serve's model key.
        """
        return f"{provider}/{model}"

    def get_all_models(self) -> list[str]:
        """Get a flat list of all available models.

        Returns QUALIFIED ``provider/model`` ids (the form the opencode
        wire and the UI pickers expect). The registry stores bare ids
        per provider; qualification happens here, in exactly one place.
        """
        models = self.get_models()
        all_models = []
        for provider, provider_models in models.providers.items():
            for model in provider_models or []:
                all_models.append(self._qualify(provider, model))
        return all_models

    @staticmethod
    def _opencode_configured_model() -> str | None:
        """Return the model from the user's opencode.json, if set.

        This is the model the user's opencode serve is configured to
        use by default, so it is the most likely WORKING model. Read
        best-effort; any failure returns None (the registry fallback
        applies). The .jsonc variant may contain comments, so only the
        strict-JSON opencode.json is read.
        """
        import json

        config_path = Path.home() / ".config" / "opencode" / "opencode.json"
        try:
            with open(config_path, encoding="utf-8") as f:
                config = json.load(f)
        except (OSError, ValueError):
            return None
        model = config.get("model") if isinstance(config, dict) else None
        return model if isinstance(model, str) and "/" in model else None

    def get_default_model(self) -> str:
        """Get the default model (orchestrator + unset specialists).

        Precedence (fast-track 2026-09-11 — the STORED default is the
        first applicable of the first three; the rest are fallbacks
        when it is unset or names a model no longer in the registry):
        config.yaml ``models.default`` (the user's selection) >
        ``models.custom.yaml`` overlay > legacy ``models.yaml``
        ``default`` (adopted into config on load when selectable) >
        the user's opencode.json ``model`` (the serve's own working
        default) > first ``opencode/`` model > first ``ollama`` /
        ``gmi`` / ``openrouter`` model > first registry entry. The old
        behaviour (first registry entry, currently a cloudflare model
        most serves can't reach) 500s the chat turn, so the
        registry-first fallback is intentionally last.
        """
        all_models = self.get_all_models()
        available = set(all_models)
        configured_default = self.get_models().default
        if configured_default and self._is_selectable_model(configured_default, available):
            return configured_default
        opencode_model = self._opencode_configured_model()
        if opencode_model:
            return opencode_model
        for preferred in ("opencode", "ollama", "gmi", "openrouter"):
            for model in all_models:
                if model.split("/", 1)[0] == preferred:
                    return model
        return all_models[0] if all_models else "deepseek-flash"

    def _is_selectable_model(self, model: str, available: set[str]) -> bool:
        """Mirror of :meth:`set_default_model` validation for reads.

        A legacy stored default may carry a ``+variant`` suffix; it is
        selectable when its base model is registered. Which variant
        names exist is the harness's question (model variants,
        2026-11-30), not the registry's, so it is not judged here.
        """
        from sweave.models_ref import parse_model_ref

        if model in available:
            return True
        ref = parse_model_ref(model)
        if not ref or not ref.get("provider") or not ref.get("model_id"):
            return False
        base = f"{ref['provider']}/{ref['model_id']}"
        return base in available

    def set_default_model(self, model: str) -> str:
        """Persist a new default model to config.yaml.

        Accepts qualified ``provider/model`` ids and
        a legacy ``provider/model+variant`` spelling (the variant is
        dropped; whether it is offered is the harness's question, which
        ``POST /api/models`` asks first). Raises ``ValueError`` on an
        unknown model (the router maps this to a 400).

        M1.13 step 3 (ruling 2026-09-10): the STORED default stays
        BARE — no ``+variant`` suffix in the file. The env-form
        ``OPENCODE_MODEL`` must be bare (a suffix there 500s every
        serve turn: harness/opencode.py:980-988, live probe
        2026-09-10); effort variants flow as the structured v2 body
        field, never through the stored default.

        Fast-track 2026-09-11: the home is config.yaml
        (``models.default``); models.yaml is never touched — it is a
        generated artifact, and user state + generated artifact in
        one file was the three-writer clobber bug.
        """
        from sweave.runtime.specialist_store import parse_model_ref

        if "/" not in model:
            raise ValueError(
                f"model must be qualified as 'provider/model' (got {model!r})"
            )
        available = set(self.get_all_models())
        if model in available:
            bare = model
        else:
            ref = parse_model_ref(model)
            if not ref or not ref.get("provider") or not ref.get("model_id"):
                raise ValueError(f"unknown model {model!r} (not in models.yaml registry)")
            base = f"{ref['provider']}/{ref['model_id']}"
            if base not in available:
                raise ValueError(f"unknown model {model!r} (not in models.yaml registry)")
            # Strip the variant: the STORED default stays bare (see
            # docstring). Whether the name is offered is the harness's
            # question, asked by the route before this call.
            bare = base
        models = self.get_models()
        models.default = bare
        if self._config is not None:
            self._config.models.default = bare
        self._persist_config_default(bare)
        # config.yaml edits fire the ConfigReloader too (it watches
        # config.yaml — see ConfigReloader.schedule/on_modified), but
        # the watchdog is async and racy: reload synchronously + fan
        # out to the registered callbacks now, the same contract the
        # file-watch path invokes (a later watchdog reload is a
        # harmless idempotent no-op).
        self._sync_reload()
        return bare

    def _persist_config_default(self, value: str) -> None:
        """Write the bare user default into config.yaml (surgical).

        Line-preserving edit inside the top-level ``models:`` block so
        comments and unrelated keys survive byte-identical (a PyYAML
        round-trip would strip them); falls back to a full YAML
        rewrite when the file has no ``models:`` block to anchor on,
        and to a minimal ``{models: {default}}`` document when the
        config file does not exist yet (schema defaults fill the rest
        on the next load — never dump merged registry data here).

        The write is atomic (tmp + os.replace). Concurrent-writer
        locking is out of scope (filed per the plan risk note).

        Never touches models.yaml (fast-track 2026-09-11). Never
        write via PowerShell redirection (UTF-16 LE + BOM breaks
        PyYAML).
        """
        import re

        import yaml

        from sweave.runtime.locking import atomic_write_text_sync

        # Quote iff the value needs it. NOTE: never splice
        # ``yaml.safe_dump(value)`` for a bare scalar straight into a
        # larger document — PyYAML appends a ``...`` document-end
        # marker (``"<v>\n...\n"``) that ``.strip()`` does NOT remove
        # (2026-09-11: this exact splice broke config.yaml mid-suite).
        if re.match(r"^[A-Za-z0-9][A-Za-z0-9_/.:+@-]*$", value):
            scalar = value
        else:  # pragma: no cover - validated defaults are plain-safe
            scalar = yaml.safe_dump(value, allow_unicode=True).splitlines()[0]
        path = Path(self.config_path)
        if path.exists():
            text = path.read_text(encoding="utf-8")
            edited = _set_models_default_line(text, scalar)
            if edited is not None:
                atomic_write_text_sync(path, edited)
                return
            data = yaml.safe_load(text) or {}
            if not isinstance(data, dict):
                data = {}
        else:
            data = {}
        models = data.get("models")
        if not isinstance(models, dict):
            models = {}
            data["models"] = models
        models["default"] = value
        atomic_write_text_sync(
            path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        )

    def set_titling_model(self, model: str | None) -> str | None:
        """Persist the session-titling model override (or clear it).

        None clears back to automatic (cheapest $0 engine-reachable).
        A set value must be qualified ``provider/model`` — validated
        lightly here (reachability is the turn's problem, silently
        absorbed: a bad pick keeps the timestamp, never fails chat).
        Writes a line-preserving ``titling:`` block the same way
        :meth:`_persist_config_default` does for ``models:``.
        """
        import re

        from sweave.runtime.locking import atomic_write_text_sync

        value: str | None = None
        if model is not None:
            value = str(model).strip()
            if not value:
                value = None
        if value is not None and "/" not in value:
            raise ValueError(
                f"titling model must be qualified as 'provider/model' "
                f"(got {model!r})"
            )
        path = Path(self.config_path)
        lines = (
            path.read_text(encoding="utf-8").splitlines()
            if path.exists()
            else []
        )
        out: list[str] = []
        in_titling = False
        for line in lines:
            if re.match(r"^titling\s*:\s*(#.*)?$", line):
                # Drop the whole block; re-added below iff a value is
                # set. An emptied header parses as a null mapping and
                # would fail validation on the next load.
                in_titling = True
                continue
            if in_titling:
                if line.strip() and not line.startswith((" ", "\t")):
                    in_titling = False
                else:
                    continue
            out.append(line)
        if value is not None:
            if out and out[-1].strip():
                out.append("")
            out.append("titling:")
            out.append(f"  model: {value}")
        atomic_write_text_sync(path, "\n".join(out) + ("\n" if out else ""))
        self._sync_reload()
        return value

    def _write_spend(self, spend: dict) -> None:
        """Replace the ``spend:`` block (validated as ``SpendConfig``)."""
        from .schemas import SpendConfig

        self._write_section("spend", SpendConfig, spend, by_alias=True)

    def _write_section(
        self, name: str, model: Any, data: dict, *, by_alias: bool = False,
        exclude_none: bool = False,
    ) -> None:
        """Replace one top-level block of config.yaml (line-preserving
        for everything else, the :meth:`set_titling_model` technique)
        and hot-reload. ``data`` is validated as ``model`` before
        anything is written; a bad value raises ValueError and the
        file is untouched.
        """
        import re

        from pydantic import ValidationError

        from sweave.runtime.locking import atomic_write_text_sync

        try:
            validated = model.model_validate(data)
        except ValidationError as e:
            raise ValueError(str(e)) from e
        dumped = validated.model_dump(mode="json", by_alias=by_alias, exclude_none=exclude_none)
        body = yaml.safe_dump({name: dumped}, sort_keys=False).splitlines() if dumped else []
        path = Path(self.config_path)
        lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
        out: list[str] = []
        in_block = False
        header = re.compile(rf"^{re.escape(name)}\s*:\s*(#.*)?$")
        for line in lines:
            if header.match(line):
                in_block = True
                continue
            if in_block:
                if line.strip() and not line.startswith((" ", "\t")):
                    in_block = False
                else:
                    continue
            out.append(line)
        if body:
            if out and out[-1].strip():
                out.append("")
            out.extend(body)
        atomic_write_text_sync(path, "\n".join(out) + "\n")
        self._sync_reload()

    def set_limits(self, *, compact_at_tokens: int | None | object = _UNSET) -> None:
        """Update the global ``limits:`` block; omitted fields keep their
        value, ``None`` clears one (back to its default). Raises
        ValueError on a bad value."""
        from .schemas import LimitsConfig

        data = self.get().limits.model_dump(mode="json")
        if compact_at_tokens is not _UNSET:
            data["compact_at_tokens"] = compact_at_tokens
        self._write_section("limits", LimitsConfig, data, exclude_none=True)

    def _spend_dump(self) -> dict:
        return self.get().spend.model_dump(mode="json", by_alias=True)

    def set_spend(
        self,
        *,
        global_limit_usd: float | None | object = _UNSET,
        period: str | object = _UNSET,
        warn_at: float | object = _UNSET,
        per_run_limit_usd: float | None | object = _UNSET,
    ) -> None:
        """Update the spend limits; omitted fields keep their value,
        ``None`` clears a limit. Raises ValueError on a bad value."""
        data = self._spend_dump()
        for key, value in (
            ("limit_usd", global_limit_usd), ("period", period), ("warn_at", warn_at),
        ):
            if value is not _UNSET:
                data["global"][key] = value
        if per_run_limit_usd is not _UNSET:
            data["per_run"]["limit_usd"] = per_run_limit_usd
        self._write_spend(data)

    def set_billing(self, provider: str, billing: str) -> None:
        """Set one provider's billing type (pay_per_use | subscription)."""
        data = self._spend_dump()
        data["billing"][str(provider)] = billing
        self._write_spend(data)

    def reset_spend_window(self) -> datetime:
        """Stamp ``spend.global.reset_at`` = now (the manual-period
        Reset button). Returns the stamp as stored."""
        stamp = datetime.now().replace(microsecond=0)
        data = self._spend_dump()
        data["global"]["reset_at"] = stamp.isoformat()
        self._write_spend(data)
        return self.get().spend.global_.reset_at or stamp

    def _sync_reload(self) -> None:
        """Programmatic hot-reload after a registry write.

        The ConfigReloader (manager.py:12-30) only fires on
        ``config.yaml`` edits; a models.yaml-only write NEVER
        triggers the registered reload callbacks, so the running
        server kept the boot-time default until restart or a manual
        config.yaml mtime touch (2026-09-10 live probe: POST
        /api/models changed the file, the next chat turn still
        routed on the stale model). This reloads in-process and
        invokes every registered callback with the (old, new) pair
        — identical contract to :meth:`_on_reload`.
        """
        old_config = self._config
        self.load()
        for callback in self._reload_callbacks:
            try:
                callback(old_config, self._config)
            except Exception:
                pass  # Log in production

    def register_reload_callback(self, callback: callable):
        """Register a callback to be called on config reload."""
        self._reload_callbacks.append(callback)

    def enable_hot_reload(self):
        """Enable hot-reload for config files."""
        if self._config and self._config.models.hot_reload:
            if self._reloader is None:
                self._reloader = ConfigReloader(self.config_path, self._on_reload)
                self._reloader.start()

    def disable_hot_reload(self):
        """Disable hot-reload."""
        if self._reloader:
            self._reloader.stop()
            self._reloader = None

    def _on_reload(self):
        """Handle config file reload."""
        old_config = self._config
        self.load()
        for callback in self._reload_callbacks:
            try:
                callback(old_config, self._config)
            except Exception:
                pass  # Log in production

    def add_routing_rule(self, pattern: str, agent: str, model: str | None = None) -> None:
        """Add a routing rule and persist."""
        routing = self.get_routing()
        routing.routes.append(RoutingRule(pattern=pattern, agent=agent, model=model))

        # Persist to rules.yaml
        rules_path = Path(self._config.models.rules_path)
        with open(rules_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(routing.model_dump(exclude_none=True), f, sort_keys=False)

    def set_turn_retries(self, value: int) -> int:
        """Persist the global provider-call retry budget to rules.yaml.

        ``value`` counts retries AFTER the first provider attempt
        (0 disables, max 10). The routing scalars live in rules.yaml —
        config.yaml's routing block is superseded at load — so this is
        the single writable home for the global knob (per-project
        overlays still win per turn). Validates via the
        :class:`RoutingConfig` bounds, persists, then reloads
        in-process and fans out to the registered callbacks (same
        contract as :meth:`_sync_reload`), so the running JobRunner +
        ChatLoop pick it up without a restart. Raises ``ValueError``
        on violation (the router maps this to a 400).
        """
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("turn_retries must be an integer >= 0 (0 disables retry)")
        if value < 0:
            raise ValueError("turn_retries must be >= 0 (0 disables retry)")
        if value > 10:
            raise ValueError(
                "turn_retries must be <= 10: beyond that a turn is "
                "hammering a dead provider, not recovering"
            )
        routing = self.get_routing()
        routing.turn_retries = value
        rules_path = Path(self._config.models.rules_path)
        with open(rules_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(routing.model_dump(exclude_none=True), f, sort_keys=False)
        self._sync_reload()
        return value

    def set_review_fix(
        self,
        mode: str | None = None,
        max_rounds: int | None = None,
    ) -> dict:
        """Persist the review fix-round posture to rules.yaml.

        ``mode`` is ``direct`` (request_changes spawns the fix child
        immediately) or ``supervised`` (verdict records only; a human
        spawns via the fix-round endpoint). ``max_rounds`` bounds the
        ping-pong (0 disables fix rounds). Either may be omitted
        (None = leave unchanged); at least one must be given.
        Same contract as :meth:`set_turn_retries` (validate →
        persist → ``_sync_reload``). Raises ``ValueError`` on
        violation (the router maps this to a 400).
        """
        if mode is None and max_rounds is None:
            raise ValueError("set at least one of mode / max_rounds")
        routing = self.get_routing()
        if mode is not None:
            if mode not in ("direct", "supervised"):
                raise ValueError(
                    "review_fix_mode must be 'direct' or 'supervised' "
                    f"(got {mode!r})"
                )
            routing.review_fix_mode = mode  # type: ignore[assignment]
        if max_rounds is not None:
            if isinstance(max_rounds, bool) or not isinstance(max_rounds, int):
                raise ValueError("review_fix_max_rounds must be an integer >= 0")
            if max_rounds < 0 or max_rounds > 10:
                raise ValueError("review_fix_max_rounds must be 0..10 (0 disables fix rounds)")
            routing.review_fix_max_rounds = max_rounds
        rules_path = Path(self._config.models.rules_path)
        with open(rules_path, "w", encoding="utf-8") as f:
            yaml.safe_dump(routing.model_dump(exclude_none=True), f, sort_keys=False)
        self._sync_reload()
        return {
            "review_fix_mode": routing.review_fix_mode,
            "review_fix_max_rounds": routing.review_fix_max_rounds,
        }

    def set_harness_default(self, value: str) -> str:
        """Persist the global harness default to config.yaml.

        ``value`` must name a registered harness adapter
        (``"sweave-engine"`` | ``"opencode"``) — anything else would
        leave resolution with no naming tier (there is deliberately
        no silent fallback), so it is rejected here instead of stored. This sets
        only the *config tier*: the specialist record, the project
        overlay (``harness.default``), and the per-task override all
        still win per turn, and persisted ``"opencode"`` specialist
        records keep it (never a flag-day). Persists with a
        comment-preserving line splice (same rule as
        :meth:`set_default_model` — never a PyYAML round-trip), then
        reloads in-process and fans out to the registered callbacks
        (same contract as :meth:`_sync_reload`), so the running
        ``SpecialistRuntime.harness_default`` picks it up without a
        restart. Raises ``ValueError`` on violation (the router maps
        this to a 400).
        """
        from sweave.engine.protocol import ENGINE_HARNESS_NAME, OPENCODE_HARNESS_NAME

        name = value.strip() if isinstance(value, str) else ""
        if name not in (ENGINE_HARNESS_NAME, OPENCODE_HARNESS_NAME):
            raise ValueError(
                "harness default must be 'sweave-engine' or 'opencode' "
                f"(got {value!r})"
            )
        if self._config is not None:
            self._config.harness.default = name
        self._persist_harness_default(name)
        self._sync_reload()
        return name

    def _persist_harness_default(self, value: str) -> None:
        """Write the harness default into config.yaml (surgical).

        Line-preserving edit inside the top-level ``harness:`` block;
        falls back to a full YAML rewrite when the file has no
        ``harness:`` block to anchor on, and to a minimal document
        when the config file does not exist yet. Atomic write; never
        touches rules.yaml. Never write via PowerShell redirection
        (UTF-16 LE + BOM breaks PyYAML).
        """
        import yaml

        from sweave.runtime.locking import atomic_write_text_sync

        path = Path(self.config_path)
        if path.exists():
            text = path.read_text(encoding="utf-8")
            edited = _set_harness_default_line(text, value)
            if edited is not None:
                atomic_write_text_sync(path, edited)
                return
            data = yaml.safe_load(text) or {}
            if not isinstance(data, dict):
                data = {}
        else:
            data = {}
        harness = data.get("harness")
        if not isinstance(harness, dict):
            harness = {}
            data["harness"] = harness
        harness["default"] = value
        atomic_write_text_sync(
            path, yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
        )

    def get_routing(self) -> RoutingConfig:
        """Get routing configuration."""
        if self._routing_config is None:
            self.load()
        return self._routing_config

    def _read_project_overlay(self, project_dir: Path | None) -> dict:
        """Parse the project overlay file, or {} when absent/unusable.

        Never raises: missing file, bad YAML, or non-dict docs all
        mean "no overlay" (warning-logged, except the missing case).
        """
        import logging

        if project_dir is None:
            return {}
        try:
            path = Path(project_dir) / ".sweave" / PROJECT_CONFIG_FILENAME
        except Exception:  # noqa: BLE001
            return {}
        try:
            if not path.exists():
                return {}
            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning(
                "Project config overlay unreadable (%s); using global: %s",
                path, exc,
            )
            return {}
        if not isinstance(data, dict):
            logging.getLogger(__name__).warning(
                "Project config overlay not a mapping (%s); using global", path
            )
            return {}
        return data

    def project_default_model(self, project_dir: Path | str | None) -> str | None:
        """The default a project's own overlay stores, if it sets one."""
        overlay = self._read_project_overlay(
            Path(project_dir) if project_dir is not None else None
        )
        models = overlay.get("models")
        default = models.get("default") if isinstance(models, dict) else None
        return default if isinstance(default, str) and default else None

    def overlay_sections_for(
        self, project_dir: Path | str | None
    ) -> list[str]:
        """Sorted overlay section names that are mappings (provenance
        for the effective-config endpoint: which layers the project
        actually provides)."""
        overlay = self._read_project_overlay(
            Path(project_dir) if project_dir is not None else None
        )
        return sorted(k for k, v in overlay.items() if isinstance(v, dict))

    def get_for_project(self, project_dir: Path | str | None) -> SweaveConfig:
        """Effective config for a project: global + project overlay.

        ``None`` (or no overlay file) returns the global config
        unchanged. Only :data:`OVERRIDABLE_SECTIONS` merge, field by
        field; anything else in the overlay is ignored with a warning.
        Section values that fail validation fall back to the global
        section loudly (warning), never failing the caller.
        """
        import logging

        base = self.get()
        overlay = self._read_project_overlay(
            Path(project_dir) if project_dir is not None else None
        )
        if not overlay:
            return base
        merged = base.model_copy(deep=True)
        section_models = {
            "models": ModelsConfig,
            "routing": RoutingConfig,
            "harness": HarnessSettings,
            "permissions": PermissionsConfig,
            "limits": LimitsConfig,
        }
        for key, value in overlay.items():
            if key not in OVERRIDABLE_SECTIONS:
                if key in ("server", "memory", "git"):
                    logging.getLogger(__name__).warning(
                        "Project overlay section %r is process-global and "
                        "ignored (project %s)",
                        key, project_dir,
                    )
                else:
                    logging.getLogger(__name__).warning(
                        "Project overlay has unknown section %r; ignored "
                        "(project %s)", key, project_dir,
                    )
                continue
            if not isinstance(value, dict):
                logging.getLogger(__name__).warning(
                    "Project overlay section %r must be a mapping; ignored "
                    "(project %s)", key, project_dir,
                )
                continue
            try:
                current = getattr(merged, key).model_dump()
                current.update(value)
                setattr(merged, key, section_models[key](**current))
            except Exception as exc:  # noqa: BLE001
                logging.getLogger(__name__).warning(
                    "Project overlay section %r invalid (%s); using global "
                    "(project %s)", key, exc, project_dir,
                )
                continue
        return merged

    def get_routing_for_project(
        self, project_dir: Path | str | None
    ) -> RoutingConfig:
        """Effective routing for a project (overlay-aware)."""
        if project_dir is None:
            return self.get_routing()
        return self.get_for_project(project_dir).routing

    def get_default_model_for_project(
        self, project_dir: Path | str | None
    ) -> str:
        """Default model with the project overlay applied.

        Same precedence as :meth:`get_default_model`, but the stored
        default is read from the merged ``models`` section (project
        ``models.default`` wins when selectable; otherwise the global
        chain applies unchanged).
        """
        if project_dir is None:
            return self.get_default_model()
        effective = self.get_for_project(project_dir)
        fallback = self.get_default_model()
        candidate = effective.models.default
        if candidate:
            try:
                available = set(self.get_all_models())
            except Exception:  # noqa: BLE001
                available = set()
            if available and self._is_selectable_model(candidate, available):
                return candidate
            if not available and candidate:
                return candidate
        return fallback

    def resolve_model(
        self,
        role: str,
        override: str | None = None,
        project_dir: Path | str | None = None,
    ) -> str:
        """Resolve model for a role, with optional override.

        Now ignores role and returns the default model unless overridden
        (kept). ``project_dir`` selects the project overlay for the
        default; ``None`` keeps the global behavior exactly.
        """
        if override:
            return override
        if project_dir is None:
            return self.get_default_model()
        return self.get_default_model_for_project(project_dir)

    # -- Per-project layer (user ruling: two files) ----------------------
    #
    # Global ``config.yaml`` holds defaults for every project. A project
    # may overlay ``{project_dir}/.sweave/config.yaml`` with any subset
    # of the OVERRIDABLE_SECTIONS below; present fields win per field,
    # absent fields inherit global. ``server`` / ``memory`` / ``git``
    # are process-global and never overridable (a project file naming
    # them is ignored with a warning, never an error). Unknown
    # top-level keys are ignored the same way (forward compatibility).
    #
    # The overlay is read fresh on every resolution (one small YAML
    # read per turn when the file exists, one stat when it does not) —
    # no cache to invalidate, so project edits apply without restart
    # or watcher. A malformed overlay falls back to global loudly
    # (warning log), never failing the turn.


#: Project overlay filename (inside the project's ``.sweave/`` dir,
# alongside ``agents.json`` / ``delegations.json``).
PROJECT_CONFIG_FILENAME = "config.yaml"

#: Top-level sections a project file may override (field-level merge).
#: ``permissions`` (HARNESS_HARDENING_PLAN B2): the permission-grant
#: policy knobs (folder scope, the secret-store guard) — a policy, not
#: an invariant, so it is overridable per project (AGENTS.md B2).
#: ``limits`` (A3b): the per-project cost knobs (``max_steps``) — a
#: policy with an evidenced default (no ceiling), overridable per project.
OVERRIDABLE_SECTIONS = ("models", "routing", "harness", "permissions", "limits")
