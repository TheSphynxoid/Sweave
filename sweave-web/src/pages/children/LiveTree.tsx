/**
 * The Children list (redesign 2026-11-27; the tree since M1.9 Step 3).
 *
 * Top to bottom:
 *   * Filters: scope (this project / all projects), status, text search.
 *   * "Needs you": records with an open question for the user, or a
 *     finished review waiting to be marked done. Each says why, from the
 *     list row itself (the list route carries an escalation summary, so
 *     there is no per-row request; there used to be four per row).
 *   * The tree: delegations nested under the one that started them, as
 *     two-line rows (who and how it is going / what was asked). With
 *     "All projects" the tree is grouped per project, the active one
 *     first. A filter that hides a parent promotes its children to roots.
 *
 * Clicking a row selects it (the page puts the record in the URL); the
 * selected row is highlighted.
 */
import { useMemo, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, Check, ChevronDown, ChevronRight, Search } from "lucide-react";
import { api } from "@/api/client";
import { useApp } from "@/context/AppProvider";
import { buildDelegationTree, groupDelegationTree, type TreeNode } from "./tree";
import { cn, formatDate, formatRelativeTime } from "@/utils/cn";
import { errorSummary, taskTitle } from "@/utils/taskText";
import { fmtDuration } from "@/pages/stats/primitives";
import { isLiveStatus, runSeconds } from "./detail/format";
import type { Delegation, DelegationStatus } from "@/types";

const STATUS_CLASS: Record<DelegationStatus, string> = {
  queued: "bg-muted text-muted-foreground",
  running: "bg-amber-500/15 text-amber-700 dark:text-amber-300",
  review: "bg-blue-500/15 text-blue-700 dark:text-blue-300",
  done: "bg-emerald-500/15 text-emerald-700 dark:text-emerald-300",
  // M1.13 step 2 (ruling 2026-09-10): failed children render calm
  // amber, not red; the error itself is in the detail.
  failed: "bg-amber-500/15 text-amber-700 dark:text-amber-300",
};

const STATUS_LABEL: Record<DelegationStatus, string> = {
  queued: "Queued",
  running: "Running",
  review: "Review",
  done: "Done",
  failed: "Failed",
};

export type StatusFilter = "all" | "active" | "review" | "failed" | "done";

const STATUS_FILTERS: Array<{ key: StatusFilter; label: string; match: (s: DelegationStatus) => boolean }> = [
  { key: "all", label: "All", match: () => true },
  { key: "active", label: "Active", match: (s) => s === "running" || s === "queued" },
  { key: "review", label: "Review", match: (s) => s === "review" },
  { key: "failed", label: "Failed", match: (s) => s === "failed" },
  { key: "done", label: "Done", match: (s) => s === "done" },
];

/** Why a record needs the user, or null. */
export function attentionReason(r: Delegation): string | null {
  const esc = r.escalation;
  if (esc && esc.status === "pending" && esc.audience === "human") {
    return esc.kind === "permission" ? "Asks permission" : "Asks a question";
  }
  if (r.status === "review" && r.needs_attention) return "Waiting for you to mark it done";
  return null;
}

export interface LiveTreeProps {
  delegations: Delegation[];
  onOpen: (delegationId: string) => void;
  /** The active project's name; scope "this project" filters to it. */
  activeProjectName?: string | null;
  selectedId?: string | null;
}

export function LiveTree({ delegations, onOpen, activeProjectName = null, selectedId = null }: LiveTreeProps) {
  const [allProjects, setAllProjects] = useState(false);
  const [status, setStatus] = useState<StatusFilter>("all");
  const [query, setQuery] = useState("");

  const scoped = useMemo(
    () =>
      allProjects || !activeProjectName
        ? delegations
        : delegations.filter((r) => r.project_name === activeProjectName),
    [delegations, allProjects, activeProjectName],
  );
  const counts = useMemo(() => {
    const c: Record<StatusFilter, number> = { all: 0, active: 0, review: 0, failed: 0, done: 0 };
    for (const r of scoped) for (const f of STATUS_FILTERS) if (f.match(r.status)) c[f.key] += 1;
    return c;
  }, [scoped]);
  const filtered = useMemo(() => {
    const f = STATUS_FILTERS.find((x) => x.key === status)!;
    const q = query.trim().toLowerCase();
    return scoped.filter(
      (r) =>
        f.match(r.status) &&
        (!q || r.task.toLowerCase().includes(q) || r.agent.toLowerCase().includes(q) || r.delegation_id.startsWith(q)),
    );
  }, [scoped, status, query]);
  const attention = useMemo(() => scoped.filter((r) => attentionReason(r) !== null), [scoped]);

  if (delegations.length === 0) {
    return (
      <div data-testid="live-tree-empty" className="rounded border border-dashed border-border p-4 text-sm text-muted-foreground">
        No delegations yet. Chat the orchestrator or submit a task and they appear here.
      </div>
    );
  }

  return (
    <div className="space-y-3">
      <div className="space-y-2">
        <div className="flex items-center gap-2">
          <label className="relative min-w-0 flex-1">
            <Search size={14} className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-muted-foreground" />
            <span className="sr-only">Search delegations</span>
            <input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search task or agent"
              data-testid="children-search"
              className="h-8 w-full rounded-md border border-border bg-background pl-8 pr-2 text-sm placeholder:text-muted-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40"
            />
          </label>
          {activeProjectName && (
            <div className="flex shrink-0 rounded-md border border-border p-0.5 text-xs" role="group" aria-label="Scope">
              {[false, true].map((all) => (
                <button
                  key={String(all)}
                  type="button"
                  aria-pressed={allProjects === all}
                  data-testid={`children-scope-${all ? "all" : "project"}`}
                  onClick={() => setAllProjects(all)}
                  className={cn(
                    "rounded px-2 py-1",
                    allProjects === all ? "bg-muted font-medium text-foreground" : "text-muted-foreground hover:text-foreground",
                  )}
                >
                  {all ? "All projects" : "This project"}
                </button>
              ))}
            </div>
          )}
        </div>
        <div className="flex flex-wrap gap-1" role="group" aria-label="Status">
          {STATUS_FILTERS.map((f) => (
            <button
              key={f.key}
              type="button"
              aria-pressed={status === f.key}
              data-testid={`children-status-${f.key}`}
              onClick={() => setStatus(f.key)}
              disabled={f.key !== "all" && counts[f.key] === 0}
              className={cn(
                "inline-flex h-7 items-center gap-1 rounded-full border px-2.5 text-xs transition-colors disabled:opacity-40",
                status === f.key ? "border-primary/50 bg-primary/10 text-foreground" : "border-border text-muted-foreground hover:text-foreground",
              )}
            >
              {f.label} <span className="tabular-nums text-muted-foreground">{counts[f.key]}</span>
            </button>
          ))}
        </div>
      </div>

      {attention.length > 0 && (
        <section data-testid="escalation-lane" aria-label="Needs you" className="rounded-lg border border-amber-500/40 bg-amber-500/5">
          <h3 className="flex items-center gap-1.5 px-3 pb-1 pt-2 text-xs font-semibold uppercase tracking-wide text-amber-700 dark:text-amber-300">
            <AlertTriangle size={13} /> Needs you · {attention.length}
          </h3>
          <ul className="pb-1">
            {attention.map((r) => (
              <AttentionRow key={r.delegation_id} r={r} selected={r.delegation_id === selectedId} onOpen={onOpen} />
            ))}
          </ul>
        </section>
      )}

      {filtered.length === 0 ? (
        <p className="px-1 py-6 text-center text-sm text-muted-foreground" data-testid="live-tree-none">
          Nothing matches these filters.
        </p>
      ) : allProjects ? (
        <div data-testid="live-tree" className="space-y-3">
          {groupDelegationTree(filtered, activeProjectName).map((g) => (
            <ProjectGroupNode
              key={g.project || "__ghost__"}
              label={g.project || "Unknown project"}
              testKey={g.project || "unknown"}
              count={g.count}
              defaultOpen={g.project !== ""}
              active={g.project === activeProjectName}
            >
              <TreeRows nodes={g.nodes} onOpen={onOpen} selectedId={selectedId} />
            </ProjectGroupNode>
          ))}
        </div>
      ) : (
        <div data-testid="live-tree" className="rounded-lg border border-border">
          <TreeRows nodes={buildDelegationTree(filtered)} onOpen={onOpen} selectedId={selectedId} />
        </div>
      )}
    </div>
  );
}

function ProjectGroupNode({
  label,
  testKey,
  count,
  defaultOpen,
  active,
  children,
}: {
  label: string;
  testKey: string;
  count: number;
  defaultOpen: boolean;
  active: boolean;
  children: React.ReactNode;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <section data-testid={`project-group-${testKey}`} className="overflow-hidden rounded-lg border border-border">
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-expanded={open}
        data-testid={`group-toggle-${testKey}`}
        className="flex w-full items-center gap-2 bg-muted/40 px-3 py-2 text-left text-sm hover:bg-muted/60"
      >
        {open ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
        <span data-testid={`group-name-${testKey}`} className="truncate font-medium">{label}</span>
        {active && <span className="text-[10px] uppercase tracking-wide text-muted-foreground">active</span>}
        <span data-testid={`group-count-${testKey}`} className="ml-auto text-xs tabular-nums text-muted-foreground">
          {count}
        </span>
      </button>
      {open && children}
    </section>
  );
}

function TreeRows({
  nodes,
  onOpen,
  selectedId,
}: {
  nodes: TreeNode[];
  onOpen: (id: string) => void;
  selectedId: string | null;
}) {
  return (
    <ul className="divide-y divide-border/60">
      {nodes.map((n) => (
        <TreeRow key={n.record.delegation_id} node={n} onOpen={onOpen} selectedId={selectedId} />
      ))}
    </ul>
  );
}

function TreeRow({ node, onOpen, selectedId }: { node: TreeNode; onOpen: (id: string) => void; selectedId: string | null }) {
  const [expanded, setExpanded] = useState(true);
  const r = node.record;
  const id = r.delegation_id;
  const hasChildren = node.children.length > 0;
  const selected = id === selectedId;
  const indent = Math.min(node.depth, 6) * 14;
  return (
    <li data-testid={`tree-row-${id}`} data-depth={node.depth}>
      <div
        className={cn(
          "relative flex items-start gap-1 py-2 pr-3 transition-colors",
          selected ? "bg-primary/10" : "hover:bg-muted/50",
        )}
        style={{ paddingLeft: `${indent + 6}px` }}
      >
        {selected && <span className="absolute inset-y-0 left-0 w-0.5 bg-primary" />}
        {node.depth > 0 && (
          <span aria-hidden className="absolute inset-y-0 border-l border-border" style={{ left: `${indent - 4}px` }} />
        )}
        {hasChildren ? (
          <button
            type="button"
            onClick={() => setExpanded(!expanded)}
            aria-label={expanded ? "Collapse" : "Expand"}
            data-testid={`tree-toggle-${id}`}
            className="mt-0.5 rounded p-0.5 text-muted-foreground hover:text-foreground"
          >
            {expanded ? <ChevronDown size={14} /> : <ChevronRight size={14} />}
          </button>
        ) : (
          <span className="inline-block w-[18px] shrink-0" />
        )}
        <button
          type="button"
          onClick={() => onOpen(id)}
          aria-current={selected ? "true" : undefined}
          data-testid={`tree-row-open-${id}`}
          className="min-w-0 flex-1 space-y-0.5 text-left focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40"
        >
          <span className="flex items-center gap-2 text-xs">
            <StatusPill status={r.status} />
            <span className="truncate font-medium text-foreground">{r.agent}</span>
            <KindPill kind={r.kind} />
            {attentionReason(r) && <AlertTriangle size={12} className="shrink-0 text-amber-600 dark:text-amber-400" aria-label="needs you" />}
            <RowTime r={r} id={id} />
          </span>
          <span className="block truncate text-sm text-muted-foreground">{taskTitle(r.task, 160) || "(empty)"}</span>
          {/* M1.13 step 2 (ruling 2026-09-10): a failed child shows a
              short note of its real error on the row. */}
          {r.status === "failed" && r.error && (
            <span
              data-testid={`row-error-${id}`}
              title={r.error}
              className="block truncate text-xs text-amber-700 dark:text-amber-300"
            >
              {errorSummary(r.error, 120)}
            </span>
          )}
        </button>
      </div>
      {hasChildren && expanded && (
        <ul className="divide-y divide-border/60 border-t border-border/60">
          {node.children.map((c) => (
            <TreeRow key={c.record.delegation_id} node={c} onOpen={onOpen} selectedId={selectedId} />
          ))}
        </ul>
      )}
    </li>
  );
}

function RowTime({ r, id }: { r: Delegation; id: string }) {
  const live = isLiveStatus(r.status);
  const secs = live ? runSeconds(r) : null;
  return (
    <span
      data-testid={`tree-row-time-${id}`}
      className="ml-auto shrink-0 tabular-nums text-muted-foreground"
      title={`Started ${formatDate(r.created_at)}`}
    >
      {secs !== null ? fmtDuration(secs) : formatRelativeTime(r.created_at)}
    </span>
  );
}

function AttentionRow({ r, selected, onOpen }: { r: Delegation; selected: boolean; onOpen: (id: string) => void }) {
  const esc = r.escalation;
  const asks = esc && esc.status === "pending" && esc.audience === "human";
  return (
    <li
      data-testid={`escalation-row-${r.delegation_id}`}
      className={cn("flex items-start gap-2 px-3 py-2", selected && "bg-amber-500/10")}
    >
      <button type="button" onClick={() => onOpen(r.delegation_id)} className="min-w-0 flex-1 space-y-0.5 text-left">
        <span className="flex items-center gap-2 text-xs">
          <span className="font-medium">{r.agent}</span>
          <span className="text-amber-700 dark:text-amber-300">{attentionReason(r)}</span>
        </span>
        <span className="block truncate text-sm text-muted-foreground">
          {asks ? <span data-testid="escalation-preview">{esc!.question}</span> : taskTitle(r.task, 140)}
        </span>
      </button>
      {asks ? (
        <button
          type="button"
          onClick={() => onOpen(r.delegation_id)}
          data-testid={`answer-toggle-${r.delegation_id}`}
          className="mt-0.5 inline-flex h-7 shrink-0 items-center rounded-md bg-primary px-2.5 text-xs font-medium text-primary-foreground hover:bg-primary/90"
        >
          Answer
        </button>
      ) : r.status === "review" ? (
        <PromoteButton delegationId={r.delegation_id} />
      ) : null}
    </li>
  );
}

/** Shared with the Plan board: one pill convention across the funnel surfaces. */
export function KindPill({ kind }: { kind: Delegation["kind"] }) {
  const label = kind === "chat" ? "CHAT" : "TASK";
  return (
    <span
      data-testid={`kind-badge-${label}`}
      className={cn(
        "shrink-0 rounded px-1.5 py-px text-[9px] font-semibold uppercase tracking-wide",
        kind === "chat" ? "bg-blue-500/15 text-blue-700 dark:text-blue-300" : "bg-muted text-muted-foreground",
      )}
    >
      {label}
    </span>
  );
}

/** Shared with the Plan board (calm-amber failed per the M1.13 taxonomy). */
export function StatusPill({ status }: { status: DelegationStatus }) {
  return (
    <span
      data-testid={`status-pill-${status}`}
      className={cn("shrink-0 rounded px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide", STATUS_CLASS[status])}
    >
      {STATUS_LABEL[status]}
    </span>
  );
}

function PromoteButton({ delegationId }: { delegationId: string }) {
  const qc = useQueryClient();
  const { pushNotification } = useApp();
  const m = useMutation({
    mutationFn: () => api.promoteDelegation(delegationId),
    onSuccess: () => {
      pushNotification("success", "Marked done");
      void qc.invalidateQueries({ queryKey: ["delegations"] });
      void qc.invalidateQueries({ queryKey: ["delegation", delegationId] });
    },
    onError: (err) => pushNotification("error", `Could not mark done: ${(err as Error).message}`),
  });
  return (
    <button
      type="button"
      onClick={() => m.mutate()}
      disabled={m.isPending}
      data-testid={`promote-${delegationId}`}
      className="mt-0.5 inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-border px-2.5 text-xs font-medium hover:bg-muted disabled:opacity-50"
    >
      <Check size={12} /> {m.isPending ? "Marking…" : "Mark done"}
    </button>
  );
}
