/**
 * Stats page (usage ledger surface).
 *
 * Read-only telemetry over delegation records + their traces: totals,
 * activity, per-day trend + composition, per-model splits, outcomes,
 * tools and error classes. Counts and shapes only — the ledger never
 * collects prompt/response text (`docs/USAGE_LEDGER_PLAN.md`).
 * Computed on read; invalidated when delegations settle.
 *
 * Layout (STATS_POLISH_PLAN.md, extended 2026-11-26):
 *  - header + window picker (7 / 30 / 90 days) + computed-ago chip
 *  - tokens & cost row (order pinned: Turns, Input, Peak, Output,
 *    Cache, Est. cost)
 *  - activity row (agent time, steps, tool calls, bash, compactions,
 *    permission asks): run_watch.fold_run's counters, rolled up by the
 *    ledger. Hidden when an older server sends none of them.
 *  - Trend hero → breakdown grid → outcomes / context → status + tools
 *    → collapsible reference tables → failure classes.
 *
 * Policy (DESIGN.md §8): recharts is the adopted chart lib for this
 * page only. All cost display is Free-never-$0 and honest about
 * unpriced data (pre-1b payloads degrade to "unpriced", never throw).
 */
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Activity } from "lucide-react";
import { api } from "@/api/client";
import { useWS } from "@/context/WSProvider";
import { cn, fmt, fmtCost, fmtDuration, fmtTok, pct, relativeComputedAt } from "./stats/primitives";
import {
  ContextHint,
  DayComposition,
  ModelBars,
  OutcomeDonut,
  TrendHero,
  windowRange,
} from "./stats/charts";
import { SplitTable } from "./stats/tables";
import type { StatsSummary } from "@/types";

const WINDOWS = [7, 30, 90] as const;
const DEFAULT_WINDOW = 30;

// ---------- Loading skeleton ----------
function StatsSkeleton() {
  return (
    <div className="space-y-5 p-6" data-testid="stats-skeleton" aria-busy="true" aria-label="Loading usage">
      <div className="h-7 w-40 animate-pulse rounded-md bg-muted/60" />
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
        {Array.from({ length: 6 }).map((_, i) => (
          <div key={i} className="h-16 animate-pulse rounded-xl border border-border/60 bg-card/60" />
        ))}
      </div>
      <div className="h-56 animate-pulse rounded-xl border border-border/60 bg-card/60" />
      <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
        <div className="h-48 animate-pulse rounded-xl border border-border/60 bg-card/60" />
        <div className="h-48 animate-pulse rounded-xl border border-border/60 bg-card/60" />
      </div>
    </div>
  );
}

interface Card {
  label: string;
  value: string;
  sub?: string;
  title?: string;
}

function StatCard({ label, value, sub, title }: Card) {
  return (
    <div className="rounded-xl border border-border/60 bg-card/80 px-4 py-3 shadow-sm" title={title}>
      <p className="text-[11px] font-medium uppercase tracking-wide text-muted-foreground">
        {label}
      </p>
      <p className="mt-0.5 text-xl font-semibold tabular-nums">{value}</p>
      {sub && <p className="text-[11px] tabular-nums text-muted-foreground">{sub}</p>}
    </div>
  );
}

function CardRow({ testId, title, cards }: { testId: string; title: string; cards: Card[] }) {
  return (
    <section className="space-y-2" aria-label={title}>
      <h2 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">{title}</h2>
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6" data-testid={testId}>
        {cards.map((c) => (
          <StatCard key={c.label} {...c} />
        ))}
      </div>
    </section>
  );
}

function WindowPicker({ days, onChange }: { days: number; onChange: (d: number) => void }) {
  return (
    <div role="group" aria-label="Window" className="inline-flex rounded-md border border-border/60 bg-muted/40 p-0.5">
      {WINDOWS.map((d) => (
        <button
          key={d}
          type="button"
          aria-pressed={days === d}
          onClick={() => onChange(d)}
          className={cn(
            "rounded px-2 py-0.5 text-[11px] tabular-nums transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
            days === d ? "bg-card font-medium text-foreground shadow-sm" : "text-muted-foreground hover:text-foreground",
          )}
        >
          {d}d
        </button>
      ))}
    </div>
  );
}

function tokenCards(t: StatsSummary["totals"]): Card[] {
  const cost = fmtCost(t);
  const failed = t.turns > 0 ? `${((100 * t.failed) / t.turns).toFixed(1)}% failed` : undefined;
  return [
    { label: "Turns", value: fmt(t.turns), sub: failed },
    { label: "Input tokens", value: fmtTok(t.input), sub: "billed across steps", title: fmt(t.input) },
    {
      label: "Peak context",
      value: fmtTok(t.context_input ?? 0),
      sub: "largest live context",
      title: fmt(t.context_input ?? 0),
    },
    {
      label: "Output tokens",
      value: fmtTok(t.output),
      sub: t.reasoning > 0 ? `${fmtTok(t.reasoning)} reasoning` : undefined,
      title: fmt(t.output),
    },
    {
      label: "Cache read",
      value: fmtTok(t.cache_read),
      title: fmt(t.cache_read),
      sub: pct(t.cache_read, t.input) ? `${pct(t.cache_read, t.input)} of input` : undefined,
    },
    { label: "Est. cost", value: cost.value, sub: cost.sub },
  ];
}

/** The activity row, or null when the server sent no activity fields. */
function activityCards(t: StatsSummary["totals"]): Card[] | null {
  if (typeof t.steps !== "number") return null;
  const tools = t.tool_calls ?? 0;
  const bash = t.bash_calls ?? 0;
  const runs = t.completed_turns ?? 0;
  return [
    {
      label: "Agent time",
      value: fmtDuration(t.wall_seconds ?? 0),
      sub: `${fmt(runs)} completed`,
      title: "wall time from start to end of every completed turn, summed",
    },
    {
      label: "Steps",
      value: fmt(t.steps),
      sub: t.turns > 0 ? `${fmt(t.steps / t.turns)} per turn` : undefined,
      title: "model calls (compaction summaries not included)",
    },
    {
      label: "Tool calls",
      value: fmt(tools),
      sub: t.tool_failures ? `${fmt(t.tool_failures)} failed` : undefined,
    },
    {
      label: "Bash",
      value: fmt(bash),
      sub: [pct(bash, tools) && `${pct(bash, tools)} of tools`, t.bash_failures ? `${fmt(t.bash_failures)} failed` : null]
        .filter(Boolean)
        .join(" · ") || undefined,
    },
    { label: "Compactions", value: fmt(t.compactions ?? 0) },
    {
      label: "Permission asks",
      value: fmt(t.permission_asks ?? 0),
      title: "times an agent stopped to ask for a permission",
    },
  ];
}

function StatusBreakdown({ byStatus }: { byStatus: Record<string, number> }) {
  const entries = Object.entries(byStatus).sort((a, b) => b[1] - a[1]);
  if (entries.length === 0) return null;
  const total = entries.reduce((n, [, c]) => n + c, 0);
  return (
    <section data-testid="stats-status" className="space-y-2">
      <h2 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">By status</h2>
      <ul className="space-y-1 rounded-xl border border-border/60 bg-card/80 px-3 py-2">
        {entries.map(([status, count]) => (
          <li key={status} className="flex items-center justify-between gap-2 text-xs">
            <span className="font-mono">{status}</span>
            <span className="tabular-nums text-muted-foreground">
              {fmt(count)} · {pct(count, total)}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

function ToolBreakdown({ rows }: { rows: Array<{ tool: string; calls: number }> }) {
  if (rows.length === 0) return null;
  const top = rows.slice(0, 10);
  const max = top[0]?.calls || 1;
  const total = rows.reduce((n, r) => n + r.calls, 0);
  return (
    <section data-testid="stats-tools" className="space-y-2">
      <h2 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Tools{rows.length > top.length ? ` (top ${top.length} of ${rows.length})` : ""}
      </h2>
      <ul className="space-y-1 rounded-xl border border-border/60 bg-card/80 px-3 py-2">
        {top.map((r) => (
          <li key={r.tool} className="grid grid-cols-[7rem_1fr_auto] items-center gap-2 text-xs">
            <span className="truncate font-mono" title={r.tool}>{r.tool}</span>
            <span className="h-1.5 rounded-full bg-muted">
              <span
                className="block h-1.5 rounded-full bg-primary/70"
                style={{ width: `${(100 * r.calls) / max}%` }}
              />
            </span>
            <span className="tabular-nums text-muted-foreground">
              {fmt(r.calls)} · {pct(r.calls, total)}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

export function StatsPage() {
  const { subscribe } = useWS();
  const qc = useQueryClient();
  const [days, setDays] = useState<number>(DEFAULT_WINDOW);
  const { data, isLoading, error } = useQuery<StatsSummary>({
    queryKey: ["stats-summary", days],
    queryFn: () => api.getStatsSummary(days),
    // Switching the window keeps the current numbers on screen until
    // the new ones land, instead of flashing the skeleton.
    placeholderData: (previous) => previous,
  });

  useEffect(() => {
    const off = subscribe("delegation.status_changed", () => {
      void qc.invalidateQueries({ queryKey: ["stats-summary"] });
    });
    return () => off();
  }, [subscribe, qc]);

  if (isLoading) return <StatsSkeleton />;

  if (error || !data) {
    return (
      <div className="p-6" data-testid="stats-page">
        <p className="text-sm text-rose-500">
          Failed to load usage: {error ? (error as Error).message : "no data"}
        </p>
      </div>
    );
  }

  const t = data.totals;
  const succeeded = Math.max(0, t.completed_turns - t.failed);
  const activity = activityCards(t);

  return (
    <div className="space-y-5 p-6" data-testid="stats-page">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="flex items-center gap-2 text-xl font-semibold">
            <Activity size={18} className="text-primary" />
            Usage
          </h1>
          <p className="text-sm text-muted-foreground">
            Counts only, never message text
          </p>
        </div>
        <div className="flex items-center gap-2">
          <WindowPicker days={days} onChange={setDays} />
          <span
            className="rounded-md border border-border/60 bg-muted/40 px-2.5 py-1 text-[11px] tabular-nums text-muted-foreground"
            title={new Date(data.generated_at).toLocaleString()}
          >
            Last {data.window_days} days · computed {relativeComputedAt(data.generated_at)}
          </span>
        </div>
      </header>

      {t.turns === 0 ? (
        <p className="rounded-xl border border-dashed border-border px-4 py-8 text-center text-sm text-muted-foreground">
          No turns recorded in this window yet — run a chat turn or a delegation.
        </p>
      ) : (
        <>
          <CardRow testId="stats-totals" title="Tokens and cost" cards={tokenCards(t)} />
          {activity && <CardRow testId="stats-activity" title="Activity" cards={activity} />}

          <TrendHero rows={data.by_day} range={windowRange(data.generated_at, data.window_days)} />

          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            <ModelBars rows={data.by_model} />
            <DayComposition rows={data.by_day} />
          </div>

          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            <OutcomeDonut succeeded={succeeded} failed={t.failed} />
            <ContextHint peak={t.context_input ?? 0} billed={t.input} />
          </div>

          <div className="grid grid-cols-1 gap-4 xl:grid-cols-2">
            <StatusBreakdown byStatus={data.by_status} />
            <ToolBreakdown rows={data.by_tool ?? []} />
          </div>

          <SplitTable
            testId="stats-by-day"
            title="Per day"
            rows={data.by_day}
            nameOf={(r) => ({ key: r.day, label: r.day })}
            defaultOpen
          />
          <SplitTable
            testId="stats-by-model"
            title="Per model"
            rows={data.by_model}
            nameOf={(r) => ({ key: r.model, label: r.model })}
            defaultOpen
          />
          <SplitTable
            testId="stats-by-project"
            title="Per project"
            rows={data.by_project}
            nameOf={(r) => ({ key: r.project, label: r.project })}
          />
          <SplitTable
            testId="stats-by-agent"
            title="Per specialist"
            rows={data.by_agent}
            nameOf={(r) => ({ key: r.agent, label: r.agent })}
          />
          <SplitTable
            testId="stats-by-kind"
            title="Per kind"
            rows={data.by_kind}
            nameOf={(r) => ({ key: r.kind, label: r.kind })}
          />

          {data.by_error.length > 0 && (
            <section data-testid="stats-errors">
              <h2 className="mb-2 text-xs font-semibold uppercase tracking-wide text-muted-foreground">
                Failure classes
              </h2>
              <ul className="grid grid-cols-1 gap-1 sm:grid-cols-2 lg:grid-cols-3">
                {data.by_error.map((e) => (
                  <li
                    key={e.error}
                    className="flex items-center justify-between gap-2 rounded-lg border border-border/50 bg-muted/30 px-3 py-1.5 text-xs"
                  >
                    <code className="truncate font-mono" title={e.error}>{e.error}</code>
                    <span className="tabular-nums text-muted-foreground">×{e.count}</span>
                  </li>
                ))}
              </ul>
            </section>
          )}
        </>
      )}
    </div>
  );
}

export default StatsPage;
