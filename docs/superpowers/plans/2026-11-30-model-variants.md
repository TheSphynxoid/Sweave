# Model Variants Implementation Plan

**Status: done 2026-11-30** — Tasks 1-9 landed (`1f6cfb8`..), engine
protocol v6, delegation schema 18; executed inline, rulings in the
execution ledger and summarised under *Execution summary* at the end.

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the `+variant` suffix with a structured variant selection whose meaning the harness owns, able to expand to any provider options.

**Architecture:** The engine gets one resolver (`src/variants.js`): an ordered rule table that says which variant names a model offers on a transport and what request fields each name sends; every transport calls it, and a name it cannot expand is refused before any provider call. The backend stores the variant as its own field (never `+` in a written value), reads legacy `+` strings through one parser, copies the registry's `reasoning_options` into the run body, and asks the harness for the offered list (engine: new `POST /variants`; opencode: its serve-advertised list). Engine protocol moves to v6.

**Tech Stack:** Node (zero-dep sidecar, `node:test`), Python 3.11+ / FastAPI / pydantic v2 / pytest, React 18 + TS + vitest.

**Spec:** `docs/superpowers/specs/2026-11-30-model-variants-design.md`

## Starting point — owners of the invariants this plan touches

| Invariant | Owner after this plan | Today |
|---|---|---|
| Which variant names a model offers, and what each sends | `sweave-engine/src/variants.js` (engine harness); opencode serve (opencode harness) | spread over `providers.reasoningEffortFor`, `messages.thinkingFor`, inline code in `loop.js`, `responses.js`, `serve.js` |
| Reasoning facts of a model | the registry (`models.meta.json` `reasoning_options`, written by `sweave models --sync`) | same |
| Which variant is selected | the record that stores the selection (Delegation, specialist record, config agent override, chat turn) as a separate `variant` field | the `+` suffix inside the model string |
| Reading a legacy `+variant` string | `sweave/models_ref.py: parse_model_string` | seven disagreeing parsers (spec §2) |
| Protocol version | `sweave/engine/protocol.py` (`serve.js` mirrors, parity-tested) | v5 |

## Global Constraints

- Engine protocol becomes `"6"` in `protocol.py` and `serve.js` together (user ruling 2026-11-30).
- A variant name the harness does not offer for the model is refused — at save time by the backend, before any provider call by the engine — and the message lists the offered names (user ruling 2026-11-30).
- No newly written model value contains `+`. Legacy `+` strings are read only by `parse_model_string`.
- Engine stays zero-dependency. No new Python or npm dependency.
- Never edit the repo's `config.yaml`, `models.yaml`, `models.meta.json` (tests use temp copies; server-route tests `monkeypatch.chdir(tmp_path)`).
- User-defined variants are out of scope (spec §3 non-goal).
- ruff line length 100; `from __future__ import annotations`; commit messages carry `Question:` and `Owner:` lines.

## Review Focus

1. A legacy config / specialist record / delegation carrying `model+high` loads, runs with variant `high`, and its next save writes `{model, variant}` with no `+` — pinned in Task 5.
2. The sidecar is down when Settings or the model picker loads: the page renders, the stored variant shows, no list — pinned in Task 6.
3. A model with no `reasoning_options` and a stored legacy variant: the run is refused with `offered: (none)`, not sent — pinned in Task 2.
4. A model id that itself contains `+` with no variant tail (e.g. `x/a+b/c` shapes the specialist-store rule protects) still parses as a bare model id — pinned in Task 4.
5. Switching the model in the picker drops a variant the new model does not offer instead of carrying it over — pinned in Task 8.

## Planner's calls (where the spec left a choice)

- `POST /variants` with a batch body, not `GET` per model: the model list is hundreds of entries, and the spec allowed a body (§6.3).
- glm effort names also send `enable_thinking: true, clear_thinking: false`: opencode sends those flags with every glm variant, and an effort request with thinking off means nothing. *(Amended 2026-11-30 by the live gate: `enable_thinking` is DashScope's field and silenced glm's reasoning; the rule sends Zhipu's `thinking: {type, clear_thinking: false}` for `thinking`/`none` and `reasoning_effort` alone for effort names — see Execution summary.)*
- `none` is offered only where a rule can actually turn thinking off (Anthropic, minimax, glm), or where the registry lists it as an effort value; elsewhere it would be the silent no-op the spec's anti-goals forbid.
- When the harness cannot answer (sidecar down), a save is accepted and the engine's pre-call refusal is the guard: the backend has nothing to refuse against.

---

### Task 1: Engine variant resolver

**Files:**
- Create: `sweave-engine/src/variants.js`
- Modify: `sweave-engine/src/messages.js` (move the variant half of `thinkingFor` and its helpers `anthropicUsesModernAdaptiveThinking`, `anthropicAdaptiveEfforts` into `variants.js`; `messages.js` imports them)
- Test: `sweave-engine/test/variants.test.mjs`

**Interfaces:**
- Produces:
  - `offeredVariants({ provider, modelId, transport, reasoningOptions }) -> string[]` (sorted, unique)
  - `resolveVariant({ provider, modelId, transport, variant, reasoningOptions, maxTokens }) -> { body: object } | { refused: string }`
  - `transport` is the engine flavor: `"chat" | "responses" | "messages"`.
  - `reasoningOptions` is the registry list, e.g. `[{type:"effort", values:["low","high","max"]}, {type:"toggle"}, {type:"budget_tokens", min:1024}]`; absent = `[]`.

Rule table (ordered; first `match` wins), values from spec §6.2:

| Rule | match | offers | expand |
|---|---|---|---|
| anthropic | transport `messages` | adaptive list for the id (existing `anthropicAdaptiveEfforts`) ∪ effort values; `high`,`max` when a `budget_tokens` option exists and no adaptive list; `thinking` when the id contains `minimax`; always `none` | today's `thinkingFor` branches, minus its final verbatim fall-through |
| glm | transport `chat`, model id matches `/glm/i` | effort values ∪ `thinking`, `none` | effort v → `{reasoning_effort: v, enable_thinking: true, clear_thinking: false}`; `thinking` → `{enable_thinking: true, clear_thinking: false}`; `none` → `{enable_thinking: false}` |

*(Row amended 2026-11-30 — see the note under Planner's calls and the Execution summary; the shipped glm fields differ.)*
| chat | transport `chat` | effort values | v → `{reasoning_effort: v}` |
| responses | transport `responses` | effort values | v → `{reasoning: {summary: "auto", effort: v}}` |

A name not in `offeredVariants(...)` → `{ refused: 'variant "<v>" not offered for <provider>/<modelId>; offered: <comma list or (none)>' }`. The resolver is called only when a variant is present; with none, each transport keeps today's default.

- [ ] **Step 1: Write the failing tests** — one per rule row and the refusal:

```js
test("glm thinking sends enable_thinking and keeps clear_thinking off", () => {
  assert.deepEqual(resolveVariant({ provider: "opencode-go", modelId: "glm-5.3-flash", transport: "chat", variant: "thinking", reasoningOptions: GLM }).body,
    { enable_thinking: true, clear_thinking: false });
});
test("glm effort carries the thinking flags too", () => { /* "high" -> {reasoning_effort:"high", enable_thinking:true, clear_thinking:false} */ });
test("generic chat maps an offered effort to reasoning_effort", () => { /* {reasoning_effort:"low"} */ });
test("responses maps effort into reasoning with the summary unlock", () => { /* {reasoning:{summary:"auto",effort:"high"}} */ });
test("anthropic rules are unchanged from thinkingFor", () => { /* table-driven over today's thinkingFor cases: modern adaptive, 4.6 list, budget high/max, minimax thinking/none, plain none -> {} */ });
test("an unknown name is refused with the offered list", () => {
  assert.equal(resolveVariant({ provider: "p", modelId: "m", transport: "chat", variant: "turbo", reasoningOptions: [{ type: "effort", values: ["low", "high"] }] }).refused,
    'variant "turbo" not offered for p/m; offered: high, low');
});
test("a model with no reasoning options offers nothing", () => { /* offeredVariants -> [], refused names "(none)" */ });
test("the old verbatim fall-through is gone", () => { /* messages transport, adaptive model, variant "ultra" -> refused */ });
```

- [ ] **Step 2: Run to verify they fail** — `cd sweave-engine && node --test test/variants.test.mjs` → FAIL (module not found).
- [ ] **Step 3: Implement `variants.js`**; `messages.js` imports the moved helpers so `thinkingFor` callers keep working until Task 2.
- [ ] **Step 4: Run** `node --test test/variants.test.mjs` → PASS; `npm test` → all green.
- [ ] **Step 5: Commit** — `engine: one variant resolver (offered names + request fields per transport)`.

---

### Task 2: Engine transports use the resolver; refuse before the call

**Files:**
- Modify: `sweave-engine/src/loop.js` (`providerChatStream` ~535; `runLoop` start), `src/responses.js` (~99), `src/messages.js` (~301), `src/serve.js` (simple-stream path ~596), `src/providers.js` (delete `reasoningEffortFor`)
- Test: `sweave-engine/test/variant-wire.test.mjs`

**Interfaces:**
- Consumes: `resolveVariant`, `offeredVariants` (Task 1).
- Produces: `runLoop` and the simple-stream path read `body.model.variant` and `body.model.reasoning_options`; refusal surfaces as the run's error `bad:model (<refused text>)` with no provider request made. `variant_stripped` on the `done` event becomes `{ variant: string, fields: string[] }` (the resolver fields the strip-retry removed).

- [ ] **Step 1: Write the failing tests** (SSE stub server as in `reasoning-replay.test.mjs`, draining the body):

```js
test("a glm chat request carries the resolver's fields", async () => { /* body.model {provider:"opencode-go", model_id:"glm-5.3-flash", variant:"thinking", reasoning_options: GLM} -> request JSON has enable_thinking:true, clear_thinking:false, no reasoning_effort */ });
test("a refused variant makes no provider request", async () => { /* variant "turbo" -> stub saw 0 requests; error text starts with 'bad:model (variant "turbo" not offered' */ });
test("a stored variant on a model with no reasoning options is refused", async () => { /* reasoning_options absent, variant "high" -> 'offered: (none)', 0 requests */ });
test("the strip-and-retry fallback still fires once and records structured variant_stripped", async () => { /* first response 400 'reasoning_effort unsupported', second 200 -> 2 requests, second without reasoning_effort; done.variant_stripped deepEqual {variant:"high", fields:["reasoning_effort"]} */ });
test("no variant leaves today's defaults (responses still sends summary auto)", async () => {});
```

- [ ] **Step 2: Run to verify they fail** → FAIL on missing fields / provider request made.
- [ ] **Step 3: Implement** — each transport spreads `resolveVariant(...).body` into the request where it spread the effort before; the refusal check runs once at the start of `runLoop` (and the simple-stream path) using the resolved flavor; the strip-retry strips exactly `Object.keys(body)` from the resolver. Remove `reasoningEffortFor` and the variant half of `thinkingFor`.
- [ ] **Step 4: Run** `npm test` → all green; `python -m pytest tests -n auto -q -k "engine"` → green (Python engine tests that assert old effort shapes are updated to the resolver's shapes; each such edit is listed in the commit message).
- [ ] **Step 5: Commit** — `engine: transports send the resolver's fields; unknown variants refused before the call`.

---

### Task 3: Protocol v6 and `POST /variants`

**Files:**
- Modify: `sweave/engine/protocol.py` (`PROTOCOL_VERSION = "6"`; `validate_run_request` model checks), `sweave-engine/src/serve.js` (`PROTOCOL_VERSION = "6"`; `validateRun` model checks ~106; route), `docs/SECURITY_PLAN.md`
- Test: `tests/test_engine_protocol.py`, `sweave-engine/test/variants-endpoint.test.mjs`

**Interfaces:**
- Produces:
  - Run body `model`: `variant` string when present (unchanged), `reasoning_options` list of objects when present, else `bad:model (reasoning_options must be a list of objects when present)`; `variant` must not contain `+` → `bad:model (variant must be a name, not a +suffix)`.
  - `POST /variants` body `{ models: [{ provider, model_id, reasoning_options? }] }` → `200 { variants: { "<provider>/<model_id>": string[] } }`; flavor from `resolveProvider(provider, model_id)`; an unresolvable provider maps to `[]`. Same version header as `/run`; local-only like every sidecar route.

- [ ] **Step 1: Write failing tests** — protocol parity at `"6"`; the two new `bad:model` messages in both validators; `POST /variants` returns glm's `["high","low","max","none","thinking"]` for the GLM options and `[]` for an unknown provider.
- [ ] **Step 2: Run** `python -m pytest tests/test_engine_protocol.py -q` and `node --test test/variants-endpoint.test.mjs` → FAIL.
- [ ] **Step 3: Implement**; add a SECURITY_PLAN row for `POST /variants` (local sidecar route, read-only, no secrets in the response) pinned by the endpoint test.
- [ ] **Step 4: Run** both suites → PASS.
- [ ] **Step 5: Commit** — `engine protocol v6: variant is a name, reasoning_options, POST /variants`.

---

### Task 4: One legacy parser

**Files:**
- Create: `sweave/models_ref.py`
- Modify: `sweave/runtime/specialist_store.py` (`_split_variant`, `parse_model_ref` delegate), `sweave/harness/engine.py:1091` (`_parse_spec_model`), `sweave/harness/opencode.py:1135` (env-form strip), `sweave/stats/pricing.py:76`, `sweave/models_sync.py:323,484`, `sweave/runtime/specialist_runtime.py:1634` (read structured `variant_stripped`)
- Test: `tests/test_models_ref.py`

**Interfaces:**
- Produces:
  - `parse_model_string(raw: str | None) -> ModelRef | None` — the only reader of `+`: last `+`, tail non-empty and free of `/` (the specialist store's rule, spec §6.4); `provider/` split on the first `/`.
  - `qualified(ref: ModelRef) -> str` — `"provider/model_id"`, never a `+`.
  - `ModelRef` stays the `TypedDict` in `sweave/harness/base.py` (re-exported).

- [ ] **Step 1: Write the failing tests** — the inputs each old parser handled, all through `parse_model_string`:

```python
@pytest.mark.parametrize("raw,expected", [
    ("opencode-go/glm-5.3-flash+max", {"provider": "opencode-go", "model_id": "glm-5.3-flash", "variant": "max"}),
    ("inkling:free+low", {"provider": None, "model_id": "inkling:free", "variant": "low"}),
    ("x/a+b/c", {"provider": "x", "model_id": "a+b/c"}),          # tail contains "/" -> no variant
    ("p/m+", {"provider": "p", "model_id": "m+"}),                 # empty tail -> no variant
    ("p/m", {"provider": "p", "model_id": "m"}),
])
def test_parse_model_string(raw, expected): ...
def test_qualified_never_writes_plus(): ...
def test_no_other_plus_parser_remains():  # greps sweave/ for rpartition("+") / rsplit("+" / split("+" outside models_ref.py -> []
```

- [ ] **Step 2: Run** `python -m pytest tests/test_models_ref.py -q` → FAIL.
- [ ] **Step 3: Implement**; replace each listed parser with a call; `specialist_runtime` reads `variant_stripped["variant"]` instead of splitting a string.
- [ ] **Step 4: Run** `python -m pytest tests -n auto -q` → green.
- [ ] **Step 5: Commit** — `models: one reader of legacy +variant strings`.

---

### Task 5: Store the variant as its own field

**Files:**
- Modify: `sweave/runtime/delegation_store.py` (`SCHEMA_VERSION = 18`; `variant: str | None = None` beside `model`; `from_dict` migrates a `+` in `model` via `parse_model_string`), `sweave/chat/loop.py` (2214, 2262, 4084, 4216, 5245 — the turn carries `model` bare plus `variant`), `sweave/runtime/job_runner.py` (2004, 2188, 2374, 2640), `sweave/runtime/specialist_runtime.py` (1362, 1448, 1932, 2177, 2195), `sweave/runtime/specialist_store.py` (`set_seed_model`, `current_model` writes the JSON ref only), `sweave/config/schemas.py` (`AgentSpec.variant: str | None = None`), `sweave/web/routers/specialists.py:431`, `sweave/web/routers/agents.py:55,66,313`, the chat send route
- Test: `tests/test_variant_storage.py`

**Interfaces:**
- Consumes: `parse_model_string`, `qualified` (Task 4).
- Produces: request models gain `variant: str | None`; a `model` field that still arrives with `+` is accepted once and split by `parse_model_string` (legacy clients). Internally everything passes a `ModelRef`; `Delegation.model` holds `qualified(ref)`.

- [ ] **Step 1: Write the failing tests:**

```python
def test_legacy_delegation_migrates_variant(): ...      # v17 dict model "p/m+high" -> model "p/m", variant "high", schema 18
def test_written_records_contain_no_plus(tmp_path): ... # run a delegation, a specialist set_model, an agent seed override; dump every store -> no "+" in any model value
def test_api_accepts_variant_field(client): ...         # PATCH specialist {"model":"p/m","variant":"high"} -> stored ref variant "high"
def test_api_accepts_legacy_plus_once(client): ...      # {"model":"p/m+high"} -> stored {"model":"p/m","variant":"high"}
def test_run_body_carries_variant(): ...                # delegation variant reaches body["model"]["variant"]
```

- [ ] **Step 2: Run** `python -m pytest tests/test_variant_storage.py -q` → FAIL.
- [ ] **Step 3: Implement** per the file list; follow the Delegation & Session schema group in `docs/GOTCHAS.md` for the version bump.
- [ ] **Step 4: Run** `python -m pytest tests -n auto -q` → green.
- [ ] **Step 5: Commit** — `variants: stored as their own field (delegation schema 18)`.

---

### Task 6: Offered list from the harness; refuse at save time

**Files:**
- Modify: `sweave/harness/base.py` (`Harness.offered_variants`), `sweave/harness/engine.py` (calls `POST /variants`; body builder at ~596 copies `reasoning_options` from `ConfigManager.get_model_meta(qualified)`), `sweave/harness/opencode.py` (returns meta `variants`), `sweave/web/routers/config.py:101-118`, `sweave/config/manager.py` (`_is_selectable_model`, `set_default_model` use the harness list), `sweave/models_variants.py` (variant_refused bucketing reads meta only)
- Test: `tests/test_variant_offered.py`

**Interfaces:**
- Produces:
  - `Harness.offered_variants(models: list[ModelRef]) -> dict[str, list[str]] | None` — `None` when the harness cannot answer (sidecar down).
  - `GET /api/config/models` returns `variants: { "<harness>": { "<provider>/<model_id>": [...] } }` for each registered harness, cached per harness instance; a harness that returns `None` is omitted.
  - Save paths refuse a name not in the offered list with `unknown variant 'x' for p/m (offered: …)` (400); when the list is unavailable the save is accepted and the engine's run-time refusal is the guard (ruling: refuse needs an answer to refuse against; the engine check always runs).

- [ ] **Step 1: Write the failing tests:**

```python
def test_engine_body_carries_reasoning_options(): ...
def test_save_refuses_unoffered_variant(client): ...       # stub harness offers ["high"]; "turbo" -> 400 naming "offered: high"
def test_save_accepts_when_list_unavailable(client): ...   # stub returns None -> 200
def test_models_endpoint_survives_sidecar_down(client): ...# offered_variants raises/None -> 200, variants omitted for that harness
def test_opencode_offers_serve_variants(): ...
```

- [ ] **Step 2: Run** `python -m pytest tests/test_variant_offered.py -q` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `python -m pytest tests -n auto -q` → green.
- [ ] **Step 5: Commit** — `variants: the harness offers the list; saves refuse what it does not offer`.

---

### Task 7: Drop registry variant rows

**Files:**
- Modify: `sweave/models_sync.py` (no `+variant` rows; keep `reasoning_options` in meta), `sweave/cli/main.py:90-101,143-172` (remove `--with-variants`), `sweave/models_variants.py` (drop the rows source)
- Test: `tests/test_models_sync.py`, `tests/test_models_variants.py` (update), new case in `tests/test_models_sync.py`

- [ ] **Step 1: Write the failing test** `test_sync_writes_no_variant_rows` (a temp registry built from a fixture with effort options → no row contains `+`) and update `test_registry_rows_supplement_meta` / `test_customs_rows_count` to the meta-only source.
- [ ] **Step 2: Run** → FAIL.
- [ ] **Step 3: Implement.** A `models.yaml` that still has `+` rows (a user's old file) is read with the rows ignored, logged once.
- [ ] **Step 4: Run** `python -m pytest tests -n auto -q` → green.
- [ ] **Step 5: Commit** — `models sync: no variant rows; reasoning facts live in meta only`.

---

### Task 8: UI selects a variant beside the model

**Files:**
- Modify: `sweave-web/src/components/ModelPicker.tsx`, `EffortSelect.tsx` → rename `VariantSelect.tsx`, `CreateSpecialistDialog.tsx`, `EditSpecialistDialog.tsx`, `pages/Agents.tsx`, `pages/Settings.tsx`, the chat composer's model control, the API client types
- Test: `sweave-web/src/components/VariantSelect.test.tsx`

**Interfaces:**
- Consumes: `GET /api/config/models` `variants[harness][model]` (Task 6); request bodies' `variant` field (Task 5).
- Produces: picker value `{ model: string; variant: string | null }`; `splitModelVariant`, `withEffort`, `effortBaseOf` deleted.

- [ ] **Step 1: Write failing tests:** the select lists the harness's names for the model; it is hidden when the list is empty; switching to a model that does not offer the current variant sets `variant` to `null` (Review Focus 5); a stored variant with no list available renders as a read-only label (Review Focus 2); outgoing bodies send `variant` separately and no `+`.
- [ ] **Step 2: Run** `cd sweave-web && npx vitest run src/components/VariantSelect.test.tsx` → FAIL.
- [ ] **Step 3: Implement.**
- [ ] **Step 4: Run** `npm test` (exit 0) and `npm run build`.
- [ ] **Step 5: Commit** — `web: variant select beside the model, fed by the harness`.

---

### Task 9: Docs, gates, bumps

**Files:** `DESIGN.md` (§4 row: model variants; engine protocol row → v6), `PROJECT_STATE.md` (current state), `docs/GOTCHAS.md` (Engine provider wire: variants are names the resolver expands — add rules in `variants.js`, never pass a value through), `AGENTS.md` key-files row for `src/variants.js` and `sweave/models_ref.py`, the spec's Status line → done.

- [ ] **Step 1: Run all gates:** `python -m pytest tests -n auto -q`; `cd sweave-engine && npm test`; `cd sweave-web && npm test && npm run build`; `python run.py --check`; ruff (`C:\Users\user\AppData\Local\Programs\Python\Python312\Scripts\ruff.exe check .`) → all green.
- [ ] **Step 2: Live check** on the isolated server (fake home, glm-5.3-flash): one turn with variant `thinking` — the trace shows reasoning; one with `turbo` — refused before any provider call.
- [ ] **Step 3: Update the docs above; commit** `docs: model variants`.
- [ ] **Step 4: Bump** engine, backend, web minor with `scripts/bump_versions.py`; commit; tag `engine-vX.Y.Z`, `backend-vX.Y.Z`, `web-vX.Y.Z` on that commit.

## Execution summary (2026-11-30)

Executed inline (superpowers:executing-plans). Deviations, each a
ledgered ruling:

- **glm wire (live gate).** The glm rule's `thinking`/`none`/effort
  fields were `enable_thinking`/`clear_thinking` (DashScope's). Live,
  `thinking` returned no reasoning (0 tokens) while no variant reasoned
  (21). Fixed to Zhipu's `thinking: {type, clear_thinking: false}`
  (opencode transform.ts), effort to `reasoning_effort` alone
  (`508e02b`); re-verified live: thinking 136 reasoning tokens, none 0,
  high 17, max 98; `turbo` refused before any provider call.
- **Endpoint name.** `GET /api/models` (the plan's `/api/config/models`
  does not exist); its `variants` is now `{harness: {model: [...]}}`.
- **No-spawn offered list.** The engine answers `offered_variants` only
  from a running sidecar; a settings read never starts one. Until the
  first engine turn the UI shows a stored variant read-only.
- **One owner of "which names exist".** `ConfigManager` no longer
  judges variants; the routes ask the harness (`sweave/web/variants.py`).
- **Global default has no variant select.** It is stored bare (ruling
  2026-09-10); a select there would do nothing.
- **Backend for the UI.** `POST/PUT /api/specialists` take
  `current_variant` and store through `set_model_ref` (a create with a
  legacy `+` string used to persist it raw).
- **Legacy registry rows.** An old `m+max` row reads as `m` (logged
  once), so a model listed only through variant rows stays known.
