# Provider Spend Limits Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

Status: done (2026-11-29) — all 9 tasks landed (engine v5 gate, meter, gate, backstop, API, UI); the global halt was verified live, the per-run pause by tests only (OpenCode Go quota hit during the live check).

**Goal:** Sweave meters pay-per-use spend live, halts everything at a global
limit, pauses a run at its per-run limit to ask keep/stop, and shows fuller
per-provider pages.

**Architecture:** A pre-call gate. Before every provider call the engine asks
Sweave `POST /api/engine/spend-gate` → go / wait / halt. Sweave computes the
verdict from a spend meter, an in-memory projection of the trace events every
harness already writes (the single writer). Limits live in a global-only
`spend:` config section and on the Session record.

**Tech Stack:** Python 3.14 / FastAPI / pydantic v2; zero-dep Node sidecar
(`sweave-engine`, `node:test`); React 18 + TS + React Query + Tailwind (vitest).

**Spec:** `docs/superpowers/specs/2026-11-29-provider-spend-limits-design.md`
(approved 2026-11-29). Read it first; its Owners table binds every task.

## Starting point (verified against the code 2026-11-29)

| Invariant touched | Owner today | Where |
|---|---|---|
| What a call cost | trace events written by `TraceLog.append` | `sweave/runtime/trace_log.py:93`; engine adapter writes `step.boundary`/`tokens_used` at `sweave/harness/engine.py:875-905`; opencode at `sweave/harness/opencode.py:611-641` |
| Price of a token | `price_for_events` | `sweave/stats/pricing.py:94` (cache legs ignored today); callers `ledger.py:303`, `session_usage.py:514`, `detail_view.py:194` |
| END-vs-step token rule | `_turn_tokens` | `sweave/stats/ledger.py:243` (END `tokens_used` wins; step fallback drops the engine's placeholder `cost: 0`) |
| Run identity | `Delegation.chain_root_id` | a chat turn is its own root (`chain_root_id is None`), children carry the turn's id (GOTCHAS "Delegation & Session schema" §0) |
| Human questions | `EscalationStore`, one slot per delegation | `sweave/runtime/escalation.py:331` `create_or_reuse(delegation_id, question, options, kind, audience, timeout_seconds, metadata, reuse_request_id)` |
| Engine→Sweave ask round-trip | `callEnginePermission` (create + poll) | `sweave-engine/src/sweave.js:692`; endpoint `sweave/web/routers/engine.py:210`, token guard `_check_mcp_token` |
| Engine protocol version | `PROTOCOL_VERSION` | `sweave/engine/protocol.py:27` = `"4"`, mirror `sweave-engine/src/serve.js:32`, pin `tests/test_engine_protocol.py:300` |
| Config overlay | `get_for_project` allowlist (`permissions`, `limits`, …) | `sweave/config/manager.py:~804`; sections not listed are global-only |
| Session schema | `SESSION_SCHEMA_VERSION = 4` | `sweave/projects.py:27`; additive fields via `data.get(...)` in `from_dict` |
| Session usage header | `build_session_usage` → `SessionUsageBar.tsx` | `sweave/stats/session_usage.py`, route `sweave/web/routers/projects.py:338` |
| Provider settings UI | `ProvidersSettings` | `sweave-web/src/pages/Settings.tsx:707`; backend `sweave/web/routers/credentials.py:56` |

Token-count conventions that pricing must respect: engine traces report
`input` **inclusive** of cache read/write (chat semantics, GOTCHAS
"Anthropic prompt caching…"); opencode traces report `input` **exclusive**
of cache (opencode's own convention). Today nothing in the trace says which.

## Global Constraints

- Engine protocol becomes `"5"` (user ruling 2026-11-29), Python and `serve.js` in the same commit.
- USD only. Limits are `float | None`; `None` = off.
- Periods: `day | month | manual`; server local calendar.
- Billing defaults: `opencode-go` and `zai-coding-plan` = `subscription`; every other provider `pay_per_use`.
- Warn threshold default `0.8` of the global limit.
- The `spend` section is global-only: never added to the overlay allowlist; the gate reads `config_manager.get()`, never `get_for_project`.
- Gate fails closed: unreachable → no provider call.
- Error codes: `spend_halted` (global), `spend_stopped` (run stop), `spend_gate_unreachable`, `spend_unpriced` (run start, unpriced model).
- Question options exactly `keep going` / `stop`; skip/timeout = stop.
- Never log or return provider keys; balance responses reduced to numbers server-side.
- ruff line-length 100, `from __future__ import annotations`, pydantic v2.

## Review Focus

1. **Parallel specialists in one run** cross the per-run limit together → exactly one question on the chain root, every delegation waits on it, one answer releases all. (Task 4 test.)
2. **Root delegation's question slot already occupied** (a pending permission ask on the orchestrator turn) when the run crosses → gate keeps returning `wait`, creates the spend question once the slot frees; never overwrites the occupant. (Task 4 test.)
3. **Server restart mid-month** → the meter re-seeds and the global window total equals what it was before restart (same traces). (Task 3 test.)
4. **Manual reset at 14:00** → events before the reset stamp drop out of the window even on the same day. (Task 3 test.)
5. **Global limit lowered below current spend while runs are going** → the next gate call halts every pay-per-use run; subscription-provider runs continue. (Task 4 test.)

---

### Task 1: Cache-aware pricing with an explicit input basis

**Files:**
- Modify: `sweave/stats/pricing.py`
- Modify: `sweave/harness/engine.py:875-905` (trace payload), `sweave/harness/opencode.py:611-641`
- Test: `tests/test_stats_pricing.py`, `tests/test_stats_ledger.py`

**Interfaces:**
- Produces: `price_for_events(events, model, meta_entry=None) -> dict` (unchanged signature, new cache rule); `rates_from_meta` gains `cache_rates_from_meta(meta_entry) -> tuple[float | None, float | None]`; trace field `input_basis: "inclusive" | "exclusive"` on `step.boundary` and `tokens_used` events.

- [ ] **Step 1: Write the failing tests** in `tests/test_stats_pricing.py`:

```python
META = {"cost": {"input": 2, "output": 10, "cache_read": 0.1, "cache_write": 2.5}}

def test_inclusive_cache_legs_priced_at_cache_rates():
    ev = {"event": "tokens_used", "input": 1_000_000, "output": 0,
          "cache_read": 600_000, "cache_write": 100_000, "input_basis": "inclusive"}
    p = price_for_events([ev], "anthropic/claude-sonnet-5-5", META)
    # 300k uncached*2 + 600k*0.1 + 100k*2.5 per 1M = 0.6 + 0.06 + 0.25
    assert p["estimated_cost"] == 0.91 and p["source"] == "rates"

def test_exclusive_basis_adds_cache_on_top():
    ev = {"event": "tokens_used", "input": 300_000, "output": 0,
          "cache_read": 600_000, "cache_write": 100_000, "input_basis": "exclusive"}
    assert price_for_events([ev], "m", META)["estimated_cost"] == 0.91

def test_missing_basis_keeps_legacy_rule():
    ev = {"event": "tokens_used", "input": 1_000_000, "output": 0, "cache_read": 600_000}
    assert price_for_events([ev], "m", META)["estimated_cost"] == 2.0

def test_no_cache_rates_falls_back_to_input_rate():
    meta = {"cost": {"input": 2, "output": 10}}
    ev = {"event": "tokens_used", "input": 1_000_000, "output": 0,
          "cache_read": 600_000, "input_basis": "inclusive"}
    assert price_for_events([ev], "m", meta)["estimated_cost"] == 2.0
```

- [ ] **Step 2: Run** `python -m pytest tests/test_stats_pricing.py -q` — expect the three new cache tests to FAIL (legacy test passes).
- [ ] **Step 3: Implement.** Per event: when `input_basis` is present and both cache rates resolve, uncached = `input − cache_read − cache_write` (inclusive, floored at 0) or `input` (exclusive); cost = uncached×in + cache_read×cr + cache_write×cw + output×out. A cache leg with tokens but no rate prices at the input rate. Absent `input_basis` = today's rule exactly (old traces keep their numbers). Update the module docstring's "cache_* ignored v1" rule.
- [ ] **Step 4: Stamp the basis.** `harness/engine.py` adds `"input_basis": "inclusive"` to every traced `step.boundary`/`tokens_used` payload; `harness/opencode.py` adds `"input_basis": "exclusive"` to the ones it writes. Add one test per adapter asserting the field lands in the trace (extend the existing adapter trace tests; grep `step.boundary` in `tests/test_harness_engine*.py` / `tests/test_opencode*.py`).
- [ ] **Step 5: Run** `python -m pytest tests -n auto -q -k "pricing or ledger or session_usage or detail_view or harness"` — PASS.
- [ ] **Step 6: Commit** `pricing: cache legs at cache rates, with the trace's input basis` (message carries Question + Owner lines: owner = `pricing.py`; the adapters are the basis writers).

### Task 2: Spend config, billing types, Session controls

**Files:**
- Modify: `sweave/config/schemas.py` (new `SpendConfig`, `SpendGlobalConfig`, `SpendPerRunConfig`; `SweaveConfig.spend`), `sweave/config/manager.py` (writer `set_spend(...)`, `set_billing(provider, value)`, `reset_spend_window()`)
- Create: `sweave/spend/__init__.py`, `sweave/spend/billing.py`
- Modify: `sweave/projects.py` (Session v5 fields), `sweave/web/routers/projects.py` (new `PATCH /api/sessions/{session_id}/spend`)
- Test: `tests/test_spend_config.py`

**Interfaces:**
- Produces:
  - `SpendConfig(global_: SpendGlobalConfig (alias "global"), per_run: SpendPerRunConfig, billing: dict[str, Literal["pay_per_use","subscription"]])`
  - `SpendGlobalConfig(limit_usd: float | None = None, period: Literal["day","month","manual"] = "month", reset_at: datetime | None = None, warn_at: float = 0.8)`
  - `SpendPerRunConfig(limit_usd: float | None = None)`
  - `billing_type(provider: str, cfg: SpendConfig) -> Literal["pay_per_use","subscription"]` in `sweave/spend/billing.py`, defaults table `DEFAULT_SUBSCRIPTION = frozenset({"opencode-go", "zai-coding-plan"})`
  - Session fields `spend_meter_visible: bool = True`, `run_limit_armed: bool | None = None` (None = armed iff `per_run.limit_usd` set), `run_limit_override_usd: float | None = None`; `SESSION_SCHEMA_VERSION = 5`
  - `effective_run_limit(session, cfg) -> float | None`

**Deviation from the spec (record in the plan's amendment section at the end):** billing lives at `spend.billing.<provider>` rather than `providers.<id>.billing`, so the whole feature is one global-only section and `providers` keeps meaning the model registry's map.

- [ ] **Step 1: Write the failing tests:**
  - `test_spend_defaults` — `SweaveConfig().spend.global_.limit_usd is None`, period `"month"`, warn `0.8`.
  - `test_limits_reject_negative_and_bool` — `limit_usd=-1`, `True`, `"5"` raise; `warn_at` outside `(0, 1]` raises.
  - `test_billing_defaults` — `billing_type("opencode-go", cfg) == "subscription"`, `billing_type("anthropic", cfg) == "pay_per_use"`, an explicit `billing: {anthropic: subscription}` wins.
  - `test_spend_is_global_only` — a project overlay containing `spend: {global: {limit_usd: 9999}}` leaves `get_for_project(p).spend.global_.limit_usd` equal to the global value.
  - `test_session_v5_round_trip_and_v4_load` — `Session.from_dict` of a v4 dict yields the defaults; `to_dict` carries the three fields.
  - `test_effective_run_limit` — override wins; `run_limit_armed=False` → None; `None` armed-state follows the default.
  - `test_patch_session_spend_route` — PATCH sets the fields, 400 on negative override, 404 unknown session, publishes `session.spend_changed`.
- [ ] **Step 2: Run** `python -m pytest tests/test_spend_config.py -q` — FAIL (imports).
- [ ] **Step 3: Implement** the schemas (validators `mode="before"` like `LimitsConfig._validate_max_steps`), the manager writers (line-preserving block write, same technique as `set_titling_model`), `billing.py`, the Session fields (bump to 5 and document v5 in the schema comment), the PATCH route (persist through `save_session` — meta only, correct here since no message rows change).
- [ ] **Step 4: Run** the new tests plus `python -m pytest tests -n auto -q -k "config or session or projects"` — PASS.
- [ ] **Step 5: Commit** `spend: config section, billing types, session controls`.

### Task 3: Spend meter (projection of the trace)

**Files:**
- Modify: `sweave/runtime/trace_log.py` (listener hook)
- Create: `sweave/spend/meter.py`
- Modify: `sweave/web/state.py` / app lifespan (construct + seed the meter, register the listener)
- Test: `tests/test_spend_meter.py`

**Interfaces:**
- Consumes: `price_for_events` (Task 1), `billing_type` (Task 2), `SpendConfig`.
- Produces:
  - `add_trace_listener(fn: Callable[[dict], None]) -> Callable[[], None]` (returns remover) in `trace_log.py`; called after the line is written, with the pre-redaction record; a listener exception is logged and swallowed.
  - `class SpendMeter` with `__init__(*, resolve: Callable[[str], DelegationFacts | None], meta_of: Callable[[str], dict], clock: Callable[[], datetime])`, `seed(records_and_events: Iterable[tuple[DelegationFacts, list[dict]]]) -> None`, `observe(record: dict) -> None`, `window_spend(cfg: SpendConfig) -> WindowSpend`, `run_spend(chain_root_id: str) -> RunSpend`, `unpriced_models(chain_root_id: str) -> list[str]`.
  - `DelegationFacts(delegation_id, chain_root_id, session_id, model, provider)` dataclass (provider = prefix of `model` before `/`).
  - `WindowSpend(spent_usd: float, window_start: datetime, by_provider: dict[str, float], subscription_usd: float)`; `RunSpend(spent_usd: float, unpriced: bool)`.

Fold rule (the ledger's, so the agreement test can hold): per delegation keep the step-sum from `step.boundary` (skipping `handoff` boundaries) until an END `tokens_used` arrives, then that delegation's total is the `tokens_used` sum instead (never both). Price each delegation through `price_for_events` with the step-sum synthesized *without* a `cost` key (the ledger's `_turn_tokens` rule — the engine's `cost: 0` is a placeholder). Window membership by event `ts` ≥ window start (day: local midnight; month: local first-of-month; manual: `reset_at`, or epoch when unset). A delegation whose events straddle the boundary contributes only its in-window events (price the in-window subset).

- [ ] **Step 1: Write the failing tests:**
  - `test_step_sum_then_end_event_replaces_it` — two step events then a `tokens_used` with larger totals → spend equals the `tokens_used` price, not the sum of both.
  - `test_engine_placeholder_cost_zero_is_not_free` — step events with `cost: 0` and rates in meta → priced by rates, `source == "rates"`.
  - `test_subscription_spend_excluded_from_window` — an `opencode-go` delegation counts in `subscription_usd`, not `spent_usd`.
  - `test_manual_reset_same_day` — events at 13:00 and 15:00, `reset_at` 14:00 → only the 15:00 event counts.
  - `test_reseed_matches_live` — observe events live; build a fresh meter, `seed()` the same events → equal `window_spend`.
  - `test_meter_agrees_with_ledger` — for a fixture of records + traces (reuse `tests/test_stats_ledger.py` fixtures), period `manual` with no reset: `window_spend.spent_usd + subscription_usd` == ledger `totals.estimated_cost` (the A3 agreement assertion).
  - `test_unpriced_model_reported` — pay-per-use model with no rates, no provider cost → `run_spend(...).unpriced` True and listed by `unpriced_models`.
  - `test_trace_listener_called_and_isolated` — a raising listener does not break `TraceLog.append`; a second listener still receives the record.
- [ ] **Step 2: Run** `python -m pytest tests/test_spend_meter.py -q` — FAIL.
- [ ] **Step 3: Implement** the hook and `meter.py`. `resolve` looks the delegation up in the per-project stores (cache facts per delegation id; a miss = ignore the event). Seed at lifespan start from the delegation stores + `read_trace`, restricted to traces modified since the earliest window start in use (month start or `reset_at`).
- [ ] **Step 4: Run** the meter tests and `python -m pytest tests -n auto -q -k "trace or ledger"` — PASS.
- [ ] **Step 5: Commit** `spend: live meter projected from trace events`.

### Task 4: Spend gate + engine endpoint

**Files:**
- Create: `sweave/spend/gate.py`
- Modify: `sweave/web/routers/engine.py` (new route)
- Test: `tests/test_spend_gate.py`

**Interfaces:**
- Consumes: `SpendMeter` (Task 3), `effective_run_limit`, `billing_type` (Task 2), `EscalationStore`.
- Produces:
  - `class SpendGate(meter, escalation_store, config_manager, project_manager, publish)` with `async verdict(delegation_id: str, *, at_start: bool = False) -> Verdict`.
  - `Verdict(verdict: Literal["go","wait","halt"], code: str | None, reason: str, spent_usd: float | None, limit_usd: float | None)`; `code` ∈ `spend_halted | spend_stopped | spend_unpriced | None`.
  - `POST /api/engine/spend-gate` body `{"delegation_id": str, "at_start": bool}` → `Verdict` as JSON; `_check_mcp_token` guarded; unknown delegation → `go` (no Sweave record = not ours to meter, same as today).
  - Run allowance memory: `dict[chain_root_id, float]`, in-process only (runs do not survive a restart).

Order in `verdict`: (1) delegation's provider is subscription → `go`. (2) `at_start` and any limit armed and `meter.unpriced_models(root)` non-empty or this model unpriced → `halt`/`spend_unpriced`, reason names the model and both remedies (mark subscription; add rates under `models.custom.yaml` `meta:`). (3) global window spend ≥ limit → `halt`/`spend_halted`; if the root has a pending `kind="spend"` question, skip it. (4) per-run: limit = allowance.get(root) or `effective_run_limit(root session)`; run spend ≥ limit → look at the root's escalation slot: answered `keep going` → allowance = spent + base limit, close, `go`; answered `stop`/skipped/timeout → `halt`/`spend_stopped`; pending spend question → `wait`; slot free → `create_or_reuse(delegation_id=root, kind="spend", audience="human", timeout_seconds=None, options=["keep going","stop"], question=…, metadata={"spend": True, "spent_usd":…, "limit_usd":…})` → `wait`; slot held by another kind → `wait`. If the limit was raised above spend while a spend question is pending → skip that question, `go`. (5) global ≥ `warn_at`×limit and not yet warned this window → publish `spend.warning` once. (6) `go`.

Question text exactly: `This run has spent $X.XX of its $Y.YY limit. Keep going (another $Y.YY) or stop?`

- [ ] **Step 1: Write the failing tests** (fake meter + real `EscalationStore` on tmp):
  - `test_subscription_always_goes`
  - `test_global_halt_beats_everything` — also asserts a pending spend question is skipped.
  - `test_global_lowered_mid_run_halts_pay_per_use_only` (Review Focus 5)
  - `test_run_limit_raises_one_question_for_parallel_children` — three delegations sharing a root all get `wait`; exactly one escalation exists, on the root (Review Focus 1).
  - `test_keep_going_extends_allowance_by_one_limit` — answer `keep going` → all three get `go`; spend rising past spent+limit asks again.
  - `test_stop_and_skip_halt_with_spend_stopped`
  - `test_occupied_slot_waits_without_overwriting` (Review Focus 2) — a pending `kind="permission"` on the root stays untouched; after it is answered the spend question appears.
  - `test_raising_override_releases_wait` — PATCH-equivalent override above spend → `go`, question skipped.
  - `test_unpriced_refused_at_start_only_when_armed`
  - `test_warning_published_once_per_window`
  - `test_endpoint_requires_token_and_returns_verdict` — 401/403 without the MCP token; shape matches `Verdict`.
- [ ] **Step 2: Run** `python -m pytest tests/test_spend_gate.py -q` — FAIL.
- [ ] **Step 3: Implement** `gate.py` and the route (construct `SpendGate` on `AppState` beside the meter).
- [ ] **Step 4: Check the turn timer re-arms under a pending `kind="spend"` question**: grep the chat loop's timer re-arm predicate (`sweave/chat/loop.py`, search "re-arm"); if it filters on kind, include `"spend"`; add a test beside the existing re-arm test.
- [ ] **Step 5: Run** the gate tests and `python -m pytest tests -n auto -q -k "escalation or engine_permission or chat_loop"` — PASS.
- [ ] **Step 6: Commit** `spend: the gate and its engine endpoint`.

### Task 5: Engine protocol v5 and the pre-call check

**Files:**
- Modify: `sweave/engine/protocol.py` (`PROTOCOL_VERSION = "5"`, v5 changelog line, `SPEND_ERRORS` tuple), `tests/test_engine_protocol.py:300`
- Modify: `sweave-engine/src/serve.js:32`, `sweave-engine/src/sweave.js` (new `callSpendGate`), `sweave-engine/src/loop.js` (before `providerStream` at `:1453` and in `runCompaction` at `:1123`; plus once at run start with `at_start: true`)
- Modify: the Python turn-error path so spend codes are not treated as ceiling trips (`is_ceiling_trip_error` must return False for them) and the error text reaches the user verbatim
- Modify: `sweave/skills/sweave-harness/SKILL.md` (a deferred child can now fail with the spend codes; what the orchestrator should do: report to the human, do not re-defer) + extend the drift guard in `tests/test_engine_context.py`
- Test: `sweave-engine/test/spend-gate.test.mjs`, `tests/test_engine_spend_errors.py`

**Interfaces:**
- Consumes: `POST /api/engine/spend-gate` (Task 4).
- Produces: `callSpendGate({ delegationId, atStart }, isAborted, signal) -> Promise<{verdict, code, reason, spent_usd, limit_usd}>` in `sweave.js`; thrown errors `{ code: "spend_halted" | "spend_stopped" | "spend_unpriced" | "spend_gate_unreachable" }` with message `"<reason> — partial work is kept"`.

Engine rules: no `delegationId` → skip the gate (today's behaviour). `wait` → re-call every 2 s (abort-aware, same loop shape as `callEnginePermission`'s poll). Network/HTTP failure → retry 3 times 1 s apart, then throw `spend_gate_unreachable`. Emit an SSE `spend.waiting` event once when entering a wait and `spend.resumed` when leaving it (traced like `loop_repeat_asked`; add both to the frozen trace vocabulary in `protocol.py`).

- [ ] **Step 1: Write the failing node test** `spend-gate.test.mjs` (one loopback stub serving provider + Sweave API, drain every body — the `repeat-command.test.mjs` shape):
  - go → provider called once per step.
  - halt before step 2 → turn throws `spend_halted`, provider called exactly once, step-1 journal entry kept.
  - wait, wait, go → provider not called during the waits, `spend.waiting` then `spend.resumed` emitted.
  - gate returns 500 four times → `spend_gate_unreachable`, provider never called.
  - compaction summary call is gated too.
  - no delegation id → gate never called.
- [ ] **Step 2: Write the failing Python tests:** `PROTOCOL_VERSION == "5"`; a v4 engine handshake raises `ProtocolMismatch`; `is_ceiling_trip_error("[chat error: spend_halted ...")` is False; the SKILL.md drift guard lists the four codes.
- [ ] **Step 3: Run** `cd sweave-engine && npm test` and `python -m pytest tests/test_engine_protocol.py tests/test_engine_spend_errors.py tests/test_engine_context.py -q` — FAIL.
- [ ] **Step 4: Implement** engine + Python changes; bump both version literals in one commit.
- [ ] **Step 5: Run** `cd sweave-engine && npm test` and `python -m pytest tests -n auto -q` — PASS (full default suite: the version bump touches every engine test).
- [ ] **Step 6: Commit** `engine v5: pre-call spend gate` (Question/Owner lines; owner = `protocol.py` for the version, `gate.py` for the verdict).

### Task 6: Opencode backstop and titling skip

**Files:**
- Modify: `sweave/spend/gate.py` (subscribe to the meter: after each observed event, if the global window is over the limit, abort live opencode turns)
- Modify: `sweave/chat/titling.py` (`request_title` returns None without a model call while the global window is halted)
- Test: `tests/test_spend_backstop.py`

**Interfaces:**
- Consumes: `SpecialistRuntime.abort_live_turn(specialist_name=, worktree_path=, engine_session_id=)` (`sweave/runtime/specialist_runtime.py:1050`) for running opencode-harness delegations; `SpendGate.global_halted() -> bool` (add it in this task).

- [ ] **Step 1: Failing tests:** an opencode delegation's `step.boundary` that pushes the window over → `abort_live_turn` called once for it, engine-harness delegations untouched (they stop at their own gate); `request_title` with the window halted returns None and never builds a harness (pass a `harness_factory` that fails the test if called).
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** **Step 4: Run** `python -m pytest tests/test_spend_backstop.py tests -n auto -q -k "titling or spend"` — PASS.
- [ ] **Step 5: Commit** `spend: opencode backstop and titling skip`.

### Task 7: Spend + provider API, security rows

**Files:**
- Create: `sweave/web/routers/spend.py`, `sweave/spend/balances.py`
- Modify: `sweave/web/routers/credentials.py` (provider detail), app router registration, `docs/SECURITY_PLAN.md`
- Test: `tests/test_spend_api.py`, `tests/test_provider_balance.py`

**Interfaces:**
- Produces:
  - `GET /api/spend/status` → `{global: {limit_usd, period, window_start, spent_usd, subscription_usd, warn_at, halted: bool}, per_run_default_usd, billing: {provider: type}}`
  - `PUT /api/spend/config` body `{global?: {limit_usd, period, warn_at}, per_run?: {limit_usd}}` → status
  - `POST /api/spend/reset` → sets `global.reset_at = now` (only meaningful for `manual`; 400 otherwise) → status
  - `PUT /api/spend/billing/{provider}` body `{billing}` → status; 404 unknown provider (not in `ENGINE_PROVIDERS` ∪ registry)
  - `GET /api/spend/session/{session_id}` → `{run: {chain_root_id, spent_usd, limit_usd, armed, waiting: bool} | null, global: <as status.global>, meter_visible}`; `run` = the session's most recent chat-turn root
  - `GET /api/providers/{provider}` → `{id, connected, via, billing, models: [{id, context, max_output, rates: {input, output, cache_read, cache_write}, variants}], spend: {today, month, all_time, source}}`
  - `GET /api/providers/{provider}/balance` → `{available: bool, limit_usd?, remaining_usd?, used_usd?, fetched_at}`; only `openrouter` implemented (`GET https://openrouter.ai/api/v1/key` and `/api/v1/credits`, key from the credential tiers, 10 s timeout, cached 60 s); others `{available: false}`
  - `balances.fetch_openrouter(key: str, client) -> dict` — returns numbers only
  - Provider detail for `opencode` / `opencode-go` adds `last_allowance: {billing_source, allowance_usd, seen_at} | null`: first check whether the engine's `tokens_used` carries OpenCode's `opencode.billing_source` / `opencode.allowance` usage fields (grep `providers.js`/`serve.js`); if not, pass them through in `serve.js` (additive event fields, inside the v5 bump of Task 5 if that has not shipped, else a recorded amendment) and read the latest from the traces

- [ ] **Step 1: Failing tests:** status shape; config PUT validation (negative → 400); reset 400 unless manual; billing PUT 404 for unknown; session endpoint `run` null for a session with no turns; provider detail lists rates incl. cache; balance: stub transport asserts the request goes only to `openrouter.ai` with the key in `Authorization`, response contains no key material and no unknown fields; `{available: false}` for `anthropic`.
- [ ] **Step 2: Run** — FAIL. **Step 3: Implement.** Use the server's existing HTTP client pattern (grep `httpx.AsyncClient` in `sweave/`); no new dependency.
- [ ] **Step 4: SECURITY_PLAN rows** (same commit): balance fetch key-to-own-host-only + numbers-only (✅ with the pinned test); gate endpoint token-guarded (✅ Task 4 test); global limit not loosened by session/project (✅ Task 2 test); gate fails closed (✅ Task 5 test).
- [ ] **Step 5: Run** `python -m pytest tests -n auto -q` — PASS. **Step 6: Commit** `spend: status, config, session and provider endpoints`.

### Task 8: UI — Spending settings, provider pages, session meter

**Files:**
- Modify: `sweave-web/src/pages/Settings.tsx` (new `SpendingSettings`; `ProvidersSettings` rows expand to a provider page), `sweave-web/src/components/thread/SessionUsageBar.tsx` (meter chip + controls), `sweave-web/src/pages/Chat.tsx` (global halt banner), `sweave-web/src/api/client.ts`, `sweave-web/src/types/index.ts`
- Create: `sweave-web/src/components/settings/ProviderPage.tsx`, `sweave-web/src/components/thread/SpendMeter.tsx`
- Test: `sweave-web/src/components/thread/__tests__/SpendMeter.test.tsx`, `sweave-web/src/components/settings/__tests__/ProviderPage.test.tsx`, `sweave-web/src/pages/__tests__/SpendingSettings.test.tsx`

**Interfaces:**
- Consumes: Task 7 endpoints; the session PATCH from Task 2; WS events `spend.warning`, `session.spend_changed`.
- Produces: `SpendMeter({ sessionId })`; `ProviderPage({ providerId })`; client functions `getSpendStatus`, `putSpendConfig`, `resetSpend`, `putBilling`, `getSessionSpend`, `patchSessionSpend`, `getProvider`, `getProviderBalance`.

UI rules: the meter refetches `getSessionSpend` every 3 s while a turn is running, otherwise on WS events; state colours: normal / ≥ warn (amber) / waiting on question (amber, "waiting for you") / halted (red). Unpriced figures render "unpriced", never `$0` (the existing `fmtCost` rule). Subscription providers show "subscription — not limited". The hide toggle hides the chip only, never the halt banner. The provider page never displays the key. Settings → Spending states the overshoot plainly: "A limit stops new model calls; each running session can finish the call it is in, so spend can land slightly past the limit (further on the opencode harness)", and the titling gap from Amendment 2.

- [ ] **Step 1: Failing vitest tests:** meter shows run `$0.42 / $2.00` and global figures from a mocked response; arm toggle calls `patchSessionSpend({run_limit_armed:false})`; override input rejects negative; halted state renders the banner text "Global spending limit reached"; provider page renders rates incl. cache and "Balance not available from this provider" for anthropic; spending settings saves limit + period and shows Reset only for manual.
- [ ] **Step 2: Run** `cd sweave-web && npm test` — FAIL. **Step 3: Implement.** **Step 4: Run** `cd sweave-web && npm test && npm run build` — PASS, exit 0 (watch for the unhandled-error exit-1 trap, GOTCHAS).
- [ ] **Step 5: Commit** `ui: spending settings, provider pages, session spend meter`.

### Task 9: Live check, docs, versions

- [ ] **Step 1: Live check on an isolated server** (own home folder, never `~/.sweave`; dogfood method): set global limit $0.05 manual, per-run $0.02, on `glm-5.3-flash` with rates present. Confirm: the meter ticks; a run pauses with the exact question text; `keep going` resumes; lowering the global limit below spend halts with `spend_halted` and the banner. No Anthropic call unless the user authorizes it.
- [ ] **Step 2: Docs:** `DESIGN.md` (§4 row for spend limits ✅, R1 bullet, §8 nothing new), `PROJECT_STATE.md` (current state + rulings: v5, billing defaults, global-only), `docs/GOTCHAS.md` (input basis; engine `cost: 0` placeholder; spend questions on the root slot), this plan's status → done with a one-line summary.
- [ ] **Step 3: Versions:** `python scripts/bump_versions.py --part backend --level minor`, same for `engine` and `web`; commit; then tag the commit `backend-v…`, `engine-v…`, `web-v…` (tag after committing — `--tag` tags HEAD).
- [ ] **Step 4: Gates:** `python -m pytest tests -n auto -q`, `cd sweave-engine && npm test`, `cd sweave-web && npm test`, `python run.py --check`, `ruff check .` — all green.
- [ ] **Step 5: Commit** `spend limits: docs, versions`.

## Amendments

1. **Billing location** (Task 2): `spend.billing.<provider>` instead of the
   spec's `providers.<id>.billing` — one global-only section; avoids a second
   meaning for `providers`.
2. **Titling is not metered** (Task 6): the spec assumed titling/routing calls
   are traced. They are not — `chat/titling.py` runs its own harness turn with
   no trace, and by default picks a $0 model. The plan skips titling while
   halted; a user-pinned paid titling model's spend stays unmetered (known gap,
   stated in Settings → Spending). There is no LLM routing call to gate.
3. **Run allowance is in-memory** (Task 4): no Delegation field (avoids a
   delegation schema bump); runs do not survive a restart, so nothing is lost.
4. **Input basis marker** (Task 1): the spec's cache fix needed to know whether
   a trace's `input` includes cache tokens; the adapters now stamp it.
5. **Live-check fixes** (Task 9): provider detail read the ledger's
   `by_model` as a dict (it is a list of rows) — 500 on any server with
   history; the meter chip wrapped and its dropdown was clipped by the
   usage bar's scrolling row (now a portalled popover). Commit `4641c81`.
6. **`last_allowance` stays null** (Task 7): OpenCode's
   `billing_source`/`allowance` do not reach the trace, and checking the
   wire shape needs a paid OpenCode call; no guessed passthrough.
7. **Not done in this plan:** the DESIGN.md "R1 bullet" — R1 is a closed
   milestone; the §4 component row carries the status instead.

