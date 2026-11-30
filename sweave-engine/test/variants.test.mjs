/**
 * The engine's variant resolver (model variants plan, Task 1).
 *
 * Question: which variant names does a model offer on a transport, and
 * what request fields does each send? Owner: src/variants.js (the one
 * table; spec docs/superpowers/specs/2026-11-30-model-variants-design.md).
 * A name the table cannot expand is refused, never passed through (user
 * ruling 2026-11-30).
 */
import assert from "node:assert/strict";
import { test } from "node:test";
import { offeredVariants, resolveVariant } from "../src/variants.js";

const GLM = [{ type: "effort", values: ["low", "high", "max"] }];
const LOW_HIGH = [{ type: "effort", values: ["low", "high"] }];
const glm = (variant) =>
  resolveVariant({ provider: "opencode-go", modelId: "glm-5.3-flash", transport: "chat", variant, reasoningOptions: GLM });

// Zhipu's wire (opencode transform.ts: zai/zhipuai providers send
// `thinking: { type: "enabled", clear_thinking: false }`). The first
// cut sent DashScope's `enable_thinking`, which the live gate showed
// SILENCES glm's reasoning through opencode-go (2026-11-30).
test("glm thinking sends Zhipu's thinking object with clear_thinking off", () => {
  assert.deepEqual(glm("thinking").body, { thinking: { type: "enabled", clear_thinking: false } });
});

test("glm none disables thinking", () => {
  assert.deepEqual(glm("none").body, { thinking: { type: "disabled" } });
});

test("glm effort sends reasoning_effort alone (no DashScope flags)", () => {
  assert.deepEqual(glm("high").body, { reasoning_effort: "high" });
});

test("glm offers its effort values plus thinking and none", () => {
  assert.deepEqual(
    offeredVariants({ provider: "opencode-go", modelId: "glm-5.3-flash", transport: "chat", reasoningOptions: GLM }),
    ["high", "low", "max", "none", "thinking"],
  );
});

test("generic chat maps an offered effort to reasoning_effort", () => {
  const r = resolveVariant({ provider: "openrouter", modelId: "some/model", transport: "chat", variant: "low", reasoningOptions: LOW_HIGH });
  assert.deepEqual(r.body, { reasoning_effort: "low" });
});

test("generic chat does not offer none unless the registry lists it", () => {
  assert.deepEqual(
    offeredVariants({ provider: "openrouter", modelId: "some/model", transport: "chat", reasoningOptions: LOW_HIGH }),
    ["high", "low"],
  );
});

test("responses maps effort into reasoning with the summary unlock", () => {
  const r = resolveVariant({ provider: "openai", modelId: "gpt-x", transport: "responses", variant: "high", reasoningOptions: LOW_HIGH });
  assert.deepEqual(r.body, { reasoning: { summary: "auto", effort: "high" } });
});

const anthropic = (modelId, variant, reasoningOptions = [], maxTokens = 32000) =>
  resolveVariant({ provider: "anthropic", modelId, transport: "messages", variant, reasoningOptions, maxTokens });

test("anthropic rules are unchanged from thinkingFor", () => {
  const BUDGET = [{ type: "budget_tokens", min: 1024 }];
  const cases = [
    ["claude-opus-4-7", "high", [], { thinking: { type: "adaptive", display: "summarized" }, effort: "high" }],
    ["claude-sonnet-4-6", "max", [], { thinking: { type: "adaptive" }, effort: "max" }],
    ["claude-3-7-sonnet", "high", BUDGET, { thinking: { type: "enabled", budgetTokens: 15999 } }],
    ["claude-3-7-sonnet", "max", BUDGET, { thinking: { type: "enabled", budgetTokens: 31999 } }],
    ["MiniMax-M3", "thinking", [], { thinking: { type: "adaptive" } }],
    ["MiniMax-M3", "none", [], { thinking: { type: "disabled" } }],
    ["claude-opus-4-7", "none", [], {}],
  ];
  for (const [id, v, opts, body] of cases) {
    assert.deepEqual(anthropic(id, v, opts).body, body, `${id} ${v}`);
  }
});

test("an unknown name is refused with the offered list", () => {
  const r = resolveVariant({ provider: "p", modelId: "m", transport: "chat", variant: "turbo", reasoningOptions: LOW_HIGH });
  assert.equal(r.refused, 'variant "turbo" not offered for p/m; offered: high, low');
  assert.equal(r.body, undefined);
});

test("a model with no reasoning options offers nothing", () => {
  assert.deepEqual(offeredVariants({ provider: "p", modelId: "m", transport: "chat" }), []);
  assert.equal(
    resolveVariant({ provider: "p", modelId: "m", transport: "chat", variant: "high" }).refused,
    'variant "high" not offered for p/m; offered: (none)',
  );
});

test("the old verbatim fall-through is gone", () => {
  assert.match(anthropic("claude-opus-4-7", "ultra").refused, /^variant "ultra" not offered/);
});

test("the run gate refuses an unoffered variant and passes an offered one", async () => {
  const { variantGate } = await import("../src/variants.js");
  assert.equal(variantGate({ provider: "p", model_id: "m", variant: "turbo", reasoning_options: LOW_HIGH }, "chat"),
    'bad:model (variant "turbo" not offered for p/m; offered: high, low)');
  assert.equal(variantGate({ provider: "p", model_id: "m", variant: "low", reasoning_options: LOW_HIGH }, "chat"), null);
  assert.equal(variantGate({ provider: "p", model_id: "m" }, "chat"), null);
  assert.equal(variantGate({ provider: "p", model_id: "m", variant: "high" }, "chat"),
    'bad:model (variant "high" not offered for p/m; offered: (none))');
});
