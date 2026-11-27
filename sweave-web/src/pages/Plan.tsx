/**
 * Plan page (TRACKING_PLAN Phase A).
 *
 * Read-only board over the Delegation records: Kanban columns by
 * status and a table of the same records. "Needs attention" (failed
 * first, then needs_attention, deduped — see `plan/board.ts`) is a
 * filter over the board, not a second copy of its cards. No backend
 * change: the page reads the existing ``GET /api/delegations`` shape
 * (same query key as Children, so both surfaces share one cache); a
 * click opens the record on the Children page (`/children/:id`).
 *
 * Layout (UI pass 2026-11-27): columns that hold cards share the width,
 * empty ones shrink to a narrow lane, and below `md` the board scrolls
 * sideways one column at a time (empty ones skipped) instead of
 * stacking five tall lists.
 *
 * Trace ``todo`` parts are deliberately NOT a source here: a
 * full-corpus scan (2026-09-11) found zero across 6,396 traces.
 */
import { useEffect, useMemo, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle } from "lucide-react";
import { api } from "@/api/client";
import { useApp } from "@/context/AppProvider";
import { useWS } from "@/context/WSProvider";
import { KindPill, StatusPill } from "@/pages/children/LiveTree";
import { buildPlanBoard, PLAN_COLUMNS } from "@/pages/plan/board";
import { formatRelativeTime, cn } from "@/utils/cn";
import { errorSummary, taskTitle } from "@/utils/taskText";
import type { Delegation } from "@/types";

type PlanView = "kanban" | "table";

export function PlanPage() {
  const { activeProject } = useApp();
  const { subscribe } = useWS();
  const qc = useQueryClient();
  const [view, setView] = useState<PlanView>("kanban");
  const [attentionOnly, setAttentionOnly] = useState(false);
  const navigate = useNavigate();
  // A record opens on the Children page, which owns the detail view.
  const setOpenId = (id: string) => navigate(`/children/${id}`);

  // Same query key as Children: one cache, both surfaces stay fresh.
  const { data: delegations = [] } = useQuery<Delegation[]>({
    queryKey: ["delegations"],
    queryFn: () => api.listDelegations(),
  });

  // WS pulse: the Children-page pattern (status + escalation events
  // invalidate; rows re-render from changed data only).
  useEffect(() => {
    const off = subscribe("delegation.status_changed", () => {
      void qc.invalidateQueries({ queryKey: ["delegations"] });
    });
    const offEsc = subscribe("specialist.escalated", () => {
      void qc.invalidateQueries({ queryKey: ["delegations"] });
    });
    const offRes = subscribe("specialist.escalation_resolved", () => {
      void qc.invalidateQueries({ queryKey: ["delegations"] });
    });
    return () => {
      off();
      offEsc();
      offRes();
    };
  }, [subscribe, qc]);

  const board = useMemo(() => buildPlanBoard(delegations), [delegations]);
  const columns = useMemo(() => {
    if (!attentionOnly) return board.columns;
    const ids = new Set(board.bugs.map((r) => r.delegation_id));
    return board.columns.map((c) => ({
      ...c,
      items: c.items.filter((r) => ids.has(r.delegation_id)),
    }));
  }, [board, attentionOnly]);

  if (!activeProject) {
    return (
      <div className="p-4 sm:p-6" data-testid="plan-page">
        <p className="text-sm text-muted-foreground">
          Activate a project to see its plan board.
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-4 p-4 sm:p-6" data-testid="plan-page">
      <header className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h1 className="text-xl font-semibold">Plan</h1>
          <p className="text-sm text-muted-foreground">
            Every delegation in this project, by status
            {board.total > board.shown && (
              <span data-testid="plan-cap-note">
                {" · "}showing the newest {board.shown} of {board.total}
              </span>
            )}
          </p>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {board.bugs.length > 0 && (
            <button
              type="button"
              data-testid="plan-attention-filter"
              aria-pressed={attentionOnly}
              onClick={() => setAttentionOnly((v) => !v)}
              className={cn(
                "inline-flex h-8 items-center gap-1.5 rounded-lg border px-3 text-sm transition-colors",
                "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40",
                attentionOnly
                  ? "border-amber-500/60 bg-amber-500/10 text-amber-800 dark:text-amber-200"
                  : "border-border text-muted-foreground hover:text-foreground",
              )}
            >
              <AlertTriangle size={14} className="shrink-0" />
              Needs attention
              <span className="tabular-nums">{board.bugs.length}</span>
            </button>
          )}
          <div className="flex gap-1 rounded-lg border border-border p-1" role="tablist" aria-label="Plan view">
            {(["kanban", "table"] as const).map((v) => (
              <button
                key={v}
                type="button"
                role="tab"
                aria-selected={view === v}
                data-testid={`plan-view-${v}`}
                onClick={() => setView(v)}
                className={cn(
                  "rounded-md px-3 py-0.5 text-sm",
                  view === v
                    ? "bg-primary/10 font-medium text-primary"
                    : "text-muted-foreground hover:text-foreground",
                )}
              >
                {v === "kanban" ? "Board" : "Table"}
              </button>
            ))}
          </div>
        </div>
      </header>

      {board.total === 0 ? (
        <div
          data-testid="plan-empty"
          className="rounded border border-dashed border-border p-4 text-sm text-muted-foreground"
        >
          No delegations yet. Chat the orchestrator or submit a task and
          the board fills in.
        </div>
      ) : view === "kanban" ? (
        <div
          data-testid="plan-kanban"
          className="-mx-4 flex snap-x snap-mandatory gap-3 overflow-x-auto px-4 pb-2 sm:-mx-6 sm:px-6 md:mx-0 md:snap-none md:overflow-visible md:px-0"
        >
          {columns.map((col) => {
            const empty = col.items.length === 0;
            return (
              <section
                key={col.status}
                data-testid={`plan-col-${col.status}`}
                aria-label={`${col.status} (${col.items.length})`}
                className={cn(
                  "snap-start space-y-2 rounded-lg border border-border bg-card/40 p-2",
                  // On a phone an empty column is only a scroll stop.
                  empty
                    ? "hidden md:block md:w-32 md:shrink-0"
                    : "w-[85vw] max-w-sm shrink-0 md:w-auto md:max-w-none md:min-w-0 md:flex-1",
                )}
              >
                <h2 className="flex items-center justify-between px-1">
                  <StatusPill status={col.status} />
                  <span className="text-xs tabular-nums text-muted-foreground">{col.items.length}</span>
                </h2>
                {empty ? (
                  <p className="px-1 py-2 text-xs text-muted-foreground/70">None</p>
                ) : (
                  col.items.map((r) => (
                    <PlanCard key={r.delegation_id} record={r} onOpen={setOpenId} />
                  ))
                )}
              </section>
            );
          })}
        </div>
      ) : (
        <div data-testid="plan-table" className="overflow-x-auto rounded-lg border border-border">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-border text-left text-xs text-muted-foreground">
                <th className="px-3 py-2 font-medium">Status</th>
                <th className="px-3 py-2 font-medium">Agent</th>
                <th className="px-3 py-2 font-medium">Task</th>
                <th className="hidden px-3 py-2 font-medium sm:table-cell">Updated</th>
              </tr>
            </thead>
            <tbody>
              {PLAN_COLUMNS.flatMap((s) =>
                columns
                  .find((c) => c.status === s)!
                  .items.map((r) => (
                    <tr
                      key={r.delegation_id}
                      data-testid={`plan-row-${r.delegation_id}`}
                      onClick={() => setOpenId(r.delegation_id)}
                      className="cursor-pointer border-b border-border last:border-0 hover:bg-muted/50"
                    >
                      <td className="whitespace-nowrap px-3 py-2">
                        <StatusPill status={r.status} />
                      </td>
                      <td className="whitespace-nowrap px-3 py-2">
                        <span className="inline-flex items-center gap-1.5">
                          <KindPill kind={r.kind} />
                          <span className="text-xs">{r.agent}</span>
                        </span>
                      </td>
                      <td className="min-w-[16rem] px-3 py-2 text-muted-foreground" title={r.task}>
                        {taskTitle(r.task, 110)}
                      </td>
                      <td className="hidden whitespace-nowrap px-3 py-2 text-xs text-muted-foreground sm:table-cell">
                        {formatRelativeTime(r.updated_at)}
                      </td>
                    </tr>
                  )),
              )}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

function PlanCard({
  record: r,
  onOpen,
}: {
  record: Delegation;
  onOpen: (id: string) => void;
}) {
  const error = r.status === "failed" && r.error ? errorSummary(r.error, 120) : null;
  return (
    <button
      type="button"
      data-testid={`plan-card-${r.delegation_id}`}
      onClick={() => onOpen(r.delegation_id)}
      className="w-full space-y-1.5 rounded-md border border-border bg-card p-2.5 text-left transition-colors hover:bg-muted/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40"
    >
      <div className="flex items-center gap-1.5 text-[11px] text-muted-foreground">
        <KindPill kind={r.kind} />
        <span className="truncate font-medium text-foreground/80">{r.agent}</span>
        <span className="ml-auto shrink-0 tabular-nums">{formatRelativeTime(r.updated_at)}</span>
      </div>
      <p className="line-clamp-3 text-xs leading-snug">{taskTitle(r.task, 160)}</p>
      {error && (
        <p className="flex items-start gap-1 text-[11px] leading-snug text-muted-foreground">
          <AlertTriangle size={12} className="mt-px shrink-0 text-amber-600 dark:text-amber-400" />
          <span className="line-clamp-2 break-words">{error}</span>
        </p>
      )}
      {r.needs_attention && r.status !== "failed" && (
        <p className="flex items-center gap-1 text-[11px] text-amber-700 dark:text-amber-300">
          <AlertTriangle size={12} className="shrink-0" />
          Needs attention
        </p>
      )}
    </button>
  );
}
