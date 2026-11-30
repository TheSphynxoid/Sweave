# Model variants — design

Status: **done** (2026-11-30, plan
`docs/superpowers/plans/2026-11-30-model-variants.md`). Approach A
(the harness resolves) chosen by the user the same day. One amendment
from the live gate: glm's wire field (§6.2).

## 1. Intent

The `+variant` suffix was never designed. It started as a quick fix, a
string glued to the model id, and has not been reviewed since (user,
2026-11-30: "I do not like nor agree with it"). This rebuilds variants
as a feature: a structured selection, with its meaning in one place,
able to express more than one effort word.

## 2. What exists now (verified against the code, 2026-11-30)

- **Storage.** The suffix lives inside the model string
  (`provider/model+variant`) in config defaults and agent overrides,
  in the UI's model value (`EffortSelect.tsx` edits the end of the
  string), and in legacy specialist records. The specialist store's v2
  record and the harness `ModelRef` (`harness/base.py`) already carry
  `variant` as its own field; the wire `body.model.variant` is a
  string field too.
- **Parsing — no owner.** At least seven parsers, and they disagree:
  `specialist_store._split_variant` and `stats/pricing.py` split on the
  last `+` and reject a tail containing `/`; `harness/engine.py
  _parse_spec_model` splits on the last `+` without that check;
  `harness/opencode.py` cuts at the FIRST `+`; `models_sync.py` (two
  places) and `specialist_runtime.py` (which splits the
  `variant_stripped` metadata, itself a `+`-joined string).
- **Meaning — spread over transports.** chat: the name rides verbatim
  as `reasoning_effort` (`providers.reasoningEffortFor`); responses:
  `reasoning.effort`; Anthropic: `messages.thinkingFor` converts the
  name to adaptive thinking or a token budget (ported from opencode);
  opencode harness: the structured v2 `variant`, which opencode
  resolves itself. `none` is special-cased in each. Unknown names pass
  through; a provider 400 strips reasoning and retries once.
- **Offered set — two sources.** `models.meta.json` `variants` (from
  models.dev `reasoning_options` of type `effort`, plus the opencode
  serve overlay), and optional `model+variant` rows in `models.yaml`
  (`sweave models --sync --with-variants`). `GET /api/config/models`
  serves the meta list to the dropdown; `ConfigManager` validates a
  stored default against it.
- **What it cannot say.** One effort word. opencode maps a variant to
  provider options (glm: `thinking: {type: "enabled", clear_thinking:
  false}`); we cannot express that, nor a toggle, nor a budget.

## 3. Goals, non-goals, anti-goals

Goals
1. A variant is a **name** selected next to the model, never part of
   the model id: `{provider, model_id, variant?}` everywhere it is
   stored or sent.
2. The **harness owns the meaning**: it says which names a model
   offers and expands a name into request options for its transport.
3. A variant can expand to **any provider options** (effort, thinking
   toggle, thinking budget, provider-specific flags such as glm's).
4. **One parser** of the legacy `+variant` string, at the load
   boundary, so old config and records still load.
5. The dropdown lists what the selected harness actually offers.

Non-goals
- User-defined variants (a config section naming new option sets).
  The structure must allow adding it later; it is not built now.
- Changing what opencode does with a variant (it resolves its own).
- Per-turn variant switching beyond what the UI does today.

Anti-goals (a failure even if it works)
- A second table of variant meaning anywhere outside the harness.
- A `+` in any newly written model value.
- A variant that silently does nothing: a name the harness cannot
  expand for this model is refused, not ignored (see §7 Q2).

## 4. Constraints

- Engine protocol bumps are user-locked; additive optional fields ride
  without a bump (AGENTS.md, `protocol.py`).
- The user's `config.yaml`, `models.yaml`, `models.meta.json` are never
  edited by hand or by a session; migration is product code that runs
  on the user's machine when they start the new version.
- Zero-dependency engine; no new dependency.
- AGENTS.md A3: one owner per question. B2: invariants get no knob.

## 5. Approaches (chosen: A)

| | A: the harness resolves | B: the backend resolves | C: shared data file |
|---|---|---|---|
| Who expands a name | the engine's table (opencode for opencode) | a Python table; the engine merges an `options` object | both read one YAML |
| For | the transport detail (Anthropic budget vs `max_tokens`) is already in the engine; same split as opencode | the UI can show what a variant sends | — |
| Against | the backend sees names, not effects | transport detail leaks into Python; opencode still needs only the name | two readers of one file (A3) |

A was chosen (user, 2026-11-30): what a variant becomes depends on
the transport, and the transport lives in the harness.

## 6. Design

### 6.1 Owners

| Question | Owner | Consumers |
|---|---|---|
| Which variant is selected for this agent/session/turn | backend store (config, specialist store, session record) | UI, run body |
| What reasoning controls a model has (facts) | the registry: `models.meta.json` `reasoning_options` from models.dev + serve overlay | the harness's resolver, as input |
| Which variant names a model offers, and what each sends | the harness (engine: `src/variants.js`; opencode: opencode itself) | backend (validation, dropdown) |
| Legacy `+variant` strings | one function, `sweave/models_ref.py: parse_model_string` | config load, specialist store load, CLI flags |

Facts and meaning are different questions with different owners: the
registry says "this model has an effort control with values low/high
and a thinking toggle"; the harness says "`high` on this transport
means this request body".

### 6.2 The engine resolver (`sweave-engine/src/variants.js`)

One module replaces `reasoningEffortFor`, the variant half of
`thinkingFor`, and the inline effort code in `providerChatStream` and
the responses path:

```
offeredVariants({ provider, modelId, transport, reasoningOptions }) -> string[]
resolveVariant({ provider, modelId, transport, variant, reasoningOptions, maxTokens })
  -> { body: {...fields merged into the request}, headers?: {...} }
   | { refused: "<reason>" }
```

- Rules are ordered entries `{ match, offers, expand }` — `match` on
  provider / model id pattern / transport, as opencode's `variants()`
  does. The existing Anthropic rules (adaptive vs budget, minimax
  `thinking` toggle) move here unchanged; glm gets `thinking` / `none`
  (Zhipu's `thinking: {type: "enabled" | "disabled", clear_thinking:
  false}` — **amended 2026-11-30**: this line first said
  `enable_thinking`, which is DashScope's field; the live gate showed
  it silences glm's reasoning through opencode-go, and opencode's
  transform sends Zhipu's object); the generic chat rule
  maps models.dev `effort` values to `reasoning_effort`, a `toggle`
  option to `thinking` / `none`, and `budget_tokens` to budgets.
- The engine has no registry of its own: the run body's `model` gains
  an optional `reasoning_options` (the registry's list for that model,
  copied by the backend when it builds the body), and `transport` is
  the engine's resolved flavor (chat / responses / messages).
- `none` is a name like any other, defined per rule.
- The strip-and-retry fallback stays (a gateway may still reject what
  the table sends), but the record becomes structured:
  `variant_stripped: { variant, fields: [...] }`, not a `+`-joined
  string.

### 6.3 Offering the list to the backend

The sidecar answers `GET /variants?provider=&model_id=&transport=`
with `{ variants: [...] }`, taking the registry's `reasoning_options`
for that model in the request (POST body if too long for a query).
`GET /api/config/models` asks the active harness per model and caches
the answer for the sidecar's lifetime; the opencode harness answers
from the serve's advertised list (already in `models.meta.json`). See
§7 Q1 on the protocol.

### 6.4 Storage and migration

- Every stored selection becomes `{provider, model_id, variant?}`
  (config schema fields for the default and agent overrides gain a
  structured form; the specialist store keeps its v2 record and stops
  writing strings; session/turn overrides likewise).
- `parse_model_string` reads a legacy string once at load (last `+`,
  tail non-empty and free of `/`, the specialist store's rule — the
  strictest of today's seven) and the next save writes the structured
  form. Every other `+`-parser is deleted; the opencode env-form strip
  reads the structured field instead.
- `models.yaml` variant rows and `--with-variants` are removed; sync
  keeps writing `reasoning_options` to the meta file.

### 6.5 UI

The model picker value becomes `{model, variant}`; `EffortSelect`
becomes a variant select fed by the harness's offered list.
`splitModelVariant` / `withEffort` go away.

### 6.6 Errors

- Backend: selecting a name the harness does not offer for that model
  is refused at save time with the offered list in the message.
- Engine: a name its resolver cannot expand → `bad:model (variant
  "<v>" not offered for <provider>/<model>; offered: …)`, before any
  provider call.

## 7. Rulings (were open)

**Q1. Protocol — ruled 2026-11-30 (user): bump to v6.** The meaning
of `body.model.variant` changes (a name the engine expands, not an
effort word passed through), `model.reasoning_options` and the sidecar
endpoint `GET /variants` are added. `protocol.py` and `serve.js` move
to v6 together, as the parity test requires.

**Q2. Unknown names — ruled 2026-11-30 (user): refuse.** A name the
harness does not offer for the model is refused at save time by the
backend and before any provider call by the engine, each with the
offered list in the message. The old pass-through ("yesterday's
unknown value is tomorrow's effort level") is removed; a new provider
value becomes usable by adding it to the rule table.

## 8. Left to the builder

- The exact rule table beyond the cases named in 6.2, ported from
  opencode's `variants()` where it covers a provider we use.
- Cache invalidation for the offered list (sidecar restart is enough
  to start with).
- Test layout; each rule gets a request-body test, each legacy string
  shape a parse test, and the seven old parsers' inputs a regression
  test against `parse_model_string`.
- Part bumps: engine, backend and web all minor.

## 9. Risks

- The dropdown now depends on the sidecar answering; if it is down,
  the backend shows the stored variant without a list rather than
  failing the page.
- Migration touches every stored model value; the parse test suite is
  the guard, and an unparseable legacy value loads as a bare model id
  with a logged warning, never a crash.
- Refusing unknown names (Q2, ruled) may break a custom name someone relies
  on (`+thinking` on a custom provider); the refusal message names the
  offered set so the fix is one edit.
