/**
 * Session handoff panel (above the thread).
 *
 * In a handed-off session: a banner naming the origin session and the
 * brief, with a Send report form (the human path to the ONE report;
 * disabled once reported or when the origin is gone). In any session:
 * a Hand off action that starts a new session from a brief, and one
 * card per outgoing handoff — running, or its report once it arrives.
 *
 * Freshness: refetches on `handoff.reported` and on `message.added`
 * for this session (a report lands in the origin as a system message).
 * A failed fetch renders nothing: handoffs are supplementary to the
 * thread, never load-bearing (the SessionUsageBar precedent).
 */
import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { ArrowUpRight, Forward } from "lucide-react";
import { api } from "@/api/client";
import { useWS } from "@/context/WSProvider";
import type { HandoffRecord, HandoffReport, SessionHandoffs } from "@/types";

const STATUSES: HandoffReport["status"][] = ["completed", "partial", "abandoned"];

export function HandoffReportCard({
  record,
  onChanged,
}: {
  record: HandoffRecord;
  onChanged?: () => void;
}) {
  const report = record.report;
  const live = !report && (record.status === "running" || record.status === "queued");
  const cancel = useMutation({
    mutationFn: () => api.cancelHandoff(record.delegation_id),
    onSuccess: () => onChanged?.(),
  });
  return (
    <div
      data-testid={`handoff-report-${record.delegation_id}`}
      className="rounded-md border border-border bg-muted/40 px-3 py-2 text-sm"
    >
      <div className="flex items-center gap-2 text-xs text-muted-foreground">
        <ArrowUpRight size={12} />
        <span className="truncate">Handoff: {record.task}</span>
        {record.target_session_id && (
          <Link
            to={`/chat/${encodeURIComponent(record.target_session_id)}`}
            data-testid={`handoff-open-${record.delegation_id}`}
            className="ml-auto shrink-0 underline hover:text-foreground"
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
            className="shrink-0 underline hover:text-foreground disabled:opacity-50"
          >
            Cancel
          </button>
        )}
        <span
          className={`shrink-0 rounded bg-muted px-1.5 py-0.5 ${
            record.target_session_id ? "" : "ml-auto"
          }`}
        >
          {report ? report.status : record.status}
        </span>
      </div>
      {report && (
        <div className="mt-1.5 space-y-1">
          <p>{report.summary}</p>
          {report.outcomes.length > 0 && (
            <ul className="list-disc pl-5">
              {report.outcomes.map((o) => (
                <li key={o}>{o}</li>
              ))}
            </ul>
          )}
          {report.artifacts.length > 0 && (
            <p className="text-xs text-muted-foreground">
              {report.artifacts.map((a) => `${a.kind}: ${a.ref}`).join(" · ")}
            </p>
          )}
          {report.open_questions.length > 0 && (
            <ul className="list-disc pl-5 text-xs">
              {report.open_questions.map((q) => (
                <li key={q}>{q}</li>
              ))}
            </ul>
          )}
        </div>
      )}
    </div>
  );
}

function SendReportForm({
  delegationId,
  draft,
  onDone,
}: {
  delegationId: string;
  draft: string;
  onDone: () => void;
}) {
  const [status, setStatus] = useState<HandoffReport["status"]>("completed");
  const [summary, setSummary] = useState(draft);
  const send = useMutation({
    mutationFn: () => api.reportHandoff(delegationId, { status, summary: summary.trim() }),
    onSuccess: onDone,
  });
  return (
    <div className="mt-2 space-y-2">
      <select
        value={status}
        onChange={(e) => setStatus(e.target.value as HandoffReport["status"])}
        className="rounded border border-border bg-background px-2 py-1 text-xs"
      >
        {STATUSES.map((s) => (
          <option key={s} value={s}>
            {s}
          </option>
        ))}
      </select>
      <textarea
        data-testid="handoff-report-summary"
        value={summary}
        maxLength={2000}
        onChange={(e) => setSummary(e.target.value)}
        placeholder="What happened (at most 2000 characters)"
        className="block w-full rounded border border-border bg-background px-2 py-1 text-sm"
      />
      <button
        type="button"
        data-testid="handoff-report-submit"
        disabled={!summary.trim() || send.isPending}
        onClick={() => send.mutate()}
        className="rounded bg-primary px-2 py-1 text-xs text-primary-foreground disabled:opacity-50"
      >
        Send
      </button>
      {send.error && (
        <p className="text-xs text-destructive">{String((send.error as Error).message)}</p>
      )}
    </div>
  );
}

function HandOffForm({ sessionId, onDone }: { sessionId: string; onDone: () => void }) {
  const [brief, setBrief] = useState("");
  const [title, setTitle] = useState("");
  const start = useMutation({
    mutationFn: () =>
      api.createHandoff(sessionId, { brief: brief.trim(), title: title.trim() || undefined }),
    onSuccess: onDone,
  });
  return (
    <div className="mt-2 space-y-2">
      <input
        value={title}
        onChange={(e) => setTitle(e.target.value)}
        placeholder="Session title (optional)"
        className="block w-full rounded border border-border bg-background px-2 py-1 text-sm"
      />
      <textarea
        value={brief}
        onChange={(e) => setBrief(e.target.value)}
        placeholder="Brief: everything the new session needs to know"
        className="block w-full rounded border border-border bg-background px-2 py-1 text-sm"
      />
      <button
        type="button"
        disabled={!brief.trim() || start.isPending}
        onClick={() => start.mutate()}
        className="rounded bg-primary px-2 py-1 text-xs text-primary-foreground disabled:opacity-50"
      >
        Start session
      </button>
      {start.error && (
        <p className="text-xs text-destructive">{String((start.error as Error).message)}</p>
      )}
    </div>
  );
}

export function HandoffPanel({ sessionId }: { sessionId: string | null }) {
  const qc = useQueryClient();
  const [reporting, setReporting] = useState(false);
  const [sent, setSent] = useState(false);
  const [handingOff, setHandingOff] = useState(false);
  const { data } = useQuery<SessionHandoffs>({
    queryKey: ["session-handoffs", sessionId],
    queryFn: () => api.getSessionHandoffs(sessionId!),
    enabled: !!sessionId,
    retry: false,
  });
  const refresh = () => void qc.invalidateQueries({ queryKey: ["session-handoffs", sessionId] });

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
    const offAdded = subscribe("message.added", (env) => {
      if (mine(env)) refresh();
    });
    return () => {
      offReported();
      offAdded();
    };
    // refresh closes over qc + sessionId only
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [subscribe, qc, sessionId]);

  useEffect(() => {
    setReporting(false);
    setSent(false);
    setHandingOff(false);
  }, [sessionId]);

  if (!sessionId || !data) return null;
  const incoming = data.incoming;
  // `sent` covers the gap before the refetch shows the stored report.
  const reported = sent || !!incoming?.report;
  const canReport = !!incoming && incoming.origin_exists && !reported && incoming.status === "running";

  return (
    <div className="mx-auto w-full max-w-3xl space-y-2 px-4 pt-2" data-testid="handoff-panel">
      {incoming && (
        <div data-testid="handoff-banner" className="rounded-md border border-border px-3 py-2 text-sm">
          <div className="flex items-center gap-2 text-xs text-muted-foreground">
            <Forward size={12} />
            {incoming.origin_exists ? (
              <span>Handed off from {incoming.origin_name}</span>
            ) : (
              <span>The session that handed this off no longer exists</span>
            )}
            <button
              type="button"
              data-testid="handoff-send-report"
              disabled={!canReport}
              onClick={() => setReporting((v) => !v)}
              className="ml-auto rounded border border-border px-2 py-0.5 disabled:opacity-50"
            >
              {reported ? "Reported" : "Send report"}
            </button>
          </div>
          <p className="mt-1 whitespace-pre-wrap">{incoming.task}</p>
          {reporting && canReport && (
            <SendReportForm
              delegationId={incoming.delegation_id}
              draft={incoming.suggested_summary ?? ""}
              onDone={() => {
                setReporting(false);
                setSent(true);
                refresh();
              }}
            />
          )}
        </div>
      )}
      {data.outgoing.map((record) => (
        <HandoffReportCard key={record.delegation_id} record={record} onChanged={refresh} />
      ))}
      <div>
        <button
          type="button"
          data-testid="handoff-start"
          onClick={() => setHandingOff((v) => !v)}
          className="text-xs text-muted-foreground hover:text-foreground"
        >
          Hand off…
        </button>
        {handingOff && (
          <HandOffForm
            sessionId={sessionId}
            onDone={() => {
              setHandingOff(false);
              refresh();
            }}
          />
        )}
      </div>
    </div>
  );
}
