"""Specialist records + per-scope stores (M1.2 step 1).

A :class:`Specialist` is the persisted identity + config for one named
worker. The runtime has three tiers (Orchestrator / Specialist /
SubAgent) per the M1.2 plan's tier framing section:

* **Orchestrator** -- per-project singleton. Same record type, but
  ``is_orchestrator=True`` gates create/delete (409 on user
  attempt). Auto-seeded on first ``resolve("orchestrator", project)``
  using the ``sweave/agents/orchestrator/`` seed.
* **Specialist** -- persistent, named, user-creatable. The work-doer.
  Per-project + global scopes; the 4 ``sweave/agents/*`` seeds are
  starter specialists (read-only via the store; the user edits
  ``config.yaml`` to change them).
* **SubAgent** -- already in M1.1's :mod:`sweave.runtime.subagent_store`.
  Out of scope here.

The store split:

* :class:`GlobalSpecialistStore` -- ``~/.sweave/agents.yaml``
  (home-anchored, replaces the M1.prep CWD-relative ``agents.yaml``).
* :class:`ProjectSpecialistStore` -- ``{project_dir}/.sweave/agents.json``.
  Constructor creates the ``.sweave`` subdir (amendment D).

Resolution: ``resolve(name, project_dir)`` walks project -> global ->
seed; the first hit wins. The orchestrator singleton is *not* in the
specialist pool (it lives in the per-project store as a Specialist
with ``is_orchestrator=True``, but it's resolved via a separate
``resolve_orchestrator`` accessor and isn't returned by
``list_resolved`` for the specialist pool).

Schema versioning: ``schema_version=1`` on every persisted record. The
first M1.2 plan is v1; a future migration will land in
``from_dict``. The current :meth:`Specialist.from_dict` does
``setdefault("schema_version", 1)`` and field-filters to known fields
(same forward-compat pattern as M1.1's Delegation).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sweave.agents.loader import AgentDefinition, load_seed_agents
from sweave.engine.protocol import ENGINE_HARNESS_NAME
from sweave.harness.base import ModelRef, model_ref_to_wire
from sweave.runtime.locking import atomic_write_json_sync
from sweave.timestamps import parse_stamp, stamp

# Re-exported from sweave.harness.base for backward compatibility
# (M1.4+M1.5 step 1: ModelRef + model_ref_to_wire became the harness
# contract type so all harnesses and the runtime can speak the same
# shape; specialist_store is no longer the canonical home).
__all__ = [
    "ModelRef",
    "model_ref_to_wire",
    "parse_model_ref",
    "_parse_stored_model",
    "Specialist",
    "GlobalSpecialistStore",
    "ProjectSpecialistStore",
    "SpecialistResolver",
    "ORCHESTRATOR_NAME",
    "ORCHESTRATOR_ROLE_REF",
    "VALID_NAME",
    "SCHEMA_VERSION",
]

logger = logging.getLogger(__name__)


SCHEMA_VERSION = 1
ORCHESTRATOR_NAME = "orchestrator"
ORCHESTRATOR_ROLE_REF = "orchestrator"
VALID_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")  # lowercase + digits + _-


def _now() -> datetime:
    return datetime.now()


def _validate_name(name: str) -> None:
    """Lowercase alphanumeric + ``_``/``-``; 1-63 chars; starts with letter or digit.

    Rejects names that would break filesystem paths or HTTP paths.
    """
    if not isinstance(name, str) or not VALID_NAME.match(name):
        raise ValueError(
            f"invalid specialist name: {name!r} (lowercase alphanumeric + _-; 1-63 chars)"
        )


#: Worktree isolation policy per specialist (user-decided toggle, no
#: LLM surface): ``isolated`` = fresh sweave/{task}/{agent} tree per
#: delegation (default, today's behavior); ``inherit`` = run in the
#: parent delegation's worktree (for reviewers — falls back to
#: project root when the parent has no tree); ``none`` = run in the
#: project root (bundle-only review, no tree at all).
WORKTREE_POLICIES: tuple[str, ...] = ("isolated", "inherit", "none")

DEFAULT_WORKTREE_POLICY = "isolated"


def validate_worktree_policy(value: Any) -> str:
    """Coerce + validate a worktree policy (ValueError on unknown).

    Accepts the three policy names (whitespace-tolerant); anything
    else is a 400 at the API boundary, never a silent default.
    """
    clean = str(value or "").strip()
    if clean not in WORKTREE_POLICIES:
        raise ValueError(
            f"unknown worktree_policy {value!r} "
            f"(known: {', '.join(WORKTREE_POLICIES)})"
        )
    return clean


def model_ref_string(ref: ModelRef | None) -> str:
    """The record spelling of a model ref: ``provider/model_id[+variant]``
    (the inverse of :func:`parse_model_ref`); ``""`` for none."""
    if not ref:
        return ""
    provider = ref.get("provider")
    model_id = ref.get("model_id")
    variant = ref.get("variant")
    text = f"{provider}/{model_id}" if provider and model_id else (model_id or "")
    if variant and provider and model_id:
        text = f"{text}+{variant}"
    return text


def parse_model_ref(raw: str | dict | None) -> ModelRef | None:
    """Coerce a string-or-dict to a :class:`ModelRef`.

    * ``None`` or ``""`` -> ``None``
    * ``{"provider": "...", "model_id": "...", "variant"?}`` ->
      returned (fields optional via TypedDict(total=False); unknown
      keys stripped, ``variant`` preserved)
    * ``"provider/model_id[+variant]"`` -> split on first ``/``,
      then an optional ``+variant`` suffix off the model part
      (``"openrouter/x/y:free+low"`` -> provider ``openrouter``,
      model ``x/y:free``, variant ``low``). The suffix must be
      non-empty and variant names never contain ``/``.
    * ``"model_id"`` (no slash) -> ``{"provider": None, "model_id": raw}``
      (legacy v1 path; warning fires at routing time)
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, dict):
        ref = ModelRef(provider=raw.get("provider"), model_id=raw.get("model_id"))
        if raw.get("variant"):
            ref["variant"] = raw["variant"]
        return ref
    if "/" in raw:
        provider, _, rest = raw.partition("/")
        model_id, variant = _split_variant(rest)
        return ModelRef(
            provider=provider.strip() or None,
            model_id=model_id.strip() or None,
            **({"variant": variant} if variant else {}),
        )
    model_id, variant = _split_variant(raw)
    ref = ModelRef(provider=None, model_id=model_id)
    if variant:
        ref["variant"] = variant
    return ref


def _split_variant(model_part: str) -> tuple[str, str | None]:
    """Split an optional ``+variant`` suffix off a model id part.

    Splits on the LAST ``+``; the suffix is a variant only when
    non-empty and free of ``/`` (variant names are single tokens
    like ``low``/``high``/``max``/``none``). Otherwise the whole
    part is the model id (a ``+`` inside a model id survives).
    """
    head, sep, tail = model_part.rpartition("+")
    if sep and tail and "/" not in tail:
        return head, tail
    return model_part, None


def _parse_stored_model(raw: str | None) -> ModelRef | None:
    """Decode the on-disk ``current_model`` field to a :class:`ModelRef`.

    Three shapes are valid on disk:
    * ``None`` / ``""`` -> ``None``
    * a JSON-encoded ``{"provider": "...", "model_id": "...",
      "variant"?}`` (the v2 / K-revised way; written by
      :meth:`Specialist.set_model_ref`; ``variant`` round-trips)
    * a bare string (the v1 way, optionally with a ``+variant``
      suffix) -> ``ModelRef(provider=None, model_id=<bare string>)``
      -- the legacy path; the harness emits a warning when this
      lands on a non-default provider.
    """
    if raw is None or raw == "":
        return None
    if raw.startswith("{"):
        # JSON-encoded ModelRef
        import json as _json
        try:
            obj = _json.loads(raw)
        except _json.JSONDecodeError:
            return ModelRef(provider=None, model_id=raw)
        if not isinstance(obj, dict):
            return ModelRef(provider=None, model_id=raw)
        return parse_model_ref(obj)
    return parse_model_ref(raw)


@dataclass
class Specialist:
    """One persisted specialist (or orchestrator singleton).

    ``scope`` is one of ``"project" | "global" | "seed"``. Seeds are
    derived views over the on-disk ``sweave/agents/*/config.yaml``
    files; they're read-only via the public API (a persisted
    ``scope="seed"`` record in the global store is a *seed override*:
    a minimal model-only record merged into the derived view at
    resolve time -- never a full copy; see
    :class:`GlobalSpecialistStore`).

    Schema history:
    * v1 (M1.2): ``current_model: str | None`` (a bare model name).
    * v2 (M1.3): callers may store a JSON-encoded :class:`ModelRef` in
      ``current_model`` (so the wire survives round-trip without a
      schema migration on the dataclass). The :meth:`model_ref`
      property decodes either shape lazily. A v1 record (bare
      string) is treated as a ModelRef with ``provider=None``.
    """

    schema_version: int = SCHEMA_VERSION
    name: str = ""
    scope: str = "project"  # project | global | seed
    is_orchestrator: bool = False
    role_ref: str | None = None  # optional hint to model resolve
    description: str = ""
    system_prompt: str = ""
    # Step-4 parity flip: new records default to the native engine;
    # opencode is the per-delegation fallback (never a flag-day:
    # records that already persist "opencode" keep it — only the
    # default for records that never chose changes).
    harness: str = ENGINE_HARNESS_NAME
    # Per-seed harness choice (2026-09-14, mirrors the per-seed model
    # override): meaningful ONLY on ``scope="seed"`` override records
    # in the global store. ``None`` = inherit the seed YAML; a value
    # = the user's explicit pick, merged into the derived seed view
    # by ``_seed_view``. Separate from ``harness`` (whose baked
    # default can never distinguish "user chose" from "never chose").
    harness_override: str | None = None
    # Worktree isolation policy (per-specialist user toggle, NOT an
    # LLM parameter — the orchestrator's defer contract is unchanged;
    # the runtime resolves the tree from this field at dispatch).
    # ``isolated`` (default) = today's per-task tree; ``inherit`` =
    # parent delegation's tree (reviewers; parentless/treeless parent
    # falls back to project root); ``none`` = project root, no tree.
    worktree_policy: str = DEFAULT_WORKTREE_POLICY
    current_model: str | None = None
    # NOT HERE. A durable session id used to live on this record
    # (M1.3) and was read/written as the resume key. It moved to
    # Session.specialist_sessions[name] on 2026-09-27: ``scope``
    # answers "which config record wins", never "whose transcript is
    # this", so a ``scope="global"`` record could only carry ONE
    # project's conversation and handed it to every other project
    # (delegation 79031df02e7b: a task in project TP resumed a
    # 1040-message Sweave-repo transcript and its stale charter). Old
    # on-disk records may still carry a ``session_id`` key; from_dict
    # filters to known fields, so it is ignored on load and dropped on
    # the next write.
    created_at: datetime = field(default_factory=_now)
    updated_at: datetime = field(default_factory=_now)

    def __post_init__(self) -> None:
        # Validate the name *shape* if set. The empty string is the
        # default and is treated as "incomplete record" (tolerated
        # so that default-construction works; the from_dict loader
        # sets name from JSON, and the public API (create/update) never
        # leaves name empty by accident because both paths call
        # _validate_name() on the inbound name before constructing
        # the Specialist).
        if self.name:
            _validate_name(self.name)

    @property
    def model_ref(self) -> ModelRef | None:
        """Lazily decode :attr:`current_model` to a :class:`ModelRef`.

        Handles three storage shapes:
        * ``None`` / ``""`` -> ``None``
        * a JSON-encoded ``{"provider": "...", "model_id": "..."}``
          (the v2 / K-revised way)
        * a bare string (the v1 way) -> ``ModelRef(provider=None,
          model_id=<bare string>)`` -- the harness emits a warning
          when this lands on a non-default provider.
        """
        return _parse_stored_model(self.current_model)

    def set_model_ref(self, ref: ModelRef | None) -> None:
        """Set the model via a :class:`ModelRef` (v2 / K-revised way).

        Stores a JSON-encoded :class:`ModelRef` in :attr:`current_model`
        so the structured pair survives round-trip. ``None`` clears
        the field.
        """
        if ref is None or (ref.get("provider") is None and ref.get("model_id") is None):
            self.current_model = None
            return
        import json as _json

        self.current_model = _json.dumps(dict(ref), separators=(",", ":"))

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for k in ("created_at", "updated_at"):
            if d[k] is not None:
                d[k] = stamp(d[k])
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Specialist:
        d = dict(data)
        d.setdefault("schema_version", SCHEMA_VERSION)
        for k in ("created_at", "updated_at"):
            v = d.get(k)
            if isinstance(v, str):
                d[k] = parse_stamp(v)
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs = {k: v for k, v in d.items() if k in known}
        return cls(**kwargs)

    def public_model(self) -> str | None:
        """Render :attr:`current_model` in the canonical
        ``provider/model[+variant]`` string form.

        A JSON-encoded :class:`ModelRef` (the v2 shape written by
        :meth:`set_model_ref`) renders so UI pickers + tests always
        see the qualified form, whatever the on-disk shape is.
        ``None``/empty stays as-is; a legacy bare id or an
        unparseable value passes through untouched.
        """
        if not self.current_model:
            return self.current_model
        ref = self.model_ref
        provider = ref.get("provider") if ref else None
        model_id = ref.get("model_id") if ref else None
        if not provider or not model_id:
            return self.current_model
        base = f"{provider}/{model_id}"
        variant = ref.get("variant") if ref else None
        return f"{base}+{variant}" if variant else base

    def public_dict(self) -> dict[str, Any]:
        """API-facing view: identity + config, nothing else.

        This is a CONFIG record's public shape, so it carries no
        runtime state — the durable session id it used to advertise
        (``session_id``) belongs to ``Session.specialist_sessions``
        since 2026-09-27 and is per (session, specialist), which this
        record cannot name. Omits schema_version + timestamps as
        internal noise. ``current_model`` renders via
        :meth:`public_model` — the canonical ``provider/model[+variant]``
        string, not the raw storage shape (M1.13 step 3).
        """
        return {
            "name": self.name,
            "scope": self.scope,
            "is_orchestrator": self.is_orchestrator,
            "role_ref": self.role_ref,
            "description": self.description,
            "system_prompt": self.system_prompt,
            "harness": self.harness,
            "worktree_policy": self.worktree_policy,
            "current_model": self.public_model(),
        }


# ---------------------------------------------------------------------------
# Stores
# ---------------------------------------------------------------------------


class _BaseSpecialistStore:
    """Common load/persist for both global and project stores."""

    def __init__(self, file_path: Path) -> None:
        self.file_path = Path(file_path)
        self._lock = threading.Lock()
        self._records: dict[str, Specialist] = {}
        self._persistence_changed = False
        self._load()

    def _load(self) -> None:
        if not self.file_path.exists():
            return
        try:
            text = self.file_path.read_text(encoding="utf-8")
        except OSError as e:
            logger.warning(
                "SpecialistStore: cannot read %s: %s -- starting empty",
                self.file_path, e,
            )
            return
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            logger.warning(
                "SpecialistStore: %s is corrupt (%s) -- starting empty",
                self.file_path, e,
            )
            return
        if not isinstance(data, dict) or "specialists" not in data:
            logger.warning(
                "SpecialistStore: %s has unexpected shape -- starting empty",
                self.file_path,
            )
            return
        for entry in data["specialists"]:
            if not isinstance(entry, dict):
                continue
            try:
                rec = Specialist.from_dict(entry)
            except (TypeError, ValueError) as e:
                logger.warning(
                    "SpecialistStore: skipping bad entry in %s: %s",
                    self.file_path, e,
                )
                continue
            rec = self._normalize_loaded_record(rec)
            if rec is not None:
                self._records[rec.name] = rec
        if self._persistence_changed:
            self._persist()

    def _normalize_loaded_record(self, rec: Specialist) -> Specialist | None:
        """Per-store record normalisation hook (called inside ``_load``).

        Base behaviour (project store): a persisted ``scope="seed"``
        record is a leak -- fold it to "global" (pre-2026-09-11 shape
        guard; seed overrides only ever live in the global store).
        """
        # Seed records never come from a project file; defensive guard.
        if rec.scope == "seed":
            rec.scope = "global"  # fold seeds to global if persisted (shouldn't happen)
        return rec

    def _persist(self) -> None:
        payload = {
            "specialists": [r.to_dict() for r in self._records.values()]
        }
        atomic_write_json_sync(self.file_path, payload)

    # ---- read API (lock-free; the dict is stable under read) ---------------

    def get(self, name: str) -> Specialist | None:
        return self._records.get(name)

    def list(self) -> list[Specialist]:
        return list(self._records.values())

    def exists(self, name: str) -> bool:
        return name in self._records

    # ---- write API (lock + persist) --------------------------------------

    def upsert(self, rec: Specialist) -> None:
        with self._lock:
            rec.updated_at = _now()
            self._records[rec.name] = rec
            self._persist()

    def delete(self, name: str) -> bool:
        with self._lock:
            if name not in self._records:
                return False
            del self._records[name]
            self._persist()
            return True


class GlobalSpecialistStore(_BaseSpecialistStore):
    """``~/.sweave/agents.yaml`` (new anchored path; replaces the M1.prep
    CWD-relative ``agents.yaml``).

    Two record kinds may live here for a seed-named specialist:

    * a **seed override** (``scope="seed"``): a minimal record carrying
      ONLY ``current_model`` (+ identity/role_ref hints). It never
      shadows the seed -- ``SpecialistResolver`` merges its model into
      the derived seed view.
    * an **explicit specialist** (``scope="global"``): a full
      user-created record that shadows the seed by name.

    On load, a *materialized* seed copy (a ``scope="global"`` full
    record whose name matches a real seed name -- created by the old
    ungated update path, e.g. the 2026-09-03 ``backend-specialist``) is
    fold-migrated into a seed override: its ``current_model`` is kept,
    the prompt/description/session copy is dropped, and the file is
    re-persisted so the migration is one-time. Idempotent on reload.
    """

    @staticmethod
    def default_path() -> Path:
        return Path.home() / ".sweave" / "agents.yaml"

    def __init__(self, file_path: Path | None = None) -> None:
        super().__init__(Path(file_path) if file_path else self.default_path())

    def _normalize_loaded_record(self, rec: Specialist) -> Specialist | None:
        # A persisted seed override is allowed here (model-only record).
        if rec.scope == "seed":
            return rec
        seed_roles = _seed_name_to_role()
        if rec.name not in seed_roles:
            return rec
        # Materialized seed copy -> fold-migrate to a seed override,
        # preserving the user's model choice AND harness choice (the
        # full record's harness WAS the effective value while it
        # shadowed the seed) and dropping the stale full-record copy
        # (prompt/description/session_id).
        logger.info(
            "GlobalSpecialistStore: fold-migrating materialized seed copy "
            "'%s' (scope=global) to a seed override",
            rec.name,
        )
        self._persistence_changed = True
        return _make_seed_override(
            name=rec.name,
            role_ref=rec.role_ref or seed_roles[rec.name],
            model_ref=rec.model_ref,
            harness_override=rec.harness or None,
            worktree_policy=(rec.worktree_policy or DEFAULT_WORKTREE_POLICY),
        )


class ProjectSpecialistStore(_BaseSpecialistStore):
    """``{project_dir}/.sweave/agents.json`` (per-project, lazy, atomic
    write-through). The constructor creates the ``.sweave`` subdir if
    missing (amendment D).
    """

    def __init__(self, project_dir: Path) -> None:
        self.project_dir = Path(project_dir)
        # Amendment D: store creates the .sweave subdir.
        sweave_dir = self.project_dir / ".sweave"
        sweave_dir.mkdir(parents=True, exist_ok=True)
        super().__init__(sweave_dir / "agents.json")


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def _seed_name_to_role() -> dict[str, str]:
    """Map seed specialist names (``defn.name``) -> seed roles (dir names).

    Used by :class:`GlobalSpecialistStore._load` to recognise *leaked*
    materialized seed copies: a global record whose name matches a real
    seed name is a full copy that shadows the derived seed view (the
    2026-09-10 ``backend-specialist`` incident; results from a PUT
    through the old ungated update path). Tests may monkeypatch
    :func:`load_seed_agents` via this helper's source.
    """
    try:
        return {d.name: d.role for d in load_seed_agents().values()}
    except Exception:  # pragma: no cover - defensive
        return {}


def _seed_as_specialist(defn: AgentDefinition) -> Specialist:
    """Map an :class:`AgentDefinition` to a seed-view :class:`Specialist`.

    The seed's ``role`` becomes ``role_ref`` at the resolution boundary
    (amendment A). The seed view is read-only; ``scope="seed"``.
    """
    return Specialist(
        name=defn.name,
        scope="seed",
        is_orchestrator=(defn.name == ORCHESTRATOR_NAME),
        role_ref=defn.role,
        description=defn.description,
        system_prompt=defn.prompt,
        harness=defn.harness,
        current_model=None,  # seeds don't pin a model; resolve() does
    )


def _make_seed_override(
    *,
    name: str,
    role_ref: str | None,
    model_ref: ModelRef | None,
    harness_override: str | None = None,
    worktree_policy: str = DEFAULT_WORKTREE_POLICY,
) -> Specialist:
    """Build a minimal **seed override** record for the global store.

    An override carries ONLY the user's per-seed choices (model via
    :meth:`Specialist.set_model_ref`, harness via ``harness_override``,
    worktree policy via ``worktree_policy``) plus identity metadata. It
    deliberately does NOT copy prompt, description or session state
    from the seed: ``sweave/agents/*/config.yaml`` stays the single
    source of truth for those. It is merged into the derived seed view
    at resolve time; an explicit project/global record with the same
    name still shadows the seed.
    """
    ov = Specialist(
        name=name,
        scope="seed",
        is_orchestrator=False,
        role_ref=role_ref,
        description="",
        system_prompt="",
        harness_override=harness_override,
        worktree_policy=worktree_policy,
    )
    ov.set_model_ref(model_ref)
    return ov


class SpecialistResolver:
    """Resolves a name to a :class:`Specialist` (project -> global -> seed).

    Stateful only in that the per-project store is constructed lazily
    on first access. Reads are lock-free against the stores; writes go
    through each store's own lock + atomic write.

    The orchestrator singleton is *not* returned by ``list_resolved`` /
    ``resolve(name, project)`` (it's resolved by
    ``resolve_orchestrator(project)``). Reasoning: the orchestrator
    isn't in the routing pool (M1.7's defer tool will pull specialists
    only); keeping it out of the default resolution prevents accidental
    routing into "orchestrator" via the rule-router's keyword matching.
    """

    def __init__(self) -> None:
        self.global_store = GlobalSpecialistStore()
        self._project_stores: dict[str, ProjectSpecialistStore] = {}
        self._meta_lock = asyncio.Lock()
        self._seed_defs = load_seed_agents()

    def _project_store(self, project_dir: Path) -> ProjectSpecialistStore:
        key = str(Path(project_dir).resolve())
        existing = self._project_stores.get(key)
        if existing is not None:
            return existing
        # Note: this is sync; safe in single-loop contexts. Multiple
        # concurrent first-callers for the same path get separate
        # ProjectSpecialistStore objects reading the same file -- benign
        # because the file is the same and each store's write goes
        # through the atomic rename. We don't lock here to keep resolve
        # synchronous (M1.3's specialist runtime is the first consumer
        # that may need a tighter guarantee).
        store = ProjectSpecialistStore(project_dir)
        self._project_stores[key] = store
        return store

    def drop_project(self, project_dir: Path) -> bool:
        """Forget the in-memory store for *project_dir* (file persists on disk).

        Called from :meth:`ProjectManager.delete_project` so we don't leak
        a stale store when a project is removed.
        """
        key = str(Path(project_dir).resolve())
        return self._project_stores.pop(key, None) is not None

    def _find_seed_def(self, name: str) -> AgentDefinition | None:
        """Find a seed definition by specialist *name*.

        Seeds are indexed by directory (role) in ``_seed_defs``, but a
        config.yaml may declare ``name: backend-specialist`` (differs
        from the dir key). First try the exact key, then fall back to
        a scan on ``defn.name``.
        """
        d = self._seed_defs.get(name)
        if d is None:
            for cand in self._seed_defs.values():
                if cand.name == name:
                    return cand
        return d

    def _seed_view(self, name: str) -> Specialist | None:
        """Derived seed view for *name* with the stored seed override
        (if any) merged in. """
        seed_def = self._find_seed_def(name)
        if seed_def is None:
            return None
        view = _seed_as_specialist(seed_def)
        ov = self.global_store.get(seed_def.name)
        if (
            ov is not None
            and ov.scope == "seed"
            and ov.current_model
        ):
            view.current_model = ov.current_model
        if (
            ov is not None
            and ov.scope == "seed"
            and ov.harness_override
        ):
            # Explicit per-seed harness choice (None = inherit YAML).
            view.harness = ov.harness_override
        if (
            ov is not None
            and ov.scope == "seed"
            and (ov.worktree_policy or DEFAULT_WORKTREE_POLICY)
            != DEFAULT_WORKTREE_POLICY
        ):
            # Explicit per-seed worktree-policy choice. The default
            # doubles as "never chose" (choosing ``isolated``
            # explicitly is behaviorally identical), so only a
            # non-default value merges — same airtightness as the
            # harness None-vs-value split, without a second field.
            view.worktree_policy = ov.worktree_policy
        return view

    # ---- resolution -----------------------------------------------------

    def locate(
        self,
        name: str,
        project_dir: Path | None = None,
    ) -> tuple[Specialist | None, str | None]:
        """Find *name* and say WHERE it lives.

        Returns ``(rec, location)`` with ``location`` one of
        ``"project"`` | ``"global"`` | ``"seed"`` (``(None, None)`` when
        unknown). Same precedence as :meth:`resolve` (project ->
        global -> seed), but location-aware: the ``scope`` LABEL is
        untrustworthy for pre-2026-09-11 records (the live
        ``Sweave/.sweave/agents.json`` holds full ``scope="global"``
        copies — list shows "global", a scope-hinted global lookup
        misses the project file, and PUT 400s on the seed view).

        A global ``scope="seed"`` record is a model-only override, not
        a specialist — it resolves to the derived seed view
        (``"seed"``), mirroring :meth:`resolve`.
        """
        if name == ORCHESTRATOR_NAME:
            return None, None
        if project_dir is not None:
            rec = self._project_store(project_dir).get(name)
            if rec is not None:
                return rec, "project"
        rec = self.global_store.get(name)
        if rec is not None and rec.scope != "seed":
            return rec, "global"
        view = self._seed_view(name)
        if view is not None:
            return view, "seed"
        return None, None

    def resolve(
        self,
        name: str,
        project_dir: Path | None = None,
    ) -> Specialist | None:
        """project -> global -> seed (seed view = yaml + model override).
        Returns None if no match.

        Single source of truth is :meth:`locate` — the only deliberate
        difference from the pre-2026-09-14 shape: a global
        ``scope="seed"`` override now resolves to the MERGED seed view
        (full prompt + merged model/harness) instead of the raw hollow
        override record.
        """
        rec, _ = self.locate(name, project_dir=project_dir)
        return rec

    def resolve_orchestrator(
        self,
        project_dir: Path,
        *,
        auto_seed: bool = True,
    ) -> Specialist | None:
        """Resolve the orchestrator singleton for *project_dir*.

        With ``auto_seed=True`` (default), the per-project record is
        created on first call using the orchestrator seed (read-only
        seed view -> persisted Specialist with is_orchestrator=True).
        Returns None only if the seed is missing (corrupt install).
        """
        store = self._project_store(project_dir)
        existing = store.get(ORCHESTRATOR_NAME)
        if existing is not None:
            return existing
        if not auto_seed:
            return None
        seed_def = self._seed_defs.get(ORCHESTRATOR_NAME)
        if seed_def is None:
            logger.warning(
                "Orchestrator seed missing from %s -- cannot auto-seed",
                project_dir,
            )
            return None
        rec = Specialist(
            name=ORCHESTRATOR_NAME,
            scope="project",
            is_orchestrator=True,
            role_ref=ORCHESTRATOR_ROLE_REF,
            description=seed_def.description,
            system_prompt=seed_def.prompt,
            harness=seed_def.harness,
            current_model=None,
        )
        store.upsert(rec)
        logger.info(
            "Auto-seeded orchestrator singleton for project %s", project_dir
        )
        return rec

    def list_resolved(
        self,
        project_dir: Path | None = None,
        *,
        include_seeds: bool = True,
    ) -> list[Specialist]:
        """All specialists the routing pool can see, in stable order.

        Order: project-scoped first (sorted by name), then global, then
        seeds (sorted by name). Dedup by name (project shadows global
        shadows seed). Excludes the orchestrator.
        """
        seen: set[str] = set()
        out: list[Specialist] = []

        def _add(rec: Specialist) -> None:
            if rec.name in seen or rec.is_orchestrator:
                return
            seen.add(rec.name)
            out.append(rec)

        if project_dir is not None:
            for r in sorted(
                self._project_store(project_dir).list(), key=lambda r: r.name
            ):
                _add(r)
        for r in sorted(self.global_store.list(), key=lambda r: r.name):
            # A scope="seed" record here is a model/harness OVERRIDE,
            # not a specialist — skip it and let the seed loop below
            # add the merged view (this also stops stale baked harness
            # defaults on old overrides leaking into the list). The
            # name is deliberately NOT marked seen: the view still
            # needs adding. (Orphan overrides with no seed def simply
            # disappear from the pool.)
            if r.scope == "seed":
                continue
            _add(r)
        if include_seeds:
            for seed_name in sorted(self._seed_defs):
                if seed_name == ORCHESTRATOR_NAME:
                    continue  # orchestrator isn't a routing-pool member
                view = self._seed_view(seed_name)
                if view is not None:
                    _add(view)
        return out

    # ---- write API (gated) -----------------------------------------------

    def create(
        self,
        rec: Specialist,
        project_dir: Path | None = None,
    ) -> Specialist:
        """Insert *rec*; raise ``ValueError`` on collision or orchestrator."""
        if rec.is_orchestrator:
            raise ValueError(
                "cannot create a specialist with is_orchestrator=True via the API; "
                "the orchestrator is auto-seeded via resolve_orchestrator()"
            )
        if rec.name == ORCHESTRATOR_NAME:
            raise ValueError(f"name '{ORCHESTRATOR_NAME}' is reserved for the orchestrator")
        # 2026-10-02 security pass: specialist names become worktree
        # paths, serve log filenames and branch components — constrain
        # them to the slug charset at creation so no later consumer
        # has to remember (see sweave/security.py).
        from sweave.security import UnsafeIdentifier, require_strict_identifier

        try:
            require_strict_identifier(rec.name, field="specialist name")
        except UnsafeIdentifier as e:
            raise ValueError(str(e)) from e
        if rec.scope == "seed":
            raise ValueError(
                "scope 'seed' records cannot be created; seeds are derived views "
                "over sweave/agents/*/config.yaml"
            )
        store = self._project_store(project_dir) if project_dir is not None else None
        if store is None:
            if rec.scope == "project":
                raise ValueError("project-scope create requires project_dir")
            store = self.global_store
        if store.exists(rec.name):
            raise ValueError(f"specialist '{rec.name}' already exists in scope")
        store.upsert(rec)
        return rec

    def update(
        self,
        rec: Specialist,
        project_dir: Path | None = None,
    ) -> Specialist:
        """Replace *rec* in its store."""
        if rec.is_orchestrator:
            raise ValueError(
                "cannot overwrite an is_orchestrator=True record via update(); "
                "use resolve_orchestrator() to access the singleton"
            )
        if rec.scope == "seed":
            # Defence in depth: a seed VIEW must never be written back to
            # a persistent store (that materializes a shadow copy that
            # hides the seed -- the 2026-09-03 backend-specialist leak).
            # Per-seed model/harness choices go through set_seed_model()
            # / set_seed_harness().
            raise ValueError(
                "'seed' is a read-only view; edit the config.yaml, or use "
                "set_seed_model()/set_seed_harness()/set_seed_worktree_policy() "
                "for the per-seed choices"
            )
        # The store follows ``rec.scope``, NOT the caller's
        # project_dir. Passing a project_dir used to be enough to
        # route the write into that project's store whatever the
        # record's scope, which is how a ``scope="global"`` record
        # ended up living in ``sweave/.sweave/agents.json``: the
        # global config was shadowed by a project copy of itself, so a
        # later resolve() in that project read the shadow and every
        # other project read the original. ``project_dir`` is now only
        # the directory a ``scope="project"`` record writes into.
        if rec.scope == "project":
            if project_dir is None:
                raise ValueError("project-scope update requires project_dir")
            store = self._project_store(project_dir)
        else:
            store = self.global_store
        store.upsert(rec)
        return rec

    def set_seed_model(
        self,
        name: str,
        ref: ModelRef | None,
    ) -> Specialist:
        """Persist the per-seed model choice for seed *name* and return
        the merged seed view.

        Writes a minimal seed override (model-only) into the global
        store; the derived seed view picks it up at resolve time. The
        returned record is a transient merged view (scope stays
        "seed"); it must never be re-persisted via :meth:`update`.
        A pre-existing harness/worktree-policy choice on the override
        is preserved.
        """
        seed_def = self._find_seed_def(name)
        if seed_def is None:
            raise ValueError(f"'{name}' is not a seed specialist")
        ov = _make_seed_override(
            name=seed_def.name,
            role_ref=seed_def.role,
            model_ref=ref,
            harness_override=self._seed_harness_choice(seed_def.name),
            worktree_policy=self._seed_worktree_choice(seed_def.name),
        )
        self.global_store.upsert(ov)
        return self._seed_view(seed_def.name) or ov

    def set_seed_harness(self, name: str, harness: str | None) -> Specialist:
        """Persist the per-seed harness choice for seed *name*.

        ``None`` (or empty) clears the choice back to inheriting the
        seed YAML; otherwise the name must be a registered harness
        (validated here so a typo can't strand a seed). Merges with
        any pre-existing model choice on the override. Returns the
        merged seed view (transient — never re-persist via
        :meth:`update`).
        """
        from sweave.harness.base import harness_registry

        seed_def = self._find_seed_def(name)
        if seed_def is None:
            raise ValueError(f"'{name}' is not a seed specialist")
        clean = (harness or "").strip() or None
        if clean is not None and harness_registry.get(clean) is None:
            known = ", ".join(sorted(harness_registry.list())) or "(none)"
            raise ValueError(f"unknown harness {clean!r} (known: {known})")
        existing = self.global_store.get(seed_def.name)
        model_ref = (
            existing.model_ref
            if existing is not None and existing.scope == "seed"
            else None
        )
        ov = _make_seed_override(
            name=seed_def.name,
            role_ref=seed_def.role,
            model_ref=model_ref,
            harness_override=clean,
            worktree_policy=self._seed_worktree_choice(seed_def.name),
        )
        self.global_store.upsert(ov)
        return self._seed_view(seed_def.name) or ov

    def _seed_harness_choice(self, name: str) -> str | None:
        """Current harness choice on the seed override (None = inherit)."""
        existing = self.global_store.get(name)
        if existing is not None and existing.scope == "seed":
            return existing.harness_override
        return None

    def _seed_worktree_choice(self, name: str) -> str:
        """Current worktree-policy choice on the seed override
        (default = never chose — choosing ``isolated`` explicitly is
        behaviorally identical)."""
        existing = self.global_store.get(name)
        if existing is not None and existing.scope == "seed":
            try:
                return validate_worktree_policy(
                    existing.worktree_policy or DEFAULT_WORKTREE_POLICY
                )
            except ValueError:
                return DEFAULT_WORKTREE_POLICY
        return DEFAULT_WORKTREE_POLICY

    def set_seed_worktree_policy(
        self, name: str, policy: str | None
    ) -> Specialist:
        """Persist the per-seed worktree-policy choice for seed *name*.

        ``None`` (or empty) clears the choice back to ``isolated``;
        otherwise the value must be a known policy (validated here so
        a typo can't strand a seed). Merges with any pre-existing
        model/harness choices on the override. Returns the merged seed
        view (transient — never re-persist via :meth:`update`).
        """
        seed_def = self._find_seed_def(name)
        if seed_def is None:
            raise ValueError(f"'{name}' is not a seed specialist")
        clean = (policy or "").strip() or DEFAULT_WORKTREE_POLICY
        validate_worktree_policy(clean)
        existing = self.global_store.get(seed_def.name)
        model_ref = (
            existing.model_ref
            if existing is not None and existing.scope == "seed"
            else None
        )
        ov = _make_seed_override(
            name=seed_def.name,
            role_ref=seed_def.role,
            model_ref=model_ref,
            harness_override=self._seed_harness_choice(seed_def.name),
            worktree_policy=clean,
        )
        self.global_store.upsert(ov)
        return self._seed_view(seed_def.name) or ov

    def delete(
        self,
        name: str,
        project_dir: Path | None = None,
    ) -> bool:
        """Remove *name*. Orchestrator name -> refused."""
        if name == ORCHESTRATOR_NAME:
            raise ValueError(
                f"name '{ORCHESTRATOR_NAME}' is reserved for the orchestrator; "
                "cannot delete the singleton"
            )
        store = self._project_store(project_dir) if project_dir is not None else None
        if store is None:
            store = self.global_store
        return store.delete(name)
