from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class HarnessConfig(BaseModel):
    """Configuration for a specific harness."""
    command: str = "opencode"
    serve_args: list[str] = Field(default_factory=lambda: ["--port", "0"])
    env: dict[str, str] = Field(default_factory=dict)


class HarnessSettings(BaseModel):
    """Harness configuration.

    The default is the built-in engine: a fresh clone runs with
    nothing to install (no external harness binary). Select
    ``"opencode"`` per specialist / project / task when you want it.
    """
    default: str = "sweave-engine"
    opencode: HarnessConfig = Field(default_factory=HarnessConfig)
    # Future: claude_code, codex, acp_custom


class HindsightConfig(BaseModel):
    """Hindsight memory configuration."""
    mode: Literal["embedded_slim", "docker_full", "docker_slim", "cloud"] = "embedded_slim"
    api_key: str | None = None
    api_url: HttpUrl | None = None
    embeddings_provider: Literal["openai", "cohere", "tei", "local"] = "openai"
    embeddings_api_key: str | None = None
    embeddings_model: str = "text-embedding-3-small"
    reranker_provider: Literal["openai", "cohere", "tei", "local"] = "openai"
    reranker_api_key: str | None = None
    bank_id: str = "project-memory"


class MemoryConfig(BaseModel):
    """Memory backend configuration."""
    backend: Literal["hindsight", "none"] = "hindsight"
    hindsight: HindsightConfig = Field(default_factory=HindsightConfig)


class GitConfig(BaseModel):
    """Git/worktree configuration."""
    provider: Literal["github", "gitlab", "local"] = "github"
    token: str | None = None
    worktree_base: str = ".worktrees"
    auto_pr: bool = True
    pr_base_branch: str = "main"


class ModelAlias(BaseModel):
    """Model alias with metadata."""
    name: str
    provider: str = "opencode"
    description: str | None = None


class ModelsConfig(BaseModel):
    """Models configuration.

    Single global model list grouped by provider (no per-role lists).
    ``default`` is the qualified ``provider/model`` used for the
    orchestrator and any specialist without an explicit
    ``current_model``. Persisted in models.yaml under ``models:``.
    """
    registry_path: str = "models.yaml"
    rules_path: str = "rules.yaml"
    hot_reload: bool = True
    providers: dict[str, list[str]] = Field(default_factory=dict)
    default: str | None = None


class TitlingConfig(BaseModel):
    """Session auto-title configuration (global-only, never overlaid).

    ``model`` is an optional qualified ``provider/model`` used for
    the background title micro-turn. None = automatic: the cheapest
    text-capable $0 model that is engine-reachable and keyed right
    now (free-tier-first, never paid). The picker constrains nothing
    at runtime — an unreachable pick fails the silent micro-turn and
    the timestamp name stands.
    """
    model: str | None = None

class RoutingRule(BaseModel):
    """Single routing rule."""
    pattern: str
    agent: str
    model: str | None = None


class RoutingConfig(BaseModel):
    """Routing rules configuration."""
    routes: list[RoutingRule] = Field(default_factory=list)
    fallback: Literal["llm", "first"] = "llm"
    # M1.6: chain budget (coordination tokens per deferral chain).
    # Counts only orchestrator turns + defer payloads + inter-specialist
    # result summaries -- specialist internal work is opaque by
    # design (the opencode v2 stream exposes no per-turn token count).
    # Plan ruling 2026-08-30: default 200K.
    chain_budget: int = 200_000
    # Depth cap on the deferral chain. Plan ruling: orchestrator depth
    # is 0; a child has depth 1; depth 2 = grandchild (orchestrator ->
    # specialist -> defer -> orchestrator -> peer). Plan ruling
    # 2026-08-30: default 2.
    max_depth: int = 2
    # Per-turn wall-clock cap (seconds) for a managed specialist /
    # orchestrator agent turn (JobRunner._bounded_turn + ChatLoop).
    # Supervisor P3 (2026-09-15 ruling): this is the RUNAWAY FUSE,
    # not the execution bound — pulses govern healthy turns (they
    # extend the fuse indefinitely) and the fuse bounds uncertain
    # silence only. Default 4h (was 30 min pre-supervisor, when the
    # cap itself killed healthy work — incident f774d84b). Per-turn
    # overlays (`routing.turn_timeout_s` per project) still win.
    #
    # Bound: 0 < turn_timeout_s <= 14_400 (4 hours). Justification:
    # (a) the M1.12 beacon machinery already multiplies the effective
    # wall-clock by up to (extensions+1)x, so the base budget must
    # stay a single-turn cap, not a session cap; (b) each turn holds
    # a per-specialist serve process alive — beyond ~4h a "turn" is a
    # wedged serve, and leaked serves compound forever; (c) 4h keeps
    # the boutique single-digit-hour ceiling aligned with opencode's
    # own practical turn sizes. Anything <= 0 makes wait_for fire
    # instantly (turn can never succeed); anything > 4h is
    # almost certainly a typo (hours entered as seconds).
    turn_timeout_s: float = 14400.0

    @field_validator("turn_timeout_s")
    @classmethod
    def _validate_turn_timeout(cls, v: float) -> float:
        if v <= 0:
            raise ValueError("turn_timeout_s must be > 0 (seconds)")
        if v > 14_400:
            raise ValueError(
                "turn_timeout_s must be <= 14400s (4h): beyond that a "
                "turn is a wedged serve, not a turn"
            )
        return v

    # Provider-call retries per engine turn (user ruling: wait and
    # retry like opencode, at least 3). Counts retries AFTER the first
    # provider attempt (opencode RETRY_MAX_RETRIES semantics: 3 → up
    # to 4 tries). Applies to transient failures only (429 / 5xx /
    # rate-limit / network-down / timeouts); auth, bad-request,
    # quota-exhausted and context-overflow never retry. Lives beside
    # turn_timeout_s: same per-turn scope, same hot-reload path. The
    # sidecar defaults to 3 when a turn carries no value (specialist
    # turns), so this knob binds the chat path explicitly.
    turn_retries: int = 3

    @field_validator("turn_retries")
    @classmethod
    def _validate_turn_retries(cls, v: int) -> int:
        if v < 0:
            raise ValueError("turn_retries must be >= 0 (0 disables retry)")
        if v > 10:
            raise ValueError(
                "turn_retries must be <= 10: beyond that a turn is "
                "hammering a dead provider, not recovering"
            )
        return v

    # Review fix-round posture (M2.2 follow-up, user ruling
    # 2026-09-15): what a ``request_changes`` verdict DOES.
    # ``direct`` = spawn the fix child immediately (fire-and-forget,
    # the default); ``supervised`` = record the verdict only and park
    # the proposal — a human spawns it via the fix-round endpoint
    # (confirming/overriding the assignee first). A user toggle in
    # routing (never an LLM parameter — the verdict call names the
    # WHO via ``fix_assignee``, never the HOW); per-project
    # overlayable like every other routing scalar.
    review_fix_mode: Literal["direct", "supervised"] = "direct"

    # Bound on the request-changes ping-pong (M2.2 follow-up): the
    # Nth fix child carries fix_round=N; a round beyond this max is
    # refused (verdict still records — judgment is never blocked,
    # only the auto-retry). 0 disables fix rounds entirely.
    review_fix_max_rounds: int = 2

    @field_validator("review_fix_max_rounds")
    @classmethod
    def _validate_review_fix_max_rounds(cls, v: int) -> int:
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("review_fix_max_rounds must be an integer >= 0 (0 disables fix rounds)")
        if v < 0:
            raise ValueError("review_fix_max_rounds must be >= 0 (0 disables fix rounds)")
        if v > 10:
            raise ValueError(
                "review_fix_max_rounds must be <= 10: beyond that a review "
                "is ping-ponging, not converging"
            )
        return v

    # Session handoff v1: whether a session may hand work off to a new
    # session. auto = hand off without asking; confirm = ask the human
    # first (default); disabled = the hand_off tool is refused. Resolved
    # session -> project -> global -> default (sweave/runtime/handoff.py).
    # Human-initiated handoffs bypass this policy.
    handoff_policy: Literal["auto", "confirm", "disabled"] = "confirm"


class ServerConfig(BaseModel):
    """Server configuration."""
    host: str = "127.0.0.1"
    port: int = 8080


class PermissionsConfig(BaseModel):
    """Permission-grant policy knobs (HARNESS_HARDENING_PLAN B2,
    amended by the user ruling round 2, 2026-11-23).

    The secret-store GUARD is an invariant — always on, no on/off knob
    (AGENTS.md B2: mechanisms carry invariants). What a project
    configures is the LIMIT at which a folder is considered
    significant: the breadth rule. Evidenced defaults (AGENTS.md B2 —
    policies ship with the evidence that picked them and the knob to
    change them), per-project overridable via
    ``{project}/.sweave/config.yaml``:

    ``folder_scope: true``
        "Always allow" on a path-keyed permission ask grants the
        containing folder and everything under it, everywhere (the
        engine guard still refuses insignificant folders). Evidence
        for the default: the 2026-11-23 dogfood Step 3 run stopped
        twice for sibling ``%TEMP%`` commit-message files
        (``sweave-step3-commit1.txt`` then ``...commit2.txt``) because
        the pre-B2 exact-path grant made "always" behave as "once".
        Would change to ``False`` if folder scope proves too broad in
        practice (an agent earning a folder grant it should not have).
    ``max_subfolders_for_folder_grant: 64``
        The breadth rule: a folder with MORE direct subfolders than
        this stays exact-path (reason on the card: "has N subfolders
        (over the 64 folder-grant limit)"). DIRECT subfolders only —
        a bounded, cheap one-level count; the ruling's threat model
        ("a grant on the user folder would cover too much") is about
        its direct children, and a bounded count is O(N) on any
        folder size. ``0`` = never folder-grant (negative is rejected).
        Measured evidence (Windows dev machine, 2026-11-23, direct
        children): ``os.tmpdir()`` 6,027; ``C:\\Users\\user`` (the
        ruling's motivating example) 96; ``AppData\\Local`` 180; a
        fresh ``mkdtemp`` 0. 64 sits between the user folder (96 —
        refused, per the ruling) and the scratch/project scale
        (single digits to tens); a real tree grant (a repo root,
        ~10-30 children) stays folder-scoped. REMOVED alongside:
        ``guard_secret_stores`` — it shipped as a no-op (nothing
        consumed it; the engine guard never had a wire knob), and a
        knob that cannot change behavior is a control that lies.
    """

    folder_scope: bool = True
    max_subfolders_for_folder_grant: int = 64

    @field_validator("max_subfolders_for_folder_grant", mode="before")
    @classmethod
    def _validate_max_subfolders(cls, v: Any) -> Any:
        # mode="before": pydantic would silently coerce True -> 1 (and
        # 1.0 -> 1) — a bool is a typo, not a limit.
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("max_subfolders_for_folder_grant must be an integer")
        if v < 0:
            # 0 = never folder-grant (an explicit, coherent posture);
            # negative is a typo, not a posture.
            raise ValueError("max_subfolders_for_folder_grant must be >= 0")
        return v


class LimitsConfig(BaseModel):
    """Per-project cost limits (HARNESS_HARDENING_PLAN A3b).

    Global ``~/.sweave/config.yaml`` and the project overlay
    ``{project}/.sweave/config.yaml`` (field-level merge):

    ``max_steps: null``
        The run's total step ceiling. ``null`` (the default) = no
        ceiling: ruling 4 (user-locked 2026-11-23). Evidence for the
        default: the removed 150/300 engine values stopped healthy
        turns in the Step 3, B2 and A4 dogfood runs (a specialist ran
        322 steps over one keep; the A4 reviewer reached 300 mid-gate),
        while health is the engine guards' job (doom, stuckness,
        failure volume, the repeated-command ask), not a total's. A
        set value is a cost choice: on a trip the run asks keep/stop
        (``_ceiling_hold``), never kills. Would change if an unattended
        run burns budget with every guard silent; that is evidence for
        a guard, not for a default total.

    ``compact_at_tokens: null``
        Roughly how many tokens of history an engine turn holds before
        it summarises the older part (cost pass, user ruling
        2026-11-29). ``null`` (the default) = 40% of the model's
        context window (400k on a 1M model): the engine's own
        model-sized trigger. Evidence for the default: in the six
        largest dogfood specialist runs the median per-step context
        was 82-181k and the peak ~250k, so no run reached it and no
        summary ever cut a detail the agent needed. A lower value
        cuts the cost of every later step (each re-reads the history)
        at the price of one summary call and a possible lost detail.
        Would change on a run whose cost is dominated by steps far
        above ~150k, or a summary that drops what the next steps need.
        Minimum 1000; a value above the engine's largest point
        (0.8 of the window) acts as that largest point.
    """

    max_steps: int | None = None
    compact_at_tokens: int | None = None

    @field_validator("compact_at_tokens", mode="before")
    @classmethod
    def _validate_compact_at(cls, v: Any) -> Any:
        if v is None:
            return v
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("compact_at_tokens must be an integer or null")
        if v < 1000:
            raise ValueError("compact_at_tokens must be >= 1000 (null = the model default)")
        return v

    @field_validator("max_steps", mode="before")
    @classmethod
    def _validate_max_steps(cls, v: Any) -> Any:
        # mode="before": pydantic would coerce True -> 1 and "200" ->
        # 200; a bool or a string is a typo, not a ceiling.
        if v is None:
            return v
        if isinstance(v, bool) or not isinstance(v, int):
            raise ValueError("max_steps must be an integer or null")
        if v < 1:
            raise ValueError("max_steps must be >= 1 (null = no ceiling)")
        return v


def _usd_or_none(value: Any, name: str) -> Any:
    # mode="before": pydantic would coerce True -> 1.0 and "5" -> 5.0;
    # a bool or a string is a typo, not a dollar limit.
    if value is None:
        return value
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"{name} must be a number of US dollars or null")
    if value < 0:
        raise ValueError(f"{name} must be >= 0 (null = no limit)")
    return value


class SpendGlobalConfig(BaseModel):
    """The global spending limit (spend limits spec, user rulings
    2026-11-29). A hard stop: once pay-per-use spend in the current
    window reaches ``limit_usd`` every running and future session
    halts. ``period``: ``day`` / ``month`` (server-local calendar) or
    ``manual`` (since ``reset_at``, written only by the Reset button).
    ``warn_at``: the soft-warning fraction — an evidenced default
    (LiteLLM soft budgets; would change if the warning proves noisy).
    """

    limit_usd: float | None = None
    period: Literal["day", "month", "manual"] = "month"
    reset_at: datetime | None = None
    warn_at: float = 0.8

    @field_validator("limit_usd", mode="before")
    @classmethod
    def _validate_limit(cls, v: Any) -> Any:
        return _usd_or_none(v, "spend.global.limit_usd")

    @field_validator("warn_at")
    @classmethod
    def _validate_warn(cls, v: float) -> float:
        if not 0 < v <= 1:
            raise ValueError("spend.global.warn_at must be in (0, 1]")
        return v


class SpendPerRunConfig(BaseModel):
    """The default per-run limit (null = off). A run = one user message
    and everything it triggers (one ``chain_root_id``); at the limit the
    run pauses before its next model call and asks keep/stop."""

    limit_usd: float | None = None

    @field_validator("limit_usd", mode="before")
    @classmethod
    def _validate_limit(cls, v: Any) -> Any:
        return _usd_or_none(v, "spend.per_run.limit_usd")


class SpendConfig(BaseModel):
    """Spend limits and provider billing types. GLOBAL-ONLY: never in
    ``OVERRIDABLE_SECTIONS`` — a project overlay cannot loosen a limit
    (an invariant, so no knob). ``billing`` overrides the code defaults
    in ``sweave/spend/billing.py``."""

    model_config = ConfigDict(populate_by_name=True)

    global_: SpendGlobalConfig = Field(default_factory=SpendGlobalConfig, alias="global")
    per_run: SpendPerRunConfig = Field(default_factory=SpendPerRunConfig)
    billing: dict[str, Literal["pay_per_use", "subscription"]] = Field(default_factory=dict)


class SweaveConfig(BaseSettings):
    """Main Sweave configuration."""
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        extra="ignore",
    )

    server: ServerConfig = Field(default_factory=ServerConfig)
    harness: HarnessSettings = Field(default_factory=HarnessSettings)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    git: GitConfig = Field(default_factory=GitConfig)
    models: ModelsConfig = Field(default_factory=ModelsConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    titling: TitlingConfig = Field(default_factory=TitlingConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    spend: SpendConfig = Field(default_factory=SpendConfig)

    @field_validator("titling", mode="before")
    @classmethod
    def _coerce_titling(cls, value: Any) -> Any:
        # A hand-written empty `titling:` key parses as a null
        # mapping — coerce to defaults instead of crashing the load.
        return {} if value is None else value

    @classmethod
    def from_yaml(cls, path: Path) -> SweaveConfig:
        import yaml
        with open(path, encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return cls(**data)

    def to_yaml(self, path: Path) -> None:
        import yaml
        with open(path, "w") as f:
            yaml.safe_dump(self.model_dump(exclude_none=True), f, sort_keys=False)


@dataclass
class AgentSpec:
    """Specification for spawning a specialist agent."""
    name: str
    role: str
    model: str
    system_prompt: str
    worktree_path: Path
    memory_bank: str
    tools: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    harness: str = "sweave-engine"
    # The selected variant, beside ``model`` (never a ``+`` in it).
    variant: str | None = None
