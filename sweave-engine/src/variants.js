/**
 * Model variants: the one table of what a variant name means
 * (spec docs/superpowers/specs/2026-11-30-model-variants-design.md).
 *
 * Question: which variant names does a model offer on a transport, and
 * what request fields does each send? Owner: this module. The registry
 * supplies the facts (`reasoningOptions`, models.dev `reasoning_options`:
 * `{type:"effort", values}`, `{type:"toggle"}`, `{type:"budget_tokens"}`);
 * this table supplies the meaning. A name the table cannot expand is
 * refused before any provider call (user ruling 2026-11-30) — there is
 * no verbatim pass-through.
 *
 * Rules are ordered; the first whose `match` holds answers. The
 * Anthropic rule is opencode's variants() conversion, moved here
 * unchanged from messages.js (thinkingFor) minus its verbatim
 * fall-through.
 */

/** Effort values the registry lists for the model. */
function effortValues(reasoningOptions) {
  const out = [];
  for (const o of reasoningOptions || []) {
    if (o && o.type === "effort" && Array.isArray(o.values)) {
      for (const v of o.values) if (typeof v === "string" && v) out.push(v);
    }
  }
  return out;
}

function hasOption(reasoningOptions, type) {
  return (reasoningOptions || []).some((o) => o && o.type === type);
}

export function anthropicUsesModernAdaptiveThinking(apiId) {
  if (!String(apiId || "").toLowerCase().includes("claude-")) return false;
  // Family-first (claude-opus-4.7) and version-first (claude-4.7-opus);
  // minors capped at two digits so release dates (claude-opus-4-20250514)
  // never read as versions. Unparseable → modern (opencode default).
  const version = /claude-(?:[a-z]+-)?(\d+)(?:[.-](\d{1,2}))?(?:[.@-]|$)/i.exec(String(apiId));
  if (!version) return true;
  const major = Number(version[1]);
  const minor = Number(version[2] ?? 0);
  return major > 4 || (major === 4 && minor >= 7);
}

export function anthropicAdaptiveEfforts(apiId) {
  if (anthropicUsesModernAdaptiveThinking(apiId)) {
    return ["low", "medium", "high", "xhigh", "max"];
  }
  const id = String(apiId || "");
  if (
    ["opus-4-6", "opus-4.6", "4-6-opus", "4.6-opus", "sonnet-4-6", "sonnet-4.6", "4-6-sonnet", "4.6-sonnet"]
      .some((v) => id.includes(v))
  ) {
    return ["low", "medium", "high", "max"];
  }
  return null;
}

const isMinimax = (modelId) => String(modelId || "").toLowerCase().includes("minimax");

const RULES = [
  {
    name: "anthropic",
    match: ({ transport }) => transport === "messages",
    offers: ({ modelId, reasoningOptions }) => {
      const adaptive = anthropicAdaptiveEfforts(modelId) || [];
      const names = [...adaptive, ...effortValues(reasoningOptions), "none"];
      if (!adaptive.length && hasOption(reasoningOptions, "budget_tokens")) names.push("high", "max");
      if (isMinimax(modelId)) names.push("thinking");
      return names;
    },
    // `none`: omitted (default = no extended thinking), except minimax
    // whose anthropic interface defaults thinking ON → explicit disabled.
    // `thinking` (minimax toggle): adaptive without an effort value.
    // Adaptive-listed values: adaptive [+summarized on modern models]
    // with effort TOP-LEVEL, as opencode sends it. high/max on older
    // budget-only models: a budget from OUR max_tokens (budget <
    // max_tokens by construction, including after halving).
    expand: ({ modelId, variant, maxTokens }) => {
      if (variant === "none") return isMinimax(modelId) ? { thinking: { type: "disabled" } } : {};
      if (variant === "thinking") return { thinking: { type: "adaptive" } };
      const adaptive = anthropicAdaptiveEfforts(modelId);
      if (adaptive && adaptive.includes(variant)) {
        return {
          thinking: {
            type: "adaptive",
            ...(anthropicUsesModernAdaptiveThinking(modelId) ? { display: "summarized" } : {}),
          },
          effort: variant,
        };
      }
      if ((variant === "high" || variant === "max") && Number.isFinite(maxTokens)) {
        const cap = Math.max(1024, Math.floor(maxTokens) - 1);
        const budget = variant === "high" ? Math.min(16000, Math.floor(cap / 2)) : Math.min(31999, cap);
        return { thinking: { type: "enabled", budgetTokens: Math.max(1024, budget) } };
      }
      // An effort value the registry lists for a non-adaptive model.
      return { thinking: { type: "adaptive", display: "summarized" }, effort: variant };
    },
  },
  {
    name: "glm",
    match: ({ transport, modelId }) => transport === "chat" && /glm/i.test(String(modelId || "")),
    offers: ({ reasoningOptions }) => [...effortValues(reasoningOptions), "thinking", "none"],
    // Zhipu's wire, as opencode sends it for zai/zhipuai
    // (transform.ts: `thinking: { type: "enabled", clear_thinking: false }`).
    // NOT DashScope's `enable_thinking`: the live gate (2026-11-30)
    // showed that field silences glm's reasoning through opencode-go.
    expand: ({ variant }) => {
      if (variant === "none") return { thinking: { type: "disabled" } };
      if (variant === "thinking") return { thinking: { type: "enabled", clear_thinking: false } };
      return { reasoning_effort: variant };
    },
  },
  {
    name: "chat",
    match: ({ transport }) => transport === "chat",
    offers: ({ reasoningOptions }) => effortValues(reasoningOptions),
    expand: ({ variant }) => ({ reasoning_effort: variant }),
  },
  {
    name: "responses",
    match: ({ transport }) => transport === "responses",
    offers: ({ reasoningOptions }) => effortValues(reasoningOptions),
    expand: ({ variant }) => ({ reasoning: { summary: "auto", effort: variant } }),
  },
];

function ruleFor(args) {
  return RULES.find((r) => r.match(args)) || null;
}

/** Sorted, unique variant names the model offers on this transport. */
export function offeredVariants({ provider, modelId, transport, reasoningOptions = [] }) {
  const rule = ruleFor({ provider, modelId, transport });
  if (!rule) return [];
  return [...new Set(rule.offers({ provider, modelId, transport, reasoningOptions }))].sort();
}

/**
 * Expand a variant name into request fields, or refuse it.
 * Returns `{ body }` or `{ refused }`. Call only when a variant is set;
 * with none, each transport keeps its own default.
 */
export function resolveVariant({ provider, modelId, transport, variant, reasoningOptions = [], maxTokens }) {
  const offered = offeredVariants({ provider, modelId, transport, reasoningOptions });
  if (!offered.includes(variant)) {
    return {
      refused: `variant ${JSON.stringify(String(variant))} not offered for ${provider}/${modelId}; offered: ${offered.length ? offered.join(", ") : "(none)"}`,
    };
  }
  const rule = ruleFor({ provider, modelId, transport });
  return { body: rule.expand({ provider, modelId, transport, variant, reasoningOptions, maxTokens }) };
}

/**
 * The request fields for a run's variant (`{}` when none is set).
 * Throws on a name the table cannot expand: the run gate
 * (variantGate) refuses those before any provider call, so reaching
 * here with one is a bug, never a request to send.
 */
export function variantFields({ provider, modelId, transport, variant, reasoningOptions, maxTokens }) {
  if (variant === undefined || variant === null || variant === "") return {};
  const r = resolveVariant({ provider, modelId, transport, variant, reasoningOptions: reasoningOptions || [], maxTokens });
  if (r.refused) throw new Error(`bad:model (${r.refused})`);
  return r.body;
}

/**
 * The run gate: `bad:model (...)` when the run body's variant is not
 * offered for its model on `transport`, else null. One check for the
 * loop and the single-shot path (serve.js runTurn).
 */
export function variantGate(model, transport) {
  if (!model || model.variant === undefined || model.variant === null || model.variant === "") return null;
  const r = resolveVariant({
    provider: model.provider,
    modelId: model.model_id,
    transport,
    variant: model.variant,
    reasoningOptions: Array.isArray(model.reasoning_options) ? model.reasoning_options : [],
    maxTokens: 32000,
  });
  return r.refused ? `bad:model (${r.refused})` : null;
}
