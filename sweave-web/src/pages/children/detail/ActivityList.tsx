/**
 * Activity: every tool call a delegation made, as one compact line each
 * (UI pass 2026-11-27).
 *
 * A long run makes hundreds of calls (the reviewer in dogfood run 2 made
 * 935), so rows are one line until opened; an opened row renders the
 * rich card (`ToolTimelineRow`) and, when the payload carried only a
 * preview of the output, fetches the whole call. Filters: failed only,
 * and by tool. Newest first by default (ruling Q2), with a toggle.
 */
import { useMemo, useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight, CircleAlert, CircleCheck, CircleDashed, Loader2 } from "lucide-react";
import { api } from "@/api/client";
import { cn } from "@/utils/cn";
import type { ToolTimelineEntry } from "@/types";
import { ToolTimelineRow } from "./sections";
import { fmtMillis, toolMillis, toolOutcome, toolSummary, type ToolOutcome } from "./format";

const PAGE = 150;

export function ActivityList({
  delegationId,
  tools,
}: {
  delegationId: string;
  tools: ToolTimelineEntry[];
}) {
  const [failedOnly, setFailedOnly] = useState(false);
  const [toolFilter, setToolFilter] = useState<string | null>(null);
  const [newestFirst, setNewestFirst] = useState(true);
  const [limit, setLimit] = useState(PAGE);

  const counts = useMemo(() => {
    const byTool = new Map<string, number>();
    let failed = 0;
    for (const t of tools) {
      const name = t.tool ?? "tool";
      byTool.set(name, (byTool.get(name) ?? 0) + 1);
      if (toolOutcome(t) === "failed") failed += 1;
    }
    return { byTool: [...byTool.entries()].sort((a, b) => b[1] - a[1]), failed };
  }, [tools]);

  const shown = useMemo(() => {
    const rows = tools.filter(
      (t) =>
        (!failedOnly || toolOutcome(t) === "failed") &&
        (toolFilter === null || (t.tool ?? "tool") === toolFilter),
    );
    return newestFirst ? [...rows].reverse() : rows;
  }, [tools, failedOnly, toolFilter, newestFirst]);

  if (tools.length === 0) {
    return (
      <p data-testid="activity-empty" className="text-sm text-muted-foreground">
        No tool calls recorded for this delegation.
      </p>
    );
  }

  return (
    <section data-testid="activity-list" className="space-y-3">
      <div className="flex flex-wrap items-center gap-1.5">
        <Chip active={!failedOnly && toolFilter === null} onClick={() => { setFailedOnly(false); setToolFilter(null); }}>
          All <span className="tabular-nums text-muted-foreground">{tools.length}</span>
        </Chip>
        {counts.failed > 0 && (
          <Chip active={failedOnly} onClick={() => setFailedOnly((v) => !v)} testId="activity-failed-only">
            <CircleAlert size={12} className="text-amber-600 dark:text-amber-400" /> Failed{" "}
            <span className="tabular-nums text-muted-foreground">{counts.failed}</span>
          </Chip>
        )}
        {counts.byTool.slice(0, 8).map(([name, n]) => (
          <Chip
            key={name}
            active={toolFilter === name}
            onClick={() => setToolFilter((cur) => (cur === name ? null : name))}
            testId={`activity-tool-${name}`}
          >
            <span className="font-mono">{name}</span> <span className="tabular-nums text-muted-foreground">{n}</span>
          </Chip>
        ))}
        <button
          type="button"
          onClick={() => setNewestFirst((v) => !v)}
          className="ml-auto text-xs text-muted-foreground hover:text-foreground"
          data-testid="activity-order"
        >
          {newestFirst ? "Newest first" : "Oldest first"}
        </button>
      </div>

      <ol className="divide-y divide-border/60 rounded-lg border border-border/60">
        {shown.slice(0, limit).map((t) => (
          <ActivityRow key={t.callID} delegationId={delegationId} tool={t} />
        ))}
      </ol>
      {shown.length === 0 && <p className="text-xs text-muted-foreground">No calls match.</p>}
      {shown.length > limit && (
        <button
          type="button"
          onClick={() => setLimit((n) => n + PAGE)}
          className="w-full rounded-md border border-border py-1.5 text-xs text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          Show {Math.min(PAGE, shown.length - limit)} more of {shown.length - limit}
        </button>
      )}
    </section>
  );
}

function Chip({
  active,
  onClick,
  children,
  testId,
}: {
  active: boolean;
  onClick: () => void;
  children: React.ReactNode;
  testId?: string;
}) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      data-testid={testId}
      className={cn(
        "inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-xs transition-colors",
        active ? "border-primary/50 bg-primary/10 text-foreground" : "border-border text-muted-foreground hover:text-foreground",
      )}
    >
      {children}
    </button>
  );
}

const OUTCOME_ICON: Record<ToolOutcome, React.ReactNode> = {
  ok: <CircleCheck size={14} className="text-emerald-600 dark:text-emerald-400" aria-label="succeeded" />,
  failed: <CircleAlert size={14} className="text-amber-600 dark:text-amber-400" aria-label="failed" />,
  running: <Loader2 size={14} className="animate-spin text-muted-foreground" aria-label="running" />,
  aborted: <CircleDashed size={14} className="text-muted-foreground" aria-label="aborted" />,
  unknown: <CircleDashed size={14} className="text-muted-foreground" aria-label="no result" />,
};

function ActivityRow({ delegationId, tool }: { delegationId: string; tool: ToolTimelineEntry }) {
  const [open, setOpen] = useState(false);
  const ms = toolMillis(tool);
  const outcome = toolOutcome(tool);
  return (
    <li data-testid={`activity-row-${tool.callID}`}>
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 px-3 py-2 text-left text-xs hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring/40"
      >
        <ChevronRight size={12} className={cn("shrink-0 text-muted-foreground transition-transform", open && "rotate-90")} />
        <span className="shrink-0">{OUTCOME_ICON[outcome]}</span>
        <span className="w-16 shrink-0 truncate font-mono font-medium">{tool.tool ?? "tool"}</span>
        <span className="min-w-0 flex-1 truncate font-mono text-muted-foreground">{toolSummary(tool)}</span>
        {ms !== null && <span className="shrink-0 tabular-nums text-muted-foreground">{fmtMillis(ms)}</span>}
      </button>
      {open && <ActivityRowBody delegationId={delegationId} tool={tool} />}
    </li>
  );
}

/** The opened row: the rich card, with the whole output fetched if clipped. */
function ActivityRowBody({ delegationId, tool }: { delegationId: string; tool: ToolTimelineEntry }) {
  const { data, isFetching, error } = useQuery({
    queryKey: ["delegation-tool", delegationId, tool.callID],
    queryFn: () => api.getDelegationToolCall(delegationId, tool.callID),
    enabled: !!tool.output_truncated,
    staleTime: Infinity,
  });
  const full = data ? { ...tool, ...data } : tool;
  return (
    <div className="space-y-1.5 px-3 pb-3">
      {tool.output_truncated && (
        <p className="text-[11px] text-muted-foreground" data-testid={`activity-full-${tool.callID}`}>
          {isFetching
            ? `Loading the whole output (${(tool.output_chars ?? 0).toLocaleString()} chars)…`
            : error
              ? "Could not load the whole output; showing the first part."
              : null}
        </p>
      )}
      <ul>
        <ToolTimelineRow tool={full} />
      </ul>
    </div>
  );
}
