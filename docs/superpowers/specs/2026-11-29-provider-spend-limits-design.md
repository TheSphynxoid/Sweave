# Provider spend limits and fuller provider pages — design

Status: draft for approval (2026-11-29). Brainstormed with the user in the
Anthropic-provider session; rulings below are theirs, marked calls are mine.

## Why

Sweave can now drive Claude through Anthropic's paid API, and the user wants
to use it for dogfood runs. A pay-per-use provider driven by an autonomous
orchestrator can spend real money with nobody watching. Today Sweave only
*measures* spend after the fact (the usage ledger); nothing *stops* it. This
work makes spend visible while it happens and lets the user put hard and soft
ceilings on it, and turns each provider's settings row into a page that shows
what the user is paying for.

Success: the user can start a Claude dogfood run, watch its spend tick, and
know that a run past its limit stops to ask and that total spend past the
global limit stops everything — without reading traces.

## Goals

1. **Global spending limit** (user ruling): once crossed, every running and
   future session halts. A hard stop: no per-session override, no "continue"
   button. Raising the limit, or the period rolling over, lets new work start.
2. **Per-run cost limit** (user ruling, my proposal accepted): at the
   threshold the run pauses before its next model call and asks the human
   keep/stop. A *run* = one user message plus everything it triggers
   (orchestrator turn, deferred specialists, reviewer) — the delegation chain
   under one `chain_root_id`.
3. **Periods** (user ruling): each limit's window is per day, per month, or a
   manual total the user resets by hand.
4. **Billing type per provider** (user ruling): `pay_per_use` or
   `subscription`. Subscription providers are exempt from dollar limits (their
   spend is still shown). Defaults: `opencode-go` and `zai-coding-plan` are
   subscription; everything else pay-per-use.
5. **Live meter** (user ruling): a spend meter visible during runs.
6. **Per-session controls** (user ruling): show/hide the meter, arm/disarm the
   per-run limit, optional per-session override of the per-run amount. The
   global limit is not touchable from a session.
7. **Fuller provider pages** (user request): per provider — key status,
   billing type, its models with context/output limits, rates and effort
   levels, Sweave-measured spend (today / this month / all time), and the
   provider-reported balance where an official endpoint exists.

## Non-goals

- Anthropic Admin API cost reports (user ruling: skip; the user's key is a
  normal `sk-ant-…` key, not an admin key).
- Unofficial balance endpoints (e.g. the Z.AI coding-plan quota endpoint).
- Mid-call cancellation as the primary mechanism (see Approaches).
- Per-run limits on the **opencode harness** in v1 (my call: it has no
  pre-call hook; the global backstop covers it — the session controls say so).
- Token-denominated budgets, per-specialist budgets, per-project global limits.
- Currency other than USD.

## Anti-goals (would make this a failure even if it "works")

- A model whose spend can't be counted silently counting as $0 toward a limit.
- A second spend total that can disagree with the usage ledger.
- A limit that can be bypassed by a session setting, a project overlay or the
  engine being told something different.
- Killing a call half-way and losing its output (the Claude Code
  `--max-budget-usd` failure mode: side effects kept, summary lost, stop point
  random).

## Approaches considered

| | Where the check lives | Trade-off |
|---|---|---|
| **A. Pre-call gate (picked)** | Before every provider call the engine asks Sweave: go / wait / halt. Sweave owns spend and prices already. | One local HTTP round-trip per step (ms against multi-second calls). Overshoot ≤ one call per running session. Pauses cleanly. |
| B. Engine self-prices | Run body carries a dollar budget; the engine prices its own tokens. | Duplicates `pricing.py` in JS (second owner of prices) and has no view of other sessions, so it cannot enforce a global limit. |
| C. Sweave watches and cancels | Sweave folds step events and cancels the turn when over. | Cannot pause, only kill (loses the in-flight step). Kept only as the opencode-harness backstop for the global limit. |

Prior art (researched): Claude Managed Agents session budgets, LiteLLM proxy
budgets, Roo Code "Max Cost" and OpenHands `max_budget_per_task` all check
*before* the next call; Managed Agents and Roo pause and resume; LiteLLM adds
periodic windows and a soft alert before the hard stop. Claude Code's
streaming-time cut-off is the cautionary counterexample. The user agreed to A
on 2026-11-29.

## Owners of the invariants this touches (AGENTS.md A3)

| Question | Owner (one writer) | Consumers / projections |
|---|---|---|
| What did a call cost? | trace `tokens_used` / `step.boundary` events, written by the harness adapters (`sweave/harness/engine.py`, `opencode.py`) | usage ledger (`sweave/stats/ledger.py`), the new spend meter |
| What does a token cost? | `sweave/stats/pricing.py` over `ConfigManager.get_model_meta` | ledger, meter, provider pages |
| How much has been spent in a window? | **spend meter** (new, `sweave/spend/meter.py`): an in-memory projection of the trace events, seeded from traces at start and incremented live from the same events the harness writes. Never persisted. | gate, live meter UI, provider pages |
| Go / wait / halt? | **spend gate** (new, `sweave/spend/gate.py`): the only place a verdict is computed | engine (pre-call), opencode backstop (cancel), UI badge |
| What are the limits? | global: `ConfigManager` (`spend:` section in `~/.sweave/config.yaml`, edited through Settings); per-session arm/override: the `Session` record | gate |
| Is a provider subscription? | `ConfigManager` (`providers.<id>.billing`, defaults table in code) | gate, meter, provider pages |
| The keep/stop question for a run | escalation store (existing) | gate reads the answer |

Asserted agreement: one test proves the meter's window total equals the
ledger's fold over the same traces (the A3 "named projection" rule).

## Design

### Spend meter

- Folds `tokens_used` events (and the `step.boundary` fallback the ledger
  already uses for turns that never wrote their end event) into totals keyed
  by provider, model, chain root, session and timestamp, priced with
  `pricing.py`.
- **Pricing fix, in scope** (my call): `pricing.py` v1 ignores cache tokens,
  so a cached Anthropic prompt is billed at the full input rate — up to ~10×
  too high on cache reads. `models.meta.json` already carries
  `cost.cache_read` / `cost.cache_write` for 584 of 762 models. Price cache
  read/write legs at those rates when present, else fall back to today's
  rule. The ledger gets the same fix for free (shared helper).
- Provider-reported `cost` wins over rates, as today. Exception: the engine
  emits `cost: 0` on every `step.boundary` as a placeholder — the meter must
  not read that as "provider says free" (the builder verifies the ledger's
  fallback path doesn't either, and fixes it if it does).
- Subscription providers are measured but excluded from limit totals.
- Seeded at server start by folding traces with event timestamps inside the
  current windows (not by the ledger's day bucket, which is too coarse for a
  manual reset at 14:00).

### Unpriced models (anti-goal guard)

When any limit is armed, a pay-per-use model with no rates and no
provider-reported cost cannot be counted. The gate refuses it **at run start**
with a clear error naming the model and the two remedies (mark the provider
subscription, or add rates via `models.custom.yaml` `meta:`). Same rule
Managed Agents applies to models without a list price.

### Spend gate

`verdict(delegation_id) -> {verdict: go|wait|halt, reason, spent, limit}`:

1. **Global** (pay-per-use spend in the current global window ≥ limit) →
   `halt`. No question is raised.
2. **Per-run** (armed for the session; chain-root spend ≥ effective per-run
   limit) → raise one keep/stop question for the run (if none pending) and
   return `wait`. All delegations in that run wait on the same question.
   *keep* raises the run's allowance to `spent + per-run limit` (another full
   window, like the iteration-ceiling keep); *stop* → `halt` for that run.
3. **Soft warning** (my call, evidenced default 80% of the global limit,
   knob `spend.global.warn_at`): emits a notice once per window; never blocks.
   Evidence: LiteLLM soft budgets; would change if the warning proves noisy.
4. Otherwise `go`.

Precedence: global halt beats a pending per-run question (the question is
closed as skipped when the halt lands).

Settled while reading this as a builder (my calls):

- **Which session's controls apply to a run**: the session the user message
  was sent in (the chain root's session). Specialist child sessions inherit
  it; they have no controls of their own.
- **Changing a limit while a run waits**: the gate re-evaluates on every poll,
  so raising the session override (or the default) above the run's spend
  releases the wait without answering the question, and the question is
  closed. Same behaviour as Managed Agents' budget update.
- **Turn timer**: a run waiting on the spend question is a pending question —
  the per-turn LLM timer re-arms under it exactly as for permission asks; the
  wait is unbounded (holds are unbounded by ruling).
- **Calls outside the engine loop** (titling, routing, the compaction summary):
  they are traced, so the meter counts them; the global halt also skips
  titling/routing calls rather than letting them spend past the limit.
- **Question wording**: "This run has spent $X of its $Y limit. Keep going
  (another $Y) or stop?" with options `keep going` / `stop`; skip = stop.

### Engine side (`sweave-engine`)

- Before each `providerStream` call in `runLoop` (and the compaction summary
  call), the engine calls a new Sweave endpoint `POST /api/engine/spend-gate`
  with its delegation id, mirroring `callEnginePermission` (create + poll, never
  a held-open socket, abort-aware).
- `go` → call. `wait` → poll until the answer changes. `halt` → throw
  `spend_halted` (global) or `spend_stopped` (run stop); partial work is kept,
  the turn ends through the existing error path, the error text names the
  limit and the spent figure.
- **Fail closed**: if the gate is unreachable after a short retry, the engine
  does not call the provider (halt with `spend_gate_unreachable`). No
  delegation id (no Sweave) → behaves as today.
- Halted turns do not resume on their own when the limit is raised (my call:
  a hard stop should not restart work behind the user's back); the user
  re-sends or says continue.

### Opencode harness backstop

Sweave already sees every `step.boundary` from opencode. When the gate says
`halt` for a delegation on that harness, Sweave cancels its turn (approach C).
Overshoot may be larger than one step there; the Settings page says so.

### Configuration

```yaml
spend:
  global:
    limit_usd: null        # null = no global limit
    period: month          # day | month | manual
    reset_at: null         # stamp of the last manual reset (written by the Reset button)
    warn_at: 0.8
  per_run:
    limit_usd: null        # default per-run limit; null = off
providers:
  anthropic:
    billing: pay_per_use   # pay_per_use | subscription; absent = code default
```

Per-session fields on `Session`: `spend_meter_visible` (default true),
`run_limit_armed` (default: armed when `per_run.limit_usd` is set),
`run_limit_override_usd` (null = use default). The global block has **no**
project-overlay merge (an invariant — a project cannot loosen it). Periods use
the server's local calendar day/month.

### Surfaces

- **Settings → Spending** (new section): global limit, period, reset button
  with last-reset time, warn threshold, default per-run limit, current window
  spend.
- **Settings → Providers**: each provider expands to a page — key status (never
  the key), billing type selector, models table (context, max output, rates
  incl. cache, effort levels from `get_model_meta`), Sweave-measured spend
  (today / month / all time, with the `provider`/`rates` source shown), and
  balance where official: OpenRouter `GET /api/v1/key` (limit, remaining,
  usage) and `/api/v1/credits`. OpenCode reports `billing_source` /
  `allowance` per response — shown as last-seen if the engine surfaces it
  (builder checks the field reaches the trace). Others: "not available from
  this provider".
- **Session view**: meter chip (run spend / run limit, global window spend /
  global limit, state colour), the arm/disarm toggle and override, hide/show.
  The global-halt banner appears on every session while halted.
- **API**: `GET /api/spend/status` (windows, limits, verdict summary),
  `GET /api/spend/session/{id}`, `POST /api/spend/reset`, session-field PATCH
  through the existing session update route, `GET /api/providers/{id}/balance`
  (server-side fetch with the stored key; the key never reaches the browser).

## Security register (SECURITY_PLAN rows, same change)

- The balance fetch sends the provider key only to that provider's own host;
  responses are reduced to numbers before reaching the browser.
- The gate endpoint is engine-token authenticated like `/api/engine/permission`.
- No session or project setting can loosen the global limit (pinned test).
- Fail-closed gate (pinned test).

## Engine protocol

**User ruling 2026-11-29: bump to v5.** The engine now depends on a new Sweave
endpoint and gains three error codes (`spend_halted`, `spend_stopped`,
`spend_gate_unreachable`); a v4 engine would skip the gate silently, so the
version mismatch must refuse instead. `PROTOCOL_VERSION` moves in
`sweave/engine/protocol.py` and its mirror in `serve.js` together.

## Part versions

Per the 2026-09-20 versioning ruling, the change bumps every part it touches
with `scripts/bump_versions.py`, at minor level (new endpoints and behaviour):
engine, backend and web.

## Risks

- Estimate drift: rates-based cost can differ from the bill (tiered >200k
  pricing still ignored). Mitigation: show the source on every figure; the
  limit is a bound on new work, not an invoice.
- Parallel specialists each overshoot by one call at the boundary — worst case
  N calls for N running delegations. Documented.
- Seeding cost at start scales with trace volume for the month; the ledger
  already folds the same data, so it is a known cost.

## Left to the builder

Module layout under `sweave/spend/`, meter data structures, the poll interval,
UI component shapes, how the live meter receives updates (poll vs WS), test
layout. The Owners table and the invariants above are not negotiable without
going back to the user.

## Open questions for the user

None open (protocol settled 2026-11-29: v5).
