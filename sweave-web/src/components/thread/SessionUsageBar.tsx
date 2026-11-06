/**
 * Session detail bar (chat header) + in-depth breakdown.
 *
 * The sticky slim strip above the thread: context used (peak live
 * context vs the orchestrator model's limit, e.g. 245K/1.0M),
 * session price (all session work: chat turns + deferred specialist
 * children), turn count — plus every future backend metric for free.
 * The `Details` toggle opens the in-depth panel: prompt composition
 * (what the context is MADE of), token totals, tool-call share,
 * per-model limits + cost.
 *
 * Extendible contract: the bar renders `usage.items[]` generically
 * (`{key, label, value, display, hint?, tone?}`). Known keys
 * (`context`/`cost`/`turns`) get rich rendering (progress bar,
 * tone colors); unknown keys degrade to plain pills. Breakdown keys
 * (`prompt_composition`/`tools`/per-model cost) are additive — a
 * stale server omits them and each section degrades to an honest
 * empty state. A failed fetch renders nothing (usage is
 * supplementary, never load-bearing — the TurnDelegations
 * precedent).
 *
 * Freshness: refetches on `message.added` (session match) +
 * `delegation.status_changed` (any — child events carry no parent
 * link, and the list is one tiny cached query). The dev lab renders
 * Thread without a WSProvider; default to unsubscribed there.
 */
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { ChevronDown, Coins, Gauge, Hash } from "lucide-react";
import { api } from "@/api/client";
import { useWS } from "@/context/WSProvider";
import type {
  SessionUsage,
  SessionUsageComposition,
  SessionUsageItem,
  SessionUsageTools,
} from "@/types";
import { cn } from "@/utils/cn";

/** Compact token scale (1.2K / 3.4M) — mirrors stats fmtTok. */
export function fmtTok(n: number): string {
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(n >= 10_000_000 ? 0 : 1)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(n >= 10_000 ? 0 : 1)}K`;
  return `${Math.round(n)}`;
}

/** Cost pill text: Free-never-$0, unpriced-never-$0. Pure for tests. */
export function fmtCostDisplay(usage: SessionUsage): string {
  if (usage.price.unpriced && usage.price.estimated_cost <= 0) return "unpriced";
  if (!usage.price.unpriced && usage.price.estimated_cost <= 0) return "Free";
  if (usage.price.estimated_cost > 0) return `$${usage.price.estimated_cost.toFixed(4)}`;
  return "unpriced";
}

/**
 * Fallback pill text when the server predates `display` (stale-server
 * degrade): context renders used/limit, cost renders Free/unpriced/$,
 * everything else the raw value. Pure for the pin test.
 */
export function fallbackDisplay(item: SessionUsageItem, usage: SessionUsage): string {
  if (item.display != null && item.display !== "") return item.display;
  switch (item.key) {
    case "context": {
      const used = usage.context.used ?? 0;
      const limit = usage.context.limit;
      return limit ? `${fmtTok(used)}/${fmtTok(limit)}` : used ? fmtTok(used) : "—";
    }
    case "cost":
      return fmtCostDisplay(usage);
    case "turns":
      return `${usage.turns}`;
    default:
      return item.value != null ? `${item.value}` : "—";
  }
}

function toneClass(tone: SessionUsageItem["tone"]): string {
  switch (tone) {
    case "warning":
      return "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300";
    case "critical":
      return "border-rose-500/40 bg-rose-500/10 text-rose-700 dark:text-rose-300";
    default:
      return "border-border/60 bg-muted/40 text-muted-foreground";
  }
}

function ItemIcon({ itemKey }: { itemKey: string }) {
  const cls = "h-3 w-3 shrink-0 opacity-70";
  switch (itemKey) {
    case "context":
      return <Gauge className={cls} aria-hidden />;
    case "cost":
      return <Coins className={cls} aria-hidden />;
    case "turns":
      return <Hash className={cls} aria-hidden />;
    default:
      return null;
  }
}

export function SessionUsageBar({
  sessionId,
  actions,
}: {
  sessionId: string | null;
  /** Session actions at the row's end. They stay when usage can't load. */
  actions?: React.ReactNode;
}) {
  const qc = useQueryClient();
  const [expanded, setExpanded] = useState(false);
  const { data, isLoading, error } = useQuery<SessionUsage>({
    queryKey: ["session-usage", sessionId],
    queryFn: () => api.getSessionUsage(sessionId!),
    enabled: !!sessionId,
    retry: false,
  });

  let subscribe: ((event: string, handler: (envelope: { data?: unknown }) => void) => () => void) | null =
    null;
  try {
    subscribe = useWS().subscribe;
  } catch {
    subscribe = null;
  }
  useEffect(() => {
    if (!subscribe || !sessionId) return;
    const invalidate = () => {
      void qc.invalidateQueries({ queryKey: ["session-usage", sessionId] });
    };
    const offAdded = subscribe("message.added", (env) => {
      const data = (env as { data?: { session_id?: unknown } })?.data;
      if (data?.session_id !== sessionId) return;
      invalidate();
    });
    // Child status events carry no parent link — any settle may move
    // this session's totals, so resubscribe the one tiny query.
    const offStatus = subscribe("delegation.status_changed", () => invalidate());
    return () => {
      offAdded();
      offStatus();
    };
  }, [subscribe, qc, sessionId]);

  // Collapse the breakdown on session switch.
  useEffect(() => {
    setExpanded(false);
  }, [sessionId]);

  if (!sessionId) return null;
  const usageFailed = !!error || (!isLoading && !data);
  if (usageFailed && !actions) return null;

  const items = data?.items ?? [];
  const pct = data?.context.pct ?? null;

  return (
    <div
      data-testid="session-usage-bar"
      aria-label="Session detail"
      className="flex shrink-0 flex-col border-b border-border/60 bg-background/80 backdrop-blur"
    >
      <div className="flex items-center gap-1.5 overflow-x-auto px-4 py-1.5 scrollbar-thin">
        {usageFailed ? null : isLoading || !data ? (
          <div data-testid="session-usage-skeleton" aria-busy="true" className="flex items-center gap-1.5">
            {[0, 1, 2].map((i) => (
              <span key={i} className="h-6 w-24 animate-pulse rounded-full bg-muted/60" />
            ))}
          </div>
        ) : (
          <>
            {items.map((item) => (
              <span
                key={item.key}
                data-testid={
                  item.key === "context"
                    ? "session-usage-context"
                    : item.key === "cost"
                      ? "session-usage-cost"
                      : item.key === "turns"
                        ? "session-usage-turns"
                        : `session-usage-item-${item.key}`
                }
                title={item.hint ?? `${item.label}: ${fallbackDisplay(item, data)}`}
                className={cn(
                  "flex shrink-0 items-center gap-1.5 rounded-full border px-2.5 py-1 text-[11px] tabular-nums",
                  toneClass(item.tone),
                )}
              >
                <ItemIcon itemKey={item.key} />
                <span className="font-medium">{item.label}</span>
                <span className="font-semibold text-foreground">{fallbackDisplay(item, data)}</span>
                {item.key === "context" && pct != null && (
                  <span
                    aria-hidden
                    className="h-1 w-12 overflow-hidden rounded-full bg-muted"
                  >
                    <span
                      data-testid="session-usage-context-bar"
                      className={cn(
                        "block h-full rounded-full",
                        (item.tone ?? "default") === "critical"
                          ? "bg-rose-500"
                          : (item.tone ?? "default") === "warning"
                            ? "bg-amber-500"
                            : "bg-primary",
                      )}
                      style={{ width: `${Math.min(100, Math.max(0, pct * 100))}%` }}
                    />
                  </span>
                )}
              </span>
            ))}
            <button
              type="button"
              onClick={() => setExpanded((v) => !v)}
              aria-expanded={expanded}
              data-testid="session-usage-expand"
              title={expanded ? "Hide usage breakdown" : "Show usage breakdown"}
              className="flex shrink-0 items-center gap-1 rounded-full border border-border/60 bg-muted/40 px-2 py-1 text-[11px] text-muted-foreground transition-colors hover:text-foreground"
            >
              <ChevronDown
                size={12}
                className={cn("transition-transform", expanded && "rotate-180")}
              />
              {expanded ? "Hide" : "Details"}
            </button>
          </>
        )}
        {actions}
      </div>
      {expanded && data && !usageFailed && <DetailPanel usage={data} />}
    </div>
  );
}

// ---------------------------------------------------------------------------
// In-depth breakdown panel
// ---------------------------------------------------------------------------

/** Stacked-bar palette (cycles for forward-compat extra sections). */
const SECTION_COLORS = [
  "bg-primary",
  "bg-sky-500",
  "bg-violet-500",
  "bg-amber-500",
  "bg-emerald-500",
  "bg-rose-500",
  "bg-slate-500",
  "bg-teal-500",
];

function Section({
  testId,
  title,
  hint,
  children,
}: {
  testId: string;
  title: string;
  hint?: string;
  children: React.ReactNode;
}) {
  return (
    <section data-testid={testId} className="min-w-0">
      <h3
        className="mb-1.5 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground"
        title={hint}
      >
        {title}
      </h3>
      {children}
    </section>
  );
}

function EmptyNote({ testId, children }: { testId: string; children: React.ReactNode }) {
  return (
    <p
      data-testid={testId}
      className="rounded-lg border border-dashed border-border/60 px-2.5 py-2 text-[11px] text-muted-foreground"
    >
      {children}
    </p>
  );
}

/**
 * What the freshest prompt is MADE of — section chars + share of the
 * composed total, with dropped-section notes. Stale servers (no key)
 * and quiet sessions (null) both degrade to the honest empty state.
 */
function CompositionSection({ comp }: { comp: SessionUsageComposition | null | undefined }) {
  if (!comp) {
    return (
      <EmptyNote testId="detail-composition-empty">
        No prompt-composition telemetry yet — reported from the next chat turn.
      </EmptyNote>
    );
  }
  const droppedEntries = Object.entries(comp.dropped ?? {});
  return (
    <div className="space-y-1.5">
      <div
        data-testid="detail-composition-bar"
        aria-hidden
        title={`Composed prompt: ${fmtTok(comp.total_chars)} chars`}
        className="flex h-2 overflow-hidden rounded-full bg-muted"
      >
        {comp.sections.map((s, i) => (
          <span
            key={s.key}
            className={cn(SECTION_COLORS[i % SECTION_COLORS.length])}
            style={{ width: `${Math.min(100, Math.max(0, (s.pct ?? 0) * 100))}%` }}
          />
        ))}
      </div>
      <ul className="space-y-1">
        {comp.sections.map((s, i) => (
          <li
            key={s.key}
            data-testid={`detail-composition-row-${s.key}`}
            className="flex items-center gap-2 text-[11px] tabular-nums"
          >
            <span
              aria-hidden
              className={cn("h-2 w-2 shrink-0 rounded-sm", SECTION_COLORS[i % SECTION_COLORS.length])}
            />
            <span className="min-w-0 flex-1 truncate text-muted-foreground">{s.label}</span>
            <span className="font-medium text-foreground">{fmtTok(s.chars)}</span>
            <span className="w-11 shrink-0 text-right text-muted-foreground">
              {((s.pct ?? 0) * 100).toFixed(1)}%
            </span>
          </li>
        ))}
      </ul>
      {droppedEntries.length > 0 && (
        <p data-testid="detail-composition-dropped" className="text-[11px] text-amber-600 dark:text-amber-400">
          Over budget, dropped: {droppedEntries.map(([label, n]) => `${label} ×${n}`).join(" · ")}
        </p>
      )}
    </div>
  );
}

/** Billed totals vs the peak that sizes the fire risk. */
function TokensSection({ usage }: { usage: SessionUsage }) {
  const t = usage.tokens;
  const billed = t.input + t.output;
  const row = (label: string, value: number, shareOf: number | null, testKey: string) => (
    <li
      key={testKey}
      data-testid={`detail-tokens-row-${testKey}`}
      className="flex items-center gap-2 text-[11px] tabular-nums"
    >
      <span className="min-w-0 flex-1 truncate text-muted-foreground">{label}</span>
      <span className="font-medium text-foreground">{fmtTok(value)}</span>
      <span className="w-11 shrink-0 text-right text-muted-foreground">
        {shareOf != null && shareOf > 0 ? `${((value / shareOf) * 100).toFixed(1)}%` : "—"}
      </span>
    </li>
  );
  return (
    <div className="space-y-1.5">
      <ul className="space-y-1">
        {row("Billed input (all steps)", t.input, billed, "input")}
        {row("Output", t.output, billed, "output")}
        {row("Reasoning", t.reasoning, billed, "reasoning")}
        {row("Cache read", t.cache_read, billed, "cache-read")}
        {row("Cache write", t.cache_write, billed, "cache-write")}
      </ul>
      <p className="text-[11px] leading-relaxed text-muted-foreground">
        Peak live context{" "}
        <span className="font-semibold text-foreground">{fmtTok(t.context_input)}</span> — billed
        input sums every step (steps×context); the peak is the size that matters.
      </p>
    </div>
  );
}

/** Tool-call share: calls + errors + output-volume share per tool. */
function ToolsSection({ tools }: { tools: SessionUsageTools | null | undefined }) {
  if (!tools || tools.total_calls === 0) {
    return (
      <EmptyNote testId="detail-tools-empty">
        No tool telemetry yet — tool shares appear once a turn runs tools.
      </EmptyNote>
    );
  }
  return (
    <div className="space-y-1.5">
      <p className="text-[11px] tabular-nums text-muted-foreground">
        {tools.total_calls} call{tools.total_calls === 1 ? "" : "s"}
        {tools.total_errors > 0 && (
          <span className="text-rose-600 dark:text-rose-400"> · {tools.total_errors} failed</span>
        )}{" "}
        · {fmtTok(tools.output_chars)} output
      </p>
      <ul className="space-y-1">
        {tools.by_tool.map((r) => (
          <li
            key={r.tool}
            data-testid={`detail-tools-row-${r.tool}`}
            className="flex items-center gap-2 text-[11px] tabular-nums"
          >
            <span className="min-w-0 flex-1 truncate font-mono text-foreground/90">{r.tool}</span>
            <span className="shrink-0 text-muted-foreground">
              ×{r.calls}
              {r.errors > 0 && (
                <span className="text-rose-600 dark:text-rose-400"> ✕{r.errors}</span>
              )}
            </span>
            <span
              aria-hidden
              className="h-1 w-14 shrink-0 overflow-hidden rounded-full bg-muted"
            >
              <span
                className="block h-full rounded-full bg-primary"
                style={{ width: `${Math.min(100, Math.max(0, (r.share ?? 0) * 100))}%` }}
              />
            </span>
            <span className="w-11 shrink-0 text-right text-muted-foreground">
              {((r.share ?? 0) * 100).toFixed(1)}%
            </span>
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Price total + per-model cost rows. */
function CostSection({ usage }: { usage: SessionUsage }) {
  const priced = (usage.by_model ?? []).filter(
    (m) => typeof m.estimated_cost === "number" && (m.estimated_cost ?? 0) > 0,
  );
  return (
    <div className="space-y-1.5">
      <p data-testid="detail-cost-total" className="text-[11px] tabular-nums">
        <span className="font-semibold text-foreground">{fmtCostDisplay(usage)}</span>{" "}
        <span className="text-muted-foreground">
          {usage.price.cost_source === "provider"
            ? "provider-reported"
            : usage.price.cost_source === "rates"
              ? "estimated from rates"
              : "no rates for these models"}
        </span>
      </p>
      {priced.length > 0 && (
        <ul className="space-y-1">
          {priced.map((m) => (
            <li
              key={m.model}
              data-testid={`detail-cost-row-${m.model}`}
              className="flex items-center gap-2 text-[11px] tabular-nums"
            >
              <span className="min-w-0 flex-1 truncate font-mono text-muted-foreground">
                {m.model}
              </span>
              <span className="font-medium text-foreground">
                ${(m.estimated_cost ?? 0).toFixed(4)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

function costTitle(m: { estimated_cost?: number | null; unpriced?: boolean | null }): string {
  if (typeof m.estimated_cost === "number" && m.estimated_cost > 0) {
    return ` · cost $${m.estimated_cost.toFixed(4)}`;
  }
  if (m.unpriced) return " · unpriced";
  return "";
}

export function DetailPanel({ usage }: { usage: SessionUsage }) {
  const perModel = usage.context.per_model ?? [];
  return (
    <div
      data-testid="session-usage-detail"
      className="grid max-h-72 grid-cols-1 gap-4 overflow-y-auto border-t border-border/60 px-4 py-3 scrollbar-thin md:grid-cols-2"
    >
      <Section
        testId="detail-composition"
        title="Prompt composition"
        hint="Freshest chat turn's composed prompt: what fills the context"
      >
        <CompositionSection comp={usage.prompt_composition} />
      </Section>
      <Section
        testId="detail-tokens"
        title="Tokens"
        hint="Billed sums across every step; shares are of billed input+output"
      >
        <TokensSection usage={usage} />
      </Section>
      <Section
        testId="detail-tools"
        title="Tool calls"
        hint="Share = fraction of total tool-output volume"
      >
        <ToolsSection tools={usage.tools} />
      </Section>
      <div className="space-y-4">
        <Section
          testId="detail-cost"
          title="Cost"
          hint="Summed per-turn pricing: provider cost wins, else sidecar rates"
        >
          <CostSection usage={usage} />
        </Section>
        {perModel.length > 0 && (
          <Section
            testId="session-usage-models"
            title="Per-model limits"
            hint="Peak live context vs each touched model's limit"
          >
            <div className="flex flex-wrap items-center gap-1.5">
              {perModel.map((m) => (
                <span
                  key={m.model}
                  data-testid={`session-usage-model-${m.model}`}
                  title={
                    (m.context_limit
                      ? `${m.model}: peak ${fmtTok(m.context_used)} of ${fmtTok(m.context_limit)} limit · ${m.turns} turn${m.turns === 1 ? "" : "s"}`
                      : `${m.model}: peak ${fmtTok(m.context_used)} (limit unknown) · ${m.turns} turn${m.turns === 1 ? "" : "s"}`) +
                    costTitle(m)
                  }
                  className="rounded-full border border-border/50 bg-card px-2 py-1 font-mono text-[10px] tabular-nums text-muted-foreground"
                >
                  {m.model} · {m.context_limit ? `${fmtTok(m.context_used)}/${fmtTok(m.context_limit)}` : fmtTok(m.context_used)}
                </span>
              ))}
            </div>
          </Section>
        )}
      </div>
    </div>
  );
}
