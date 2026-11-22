/**
 * Session handoff UI: a handoff gives a separate piece of work to a new
 * session, which runs on its own and reports back here once.
 *
 * Two parts. `HandoffStartButton` sits in the session bar, so a session
 * with no handoffs carries no extra strip. `HandoffPanel` (above the
 * thread) appears only when there is something to show: a banner when
 * this session was itself handed off, and one card per handoff it
 * started. The thread does not render system rows, so these cards are
 * the only place a person sees a report: they start open.
 *
 * Copy describes what each state means rather than the stored enum:
 * `running` only means "no report yet", `queued` means "waiting for your
 * approval", and Cancel stops tracking the other session, not its work.
 *
 * Freshness: refetches on `handoff.reported`, `delegation.status_changed`
 * (an approved request starts running) and `message.added` for this
 * session. A failed fetch renders nothing: handoffs are supplementary to
 * the thread, never load-bearing (the SessionUsageBar precedent).
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ArrowUpRight, ChevronDown, CornerDownRight, Forward, Loader2, Unlink } from "lucide-react";
import { ConfirmDeleteDialog } from "@/components/ConfirmDeleteDialog";
import { api } from "@/api/client";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { useWS } from "@/context/WSProvider";
import type { HandoffRecord, HandoffReport, SessionHandoffs } from "@/types";
import { cn } from "@/utils/cn";

const SUMMARY_LIMIT = 2000;

const REPORT_CHOICES: { value: HandoffReport["status"]; label: string }[] = [
  { value: "completed", label: "Finished" },
  { value: "partial", label: "Partly done" },
  { value: "abandoned", label: "Couldn't finish" },
];

/**
 * Reasons the service writes when it closes a handoff (HandoffService
 * `abandon`). They arrive as the report summary and read as log lines.
 */
const CLOSED_REASONS: Record<string, { label: string; note: string }> = {
  "cancelled by user": {
    label: "Cancelled",
    note: "You stopped waiting for this report.",
  },
  "declined by human": {
    label: "Declined",
    note: "This request was declined, so no session was started.",
  },
  "skipped by human": {
    label: "Skipped",
    note: "This request was skipped, so no session was started.",
  },
  "target session deleted": {
    label: "Session deleted",
    note: "The session doing this work was deleted before it reported.",
  },
};

/** The service's reason when it closed this handoff, not the session's own report. */
function closedReason(record: HandoffRecord) {
  if (record.status !== "failed" || !record.report) return null;
  return CLOSED_REASONS[record.report.summary] ?? null;
}

/** Whether the other session can still be opened. */
function targetAvailable(record: HandoffRecord): boolean {
  return (
    !!record.target_session_id &&
    record.target_exists !== false &&
    record.report?.summary !== "target session deleted"
  );
}

/** The cancelled note depends on whether a session was ever started. */
function closedNote(record: HandoffRecord, note: string): string {
  if (record.report?.summary !== "cancelled by user") return note;
  if (!record.target_session_id) return "You cancelled this request, so no session was started.";
  if (!targetAvailable(record)) return `${note} The other session has since been deleted.`;
  return `${note} The other session may still be running; open it to stop it.`;
}

function statusBadge(record: HandoffRecord): { label: string; variant: BadgeProps["variant"] } {
  const closed = closedReason(record);
  if (closed) return { label: closed.label, variant: "muted" };
  switch (record.report?.status) {
    case "completed":
      return { label: "Finished", variant: "success" };
    case "partial":
      return { label: "Partly done", variant: "warning" };
    case "abandoned":
      return { label: "Couldn't finish", variant: "warning" };
  }
  if (record.status === "queued") return { label: "Needs your approval", variant: "warning" };
  if (record.status === "running") return { label: "No report yet", variant: "secondary" };
  return { label: record.status, variant: "muted" };
}

/** Server contract lines ("rejected: …") and transport errors, for people. */
function friendlyError(error: unknown): string {
  const detail = (error as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
  const text = typeof detail === "string" && detail ? detail : (error as Error).message;
  if (text.includes("depth limit")) {
    return "This session is already a hand-off of a hand-off, so it can't hand off again.";
  }
  if (text.includes("already reported")) {
    return "This hand-off already has a report or was closed, so this one wasn't sent.";
  }
  if (text.includes("not running")) return "This hand-off is closed, so it can't take a report.";
  return text.replace(/^rejected:\s*/, "");
}

function ReportSection({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <h4 className="mb-0.5 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
        {title}
      </h4>
      {children}
    </div>
  );
}

export function HandoffReportCard({
  record,
  onChanged,
}: {
  record: HandoffRecord;
  onChanged?: () => void;
}) {
  const report = record.report;
  const queued = !report && record.status === "queued";
  const live = !report && (record.status === "running" || queued);
  const closed = closedReason(record);
  const badge = statusBadge(record);
  const canOpen = targetAvailable(record);
  const cancel = useMutation({
    mutationFn: () => api.cancelHandoff(record.delegation_id),
    onSuccess: () => onChanged?.(),
  });
  return (
    <div
      data-testid={`handoff-report-${record.delegation_id}`}
      className="rounded-lg border border-border/60 bg-card/60 px-3 py-2 text-xs"
    >
      <div className="flex items-center gap-2">
        <ArrowUpRight size={13} className="shrink-0 text-muted-foreground" aria-hidden />
        <span className="min-w-0 flex-1 truncate font-medium" title={record.task}>
          {record.task}
        </span>
        <Badge variant={badge.variant} className="shrink-0 px-2 py-px text-[10px]">
          {badge.label}
        </Badge>
      </div>
      {queued && (
        <p className="mt-1.5 text-muted-foreground">
          The assistant asked to start this in a new session. To approve or decline, expand the
          item marked "needs input" under its message in this session.
        </p>
      )}
      {live && !queued && (
        <p className="mt-1.5 text-muted-foreground">
          Handed to a separate session, which reports back here when it finishes. If nothing
          arrives, open it to see how it is going.
        </p>
      )}
      {closed && <p className="mt-1.5 text-muted-foreground">{closedNote(record, closed.note)}</p>}
      {report && !closed && (
        <div className="mt-2 space-y-2 border-t border-border/50 pt-2">
          <p className="whitespace-pre-wrap text-sm">{report.summary}</p>
          {report.outcomes.length > 0 && (
            <ReportSection title="Results">
              <ul className="list-disc space-y-0.5 pl-4">
                {report.outcomes.map((o) => (
                  <li key={o}>{o}</li>
                ))}
              </ul>
            </ReportSection>
          )}
          {report.open_questions.length > 0 && (
            <ReportSection title="Open questions">
              <ul className="list-disc space-y-0.5 pl-4">
                {report.open_questions.map((q) => (
                  <li key={q}>{q}</li>
                ))}
              </ul>
            </ReportSection>
          )}
          {report.artifacts.length > 0 && (
            <ReportSection title="Produced">
              <ul className="space-y-0.5 text-muted-foreground">
                {report.artifacts.map((a) => (
                  <li key={`${a.kind}:${a.ref}`}>
                    {a.kind}: <span className="font-mono">{a.ref}</span>
                  </li>
                ))}
              </ul>
            </ReportSection>
          )}
          {!record.report_seen_at && (
            <p className="text-[11px] text-muted-foreground">
              The assistant in this session sees this report with your next message.
            </p>
          )}
        </div>
      )}
      {(canOpen || live) && (
        <div className="mt-1.5 flex items-center gap-3 text-[11px] font-medium text-muted-foreground">
          {canOpen && (
            <Link
              to={`/chat/${encodeURIComponent(record.target_session_id!)}`}
              data-testid={`handoff-open-${record.delegation_id}`}
              className="underline-offset-2 hover:text-foreground hover:underline"
            >
              Open session
            </Link>
          )}
          {live && (
            <button
              type="button"
              data-testid={`handoff-cancel-${record.delegation_id}`}
              disabled={cancel.isPending}
              onClick={() => cancel.mutate()}
              title={
                queued
                  ? "Drop this request without starting a session"
                  : "Stop waiting for a report. The other session keeps running; open it to stop it."
              }
              className="underline-offset-2 hover:text-foreground hover:underline disabled:opacity-50"
            >
              {queued ? "Cancel request" : "Stop waiting"}
            </button>
          )}
        </div>
      )}
      {cancel.error && (
        <p className="mt-1 text-[11px] text-destructive">{friendlyError(cancel.error)}</p>
      )}
    </div>
  );
}

function SendReportDialog({
  open,
  onOpenChange,
  delegationId,
  originName,
  draft,
  onDone,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  delegationId: string;
  originName: string | null;
  draft: string;
  onDone: () => void;
}) {
  const [status, setStatus] = useState<HandoffReport["status"]>("completed");
  const [summary, setSummary] = useState(draft);
  const [edited, setEdited] = useState(false);
  const send = useMutation({
    mutationFn: () => api.reportHandoff(delegationId, { status, summary: summary.trim() }),
    onSuccess: onDone,
  });
  // Each opening starts clean and takes the latest reply as the draft, but
  // never replaces what was typed, even after a failed send.
  useEffect(() => {
    if (!open) return;
    send.reset();
    if (!edited) setSummary(draft);
    // Only on opening: a refetch must not touch an open form.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open]);
  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Report back{originName ? ` to ${originName}` : ""}</DialogTitle>
          <DialogDescription>
            The assistant normally sends this itself when it finishes. Send it yourself if it
            hasn't. A hand-off takes one report, so this can't be changed afterwards.
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-4 py-1">
          <div className="space-y-1.5">
            <Label id="handoff-report-status-label">How did it go?</Label>
            <div
              role="radiogroup"
              aria-labelledby="handoff-report-status-label"
              className="flex flex-wrap gap-1.5"
            >
              {REPORT_CHOICES.map((choice) => (
                <button
                  key={choice.value}
                  type="button"
                  role="radio"
                  aria-checked={status === choice.value}
                  onClick={() => setStatus(choice.value)}
                  className={cn(
                    "rounded-full border px-3 py-1 text-xs font-medium transition-colors",
                    status === choice.value
                      ? "border-primary bg-primary/10 text-primary"
                      : "border-border text-muted-foreground hover:text-foreground",
                  )}
                >
                  {choice.label}
                </button>
              ))}
            </div>
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="handoff-report-summary">What happened?</Label>
            <Textarea
              id="handoff-report-summary"
              data-testid="handoff-report-summary"
              value={summary}
              maxLength={SUMMARY_LIMIT}
              rows={7}
              onChange={(e) => {
                setSummary(e.target.value);
                setEdited(true);
              }}
              placeholder="What was done, and anything still open"
            />
            <p className="text-right text-[11px] tabular-nums text-muted-foreground">
              {summary.length}/{SUMMARY_LIMIT}
            </p>
            {draft && (
              <p className="text-[11px] text-muted-foreground">
                Started from this session's latest reply. Edit it as needed.
              </p>
            )}
          </div>
          {send.error && <p className="text-xs text-destructive">{friendlyError(send.error)}</p>}
        </div>
        <DialogFooter>
          <Button
            type="button"
            data-testid="handoff-report-submit"
            disabled={!summary.trim() || send.isPending}
            onClick={() => send.mutate()}
          >
            {send.isPending && <Loader2 size={14} className="animate-spin" />}
            Send report
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

/** Starts a new session from a brief. Lives in the session bar. */
export function HandoffStartButton({ sessionId }: { sessionId: string }) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [brief, setBrief] = useState("");
  const [title, setTitle] = useState("");
  const start = useMutation({
    mutationFn: () =>
      api.createHandoff(sessionId, { brief: brief.trim(), title: title.trim() || undefined }),
    onSuccess: () => {
      setOpen(false);
      setBrief("");
      setTitle("");
      void qc.invalidateQueries({ queryKey: ["session-handoffs", sessionId] });
    },
  });
  return (
    <>
      <button
        type="button"
        data-testid="handoff-start"
        onClick={() => setOpen(true)}
        title="Give a separate piece of work to a new session. It runs on its own and reports back here."
        className="ml-auto flex shrink-0 items-center gap-1 rounded-full border border-border/60 bg-muted/40 px-2.5 py-1 text-[11px] text-muted-foreground transition-colors hover:text-foreground"
      >
        <Forward size={12} aria-hidden />
        Hand off
      </button>
      <Dialog open={open} onOpenChange={setOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>Hand off to a new session</DialogTitle>
            <DialogDescription>
              A new session starts on this work right away and uses your model allowance. You stay
              here, and it sends one report back to this session when it is done.
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-1">
            <div className="space-y-1.5">
              <Label htmlFor="handoff-brief">What should it do?</Label>
              <Textarea
                id="handoff-brief"
                data-testid="handoff-brief"
                value={brief}
                rows={7}
                onChange={(e) => setBrief(e.target.value)}
                placeholder="Describe the task, relevant files and what done looks like"
              />
              <p className="text-[11px] text-muted-foreground">
                It can't see this conversation, so include everything it needs.
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="handoff-title">Session name (optional)</Label>
              <Input
                id="handoff-title"
                data-testid="handoff-title"
                value={title}
                onChange={(e) => setTitle(e.target.value)}
              />
            </div>
            {start.error && <p className="text-xs text-destructive">{friendlyError(start.error)}</p>}
          </div>
          <DialogFooter>
            <Button
              type="button"
              data-testid="handoff-submit"
              disabled={!brief.trim() || start.isPending}
              onClick={() => start.mutate()}
            >
              {start.isPending && <Loader2 size={14} className="animate-spin" />}
              Start session
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </>
  );
}

export function HandoffPanel({ sessionId }: { sessionId: string | null }) {
  const qc = useQueryClient();
  const [reporting, setReporting] = useState(false);
  const [sent, setSent] = useState(false);
  const [collapsed, setCollapsed] = useState(false);
  const [confirmDetach, setConfirmDetach] = useState(false);
  const { data } = useQuery<SessionHandoffs>({
    queryKey: ["session-handoffs", sessionId],
    queryFn: () => api.getSessionHandoffs(sessionId!),
    enabled: !!sessionId,
    retry: false,
  });
  const refresh = () => void qc.invalidateQueries({ queryKey: ["session-handoffs", sessionId] });
  // Detach: user-only, one-way, quiet (session-tree spec §6).
  const detach = useMutation({
    mutationFn: (delegationId: string) => api.detachHandoff(delegationId),
    onSuccess: () => {
      setConfirmDetach(false);
      refresh();
      void qc.invalidateQueries({ queryKey: ["sessions"] });
    },
    // The dialog closes either way; the refusal shows in the banner.
    onError: () => {
      setConfirmDetach(false);
      refresh();
    },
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
    const mine = (env: { data?: unknown }) =>
      (env?.data as { session_id?: unknown } | undefined)?.session_id === sessionId;
    const offReported = subscribe("handoff.reported", () => refresh());
    const offStatus = subscribe("delegation.status_changed", () => refresh());
    const offAdded = subscribe("message.added", (env) => {
      if (mine(env)) refresh();
    });
    return () => {
      offReported();
      offStatus();
      offAdded();
    };
    // refresh closes over qc + sessionId only
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [subscribe, qc, sessionId]);

  useEffect(() => {
    setReporting(false);
    setSent(false);
    setCollapsed(false);
    setConfirmDetach(false);
  }, [sessionId]);

  if (!sessionId || !data) return null;
  const incoming = data.incoming;
  const outgoing = data.outgoing;
  if (!incoming && outgoing.length === 0) return null;
  // `sent` covers the gap before the refetch shows the stored report.
  const reported = sent || !!incoming?.report;
  const detached = !!incoming?.detached_at;
  const canReport =
    !!incoming && incoming.origin_exists && !reported && !detached && incoming.status === "running";
  // A link can be cut while it is live or after a report; a closed one is gone already.
  const canDetach = !!incoming && !detached && incoming.status !== "failed" && incoming.status !== "queued";
  // A record the origin closed carries a report nobody in this session sent.
  const closedByOrigin = !sent && !!incoming && incoming.status === "failed";
  const waiting = outgoing.filter((r) => !r.report).length;

  return (
    <div
      data-testid="handoff-panel"
      className="max-h-72 shrink-0 overflow-y-auto border-b border-border/60 bg-background/80 scrollbar-thin"
    >
      <div className="mx-auto w-full max-w-3xl space-y-2 px-4 py-2">
        {incoming && (
          <div data-testid="handoff-banner" className="rounded-lg border border-border/60 bg-muted/20 text-xs">
            <div className="flex items-center gap-2 border-b border-border/50 bg-muted/40 px-3 py-1.5">
              <CornerDownRight size={13} className="shrink-0 text-muted-foreground" aria-hidden />
              {incoming.origin_exists ? (
                <span className="min-w-0 flex-1 truncate">
                  Handed off from{" "}
                  {incoming.origin_session_id ? (
                    <Link
                      to={`/chat/${encodeURIComponent(incoming.origin_session_id)}`}
                      className="font-medium underline-offset-2 hover:underline"
                    >
                      {incoming.origin_name}
                    </Link>
                  ) : (
                    <span className="font-medium">{incoming.origin_name}</span>
                  )}
                </span>
              ) : (
                <span className="min-w-0 flex-1 text-muted-foreground">
                  The session that started this no longer exists, so there is nowhere to report to.
                  You can keep working here.
                </span>
              )}
              <button
                type="button"
                data-testid="handoff-send-report"
                disabled={!canReport}
                onClick={() => setReporting(true)}
                title={
                  canReport
                    ? "Send this session's one report back to the session that started it"
                    : undefined
                }
                className="shrink-0 rounded-full border border-border/60 bg-background px-2.5 py-0.5 text-[11px] font-medium transition-colors enabled:hover:bg-muted disabled:text-muted-foreground disabled:opacity-70"
              >
                {detached
                  ? "Detached"
                  : closedByOrigin
                    ? "Hand-off closed"
                    : reported
                      ? "Report sent"
                      : "Report back"}
              </button>
              {canDetach && (
                <button
                  type="button"
                  onClick={() => {
                    detach.reset();
                    setConfirmDetach(true);
                  }}
                  title="Stop reporting to the session that started this"
                  className="inline-flex shrink-0 items-center gap-1 rounded-full border border-border/60 bg-background px-2.5 py-0.5 text-[11px] font-medium transition-colors hover:bg-muted"
                >
                  <Unlink size={11} aria-hidden />
                  Detach
                </button>
              )}
            </div>
            {detached && (
              <p data-testid="handoff-detached" className="border-b border-border/50 px-3 py-1.5 text-muted-foreground">
                {`Detached from ${incoming.origin_name ?? "its origin"} at ${new Date(incoming.detached_at as string).toLocaleString()}.`}
              </p>
            )}
            {detach.isError && (
              <p
                data-testid="handoff-detach-error"
                role="alert"
                className="border-b border-border/50 px-3 py-1.5 text-destructive"
              >
                {`Couldn't detach: ${friendlyError(detach.error)}`}
              </p>
            )}
            <ConfirmDeleteDialog
              open={confirmDetach}
              title="Detach this session?"
              body={`It will stop reporting to ${incoming.origin_name ?? "its origin"}. This can't be undone.`}
              confirmLabel="Detach"
              pending={detach.isPending}
              onOpenChange={setConfirmDetach}
              onConfirm={() => detach.mutate(incoming.delegation_id)}
              testId="confirm-detach-handoff-dialog"
            />
            <p className="max-h-24 overflow-y-auto whitespace-pre-wrap px-3 py-2 scrollbar-thin">
              {incoming.task}
            </p>
            {/* Stays up if the hand-off closes mid-edit, so typed text isn't lost. */}
            {(canReport || reporting) && (
              <SendReportDialog
                key={incoming.delegation_id}
                open={reporting}
                onOpenChange={setReporting}
                delegationId={incoming.delegation_id}
                originName={incoming.origin_name}
                // A failed turn's latest "reply" is its error line, not a summary.
                draft={
                  incoming.suggested_summary?.startsWith("[chat error")
                    ? ""
                    : (incoming.suggested_summary ?? "")
                }
                onDone={() => {
                  setReporting(false);
                  setSent(true);
                  refresh();
                }}
              />
            )}
          </div>
        )}
        {outgoing.length > 0 && (
          <div className="space-y-1.5">
            <button
              type="button"
              data-testid="handoff-outgoing-toggle"
              aria-expanded={!collapsed}
              onClick={() => setCollapsed((v) => !v)}
              className="flex items-center gap-1.5 text-[11px] font-medium text-muted-foreground transition-colors hover:text-foreground"
            >
              <ChevronDown
                size={13}
                className={cn("transition-transform", collapsed && "-rotate-90")}
                aria-hidden
              />
              Handed off from this session ({outgoing.length})
              {waiting > 0 && <span className="font-normal">· {waiting} waiting</span>}
            </button>
            {!collapsed &&
              outgoing.map((record) => (
                <HandoffReportCard key={record.delegation_id} record={record} onChanged={refresh} />
              ))}
          </div>
        )}
      </div>
    </div>
  );
}
