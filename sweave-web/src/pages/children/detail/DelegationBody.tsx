/**
 * One delegation, in full (Children redesign 2026-11-27).
 *
 * Container-agnostic: the Children page shows it in its right pane (or
 * full screen on a phone), and `DetailView` wraps it in a modal for the
 * chat surface. No portal, no global key handlers here.
 *
 * Header: what was asked (the brief's first line), status, agent, model,
 * run time and cost, plus the actions the record allows (mark done,
 * answer). Tabs:
 *   Outcome  — the open question, the error, the verdict, the result,
 *              the review request, fix rounds and sub-delegations
 *   Activity — every tool call (ActivityList) and the reasoning
 *   Brief    — the task as written and the prompt as sent
 *   Usage    — tokens, cost, time, the status history and identifiers
 *
 * Live: the record and the detail refetch every 4s while the record is
 * queued/running, and on the three standing WS events.
 */
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { AlertTriangle, ArrowLeft, Check, CornerLeftUp, X } from "lucide-react";
import { api } from "@/api/client";
import { useApp } from "@/context/AppProvider";
import { useWS } from "@/context/WSProvider";
import { Markdown } from "@/components/thread/markdown/Markdown";
import { TurnQuestions } from "@/components/thread/TurnQuestions";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { fmtTok, fmtUsd, fmtDuration } from "@/pages/stats/primitives";
import { cn, formatDate, formatRelativeTime } from "@/utils/cn";
import { errorSummary, taskTitle } from "@/utils/taskText";
import type { Delegation, DelegationDetail, ToolTimelineEntry } from "@/types";
import { KindPill, StatusPill } from "../LiveTree";
import { ActivityList } from "./ActivityList";
import { FrozenStateNotice } from "./sections";
import { isLiveStatus, runSeconds } from "./format";

export type BodyTab = "outcome" | "activity" | "brief" | "usage";

const LIVE_POLL_MS = 4000;

export function DelegationBody({
  delegationId,
  initialTab = "outcome",
  onBack,
  onClose,
}: {
  delegationId: string;
  initialTab?: BodyTab;
  /** Phone layout: a back arrow to the list. */
  onBack?: () => void;
  /** Modal layout: a close button. */
  onClose?: () => void;
}) {
  const [tab, setTab] = useState<BodyTab>(initialTab);
  useEffect(() => setTab(initialTab), [delegationId, initialTab]);

  const record = useQuery<Delegation>({
    queryKey: ["delegation", delegationId],
    queryFn: () => api.getDelegation(delegationId),
    refetchInterval: (q) => (isLiveStatus(q.state.data?.status) ? LIVE_POLL_MS : false),
  });
  const detail = useQuery<DelegationDetail>({
    queryKey: ["delegation-detail", delegationId],
    queryFn: () => api.getDelegationDetail(delegationId),
    refetchInterval: () => (isLiveStatus(record.data?.status) ? LIVE_POLL_MS : false),
  });

  let subscribe: ((event: string, handler: () => void) => () => void) | null = null;
  try {
    subscribe = useWS().subscribe;
  } catch {
    subscribe = null; // the dev lab renders without a WSProvider
  }
  const { refetch: refetchRecord } = record;
  const { refetch: refetchDetail } = detail;
  useEffect(() => {
    if (!subscribe) return;
    const again = () => {
      void refetchRecord();
      void refetchDetail();
    };
    const offs = [
      subscribe("delegation.status_changed", again),
      subscribe("specialist.escalated", again),
      subscribe("specialist.escalation_resolved", again),
    ];
    return () => offs.forEach((off) => off());
  }, [subscribe, refetchRecord, refetchDetail]);

  const d = record.data;
  const tools = toolsOf(detail.data);

  return (
    <article data-testid="delegation-body" className="flex h-full min-h-0 flex-col">
      <header className="shrink-0 space-y-2 border-b border-border px-4 py-3 sm:px-5">
        <div className="flex items-start gap-2">
          {onBack && (
            <button
              type="button"
              onClick={onBack}
              aria-label="Back to the list"
              data-testid="detail-back"
              // From lg the Children page shows the list beside the record.
              className="-ml-1 mt-0.5 rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground lg:hidden"
            >
              <ArrowLeft size={16} />
            </button>
          )}
          <h2
            className="line-clamp-2 min-w-0 flex-1 text-base font-semibold leading-snug"
            data-testid="detail-title"
            title={d ? taskTitle(d.task, 2000) : undefined}
          >
            {d ? taskTitle(d.task, 200) || "(no task text)" : record.isError ? "Delegation not found" : "Loading…"}
          </h2>
          {onClose && (
            <button
              type="button"
              onClick={onClose}
              aria-label="Close"
              data-testid="detail-close"
              className="rounded p-1 text-muted-foreground hover:bg-muted hover:text-foreground"
            >
              <X size={16} />
            </button>
          )}
        </div>
        {d && <HeaderFacts d={d} detail={detail.data} />}
        {d && <Actions d={d} onAnswer={() => setTab("outcome")} />}
      </header>

      {record.isError && (
        <p className="p-5 text-sm text-muted-foreground">
          No delegation with id <code className="font-mono">{delegationId}</code>. It may have been archived.
        </p>
      )}

      {d && (
        <Tabs
          value={tab}
          onValueChange={(v) => setTab(v as BodyTab)}
          activationMode="manual"
          className="flex min-h-0 flex-1 flex-col"
        >
          <div className="shrink-0 overflow-x-auto px-4 pt-3 sm:px-5">
            <TabsList>
              <TabsTrigger data-testid="tab-outcome" value="outcome">Outcome</TabsTrigger>
              <TabsTrigger data-testid="tab-activity" value="activity">
                Activity{tools.length > 0 && <span className="ml-1 tabular-nums text-muted-foreground">{tools.length}</span>}
              </TabsTrigger>
              <TabsTrigger data-testid="tab-brief" value="brief">Brief</TabsTrigger>
              <TabsTrigger data-testid="tab-usage" value="usage">Usage</TabsTrigger>
            </TabsList>
          </div>
          <div className="min-h-0 flex-1 overflow-y-auto px-4 py-4 sm:px-5">
            {detail.isLoading && tab !== "outcome" && tab !== "brief" && (
              <p className="text-sm text-muted-foreground">Loading…</p>
            )}
            {detail.error && (
              <p className="mb-3 text-sm text-muted-foreground">
                Could not load the run's detail: {(detail.error as Error).message}
              </p>
            )}
            <TabsContent value="outcome" data-testid="tabcontent-outcome" className="mt-0">
              <OutcomeTab d={d} detail={detail.data} />
            </TabsContent>
            <TabsContent value="activity" data-testid="tabcontent-activity" className="mt-0 space-y-4">
              {detail.data && (
                <>
                  <ReasoningSection detail={detail.data} />
                  <ActivityList delegationId={delegationId} tools={tools} />
                </>
              )}
            </TabsContent>
            <TabsContent value="brief" data-testid="tabcontent-brief" className="mt-0">
              <BriefTab d={d} detail={detail.data} />
            </TabsContent>
            <TabsContent value="usage" data-testid="tabcontent-usage" className="mt-0">
              {detail.data && <UsageTab d={d} detail={detail.data} />}
            </TabsContent>
          </div>
        </Tabs>
      )}
    </article>
  );
}

/** The trace's timeline when it has calls (it is per delegation and
 * carries timings and errors), else the journal's transcript tools. */
function toolsOf(detail: DelegationDetail | undefined): ToolTimelineEntry[] {
  if (!detail) return [];
  if (detail.tool_timeline.length > 0) return detail.tool_timeline;
  return (detail.transcript ?? []).flatMap((b) => b.tools ?? []);
}

function HeaderFacts({ d, detail }: { d: Delegation; detail?: DelegationDetail }) {
  const secs = runSeconds(d);
  const cost = detail?.price?.estimated_cost;
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground">
      <StatusPill status={d.status} />
      <span className="inline-flex items-center gap-1.5">
        <KindPill kind={d.kind} />
        <span className="font-medium text-foreground/90">{d.agent}</span>
      </span>
      {d.model && <span className="font-mono">{d.model}</span>}
      {secs !== null && (
        <span title={isLiveStatus(d.status) ? "running for" : "ran for"} className="tabular-nums">
          {fmtDuration(secs)}
        </span>
      )}
      {typeof cost === "number" && cost > 0 && <span className="tabular-nums">{fmtUsd(cost)}</span>}
      <span title={formatDate(d.created_at)}>{formatRelativeTime(d.created_at)}</span>
    </div>
  );
}

function Actions({ d, onAnswer }: { d: Delegation; onAnswer: () => void }) {
  const qc = useQueryClient();
  const { pushNotification } = useApp();
  const promote = useMutation({
    mutationFn: () => api.promoteDelegation(d.delegation_id),
    onSuccess: () => {
      pushNotification("success", "Marked done");
      void qc.invalidateQueries({ queryKey: ["delegations"] });
      void qc.invalidateQueries({ queryKey: ["delegation", d.delegation_id] });
    },
    onError: (err) => pushNotification("error", `Could not mark done: ${(err as Error).message}`),
  });
  const pending = d.escalation?.status === "pending" && d.escalation.audience === "human";
  if (d.status !== "review" && !pending && !d.parent_task_id) return null;
  return (
    <div className="flex flex-wrap items-center gap-2">
      {pending && (
        <button
          type="button"
          onClick={onAnswer}
          data-testid="detail-answer"
          className="inline-flex h-8 items-center gap-1.5 rounded-md bg-primary px-3 text-sm font-medium text-primary-foreground hover:bg-primary/90"
        >
          <AlertTriangle size={14} /> Answer the question
        </button>
      )}
      {d.status === "review" && (
        <button
          type="button"
          onClick={() => promote.mutate()}
          disabled={promote.isPending}
          data-testid={`promote-${d.delegation_id}`}
          className={cn(
            "inline-flex h-8 items-center gap-1.5 rounded-md px-3 text-sm font-medium disabled:opacity-50",
            pending
              ? "border border-border hover:bg-muted"
              : "bg-primary text-primary-foreground hover:bg-primary/90",
          )}
        >
          <Check size={14} /> {promote.isPending ? "Marking done…" : "Mark done"}
        </button>
      )}
      {d.parent_task_id && (
        <Link
          to={`/children/${d.parent_task_id}`}
          className="inline-flex h-8 items-center gap-1.5 rounded-md px-2 text-sm text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          <CornerLeftUp size={14} /> Parent
        </Link>
      )}
    </div>
  );
}

function Section({ title, children, testId }: { title: string; children: React.ReactNode; testId?: string }) {
  return (
    <section data-testid={testId} className="space-y-1.5">
      <h3 className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">{title}</h3>
      {children}
    </section>
  );
}

function OutcomeTab({ d, detail }: { d: Delegation; detail?: DelegationDetail }) {
  const qc = useQueryClient();
  const list = qc.getQueryData<Delegation[]>(["delegations"]) ?? [];
  const subs = list.filter((r) => r.parent_task_id === d.delegation_id);
  const esc = d.escalation;
  const lastText = [...(detail?.transcript ?? [])].reverse().find((b) => b.text)?.text ?? "";
  const result = d.output || lastText;
  return (
    <div className="space-y-5">
      {esc && esc.status === "pending" && (
        <Section title={esc.kind === "permission" ? "Permission requested" : "Open question"} testId="outcome-question">
          {esc.audience === "human" && esc.kind !== "escalation" ? (
            <TurnQuestions delegationId={d.delegation_id} />
          ) : (
            <p className="whitespace-pre-wrap rounded-md border border-amber-500/40 bg-amber-500/5 p-3 text-sm">
              {esc.question}
              <span className="mt-1 block text-xs text-muted-foreground">
                Escalated to the {esc.audience === "orchestrator" ? "orchestrator" : "user"}.
              </span>
            </p>
          )}
        </Section>
      )}
      {esc && esc.status !== "pending" && <ResolvedQuestion delegationId={d.delegation_id} question={esc.question} />}

      {d.status === "failed" && d.error && (
        <Section title="Error" testId="outcome-error">
          <div className="rounded-md border border-amber-500/40 bg-amber-500/5 p-3">
            <p className="text-sm font-medium">{errorSummary(d.error, 300)}</p>
            {d.error.length > 300 && (
              <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px] text-muted-foreground">
                {d.error}
              </pre>
            )}
          </div>
        </Section>
      )}

      {d.verdict && (
        <Section title="Review verdict" testId="outcome-verdict">
          <div className="rounded-md border border-border p-3 text-sm">
            <p className="font-medium capitalize">
              {d.verdict.decision.replace(/_/g, " ")}
              {d.verdict.reviewer && <span className="font-normal text-muted-foreground"> · {d.verdict.reviewer}</span>}
            </p>
            {d.verdict.comments && <Markdown source={d.verdict.comments} className="mt-1 text-sm" />}
          </div>
        </Section>
      )}

      <Section title="Result" testId="outcome-result">
        {result ? (
          <div className="rounded-md border border-border p-3">
            <Markdown source={result} className="text-sm" />
          </div>
        ) : isLiveStatus(d.status) ? (
          <FrozenStateNotice />
        ) : (
          <p className="text-sm text-muted-foreground">No result text was recorded.</p>
        )}
      </Section>

      {d.review_request && (
        <Section title="Review requested" testId="outcome-review">
          <div className="space-y-1 text-sm text-muted-foreground">
            {d.base_commit && (
              <p>
                Since commit <code className="font-mono text-xs text-foreground">{d.base_commit.slice(0, 10)}</code>
              </p>
            )}
            {d.review_bundle?.path && (
              <p>
                Diff: <code className="font-mono text-xs text-foreground">{d.review_bundle.path}</code>
                {typeof d.review_bundle.bytes === "number" && ` (${d.review_bundle.bytes.toLocaleString()} bytes)`}
              </p>
            )}
          </div>
        </Section>
      )}

      {(detail?.fix_rounds?.length ?? 0) > 0 && (
        <Section title="Fix rounds">
          <ul className="space-y-1">
            {detail!.fix_rounds!.map((f) => (
              <li key={f.delegation_id}>
                <ChildLink id={f.delegation_id} label={`Round ${f.fix_round} · ${f.agent}`} status={f.status} />
              </li>
            ))}
          </ul>
        </Section>
      )}

      {subs.length > 0 && (
        <Section title={`Delegated (${subs.length})`} testId="outcome-subs">
          <ul className="space-y-1">
            {subs.map((s) => (
              <li key={s.delegation_id}>
                <ChildLink id={s.delegation_id} label={`${s.agent} · ${taskTitle(s.task, 90)}`} status={s.status} />
              </li>
            ))}
          </ul>
        </Section>
      )}
    </div>
  );
}

function ChildLink({ id, label, status }: { id: string; label: string; status: Delegation["status"] }) {
  return (
    <Link
      to={`/children/${id}`}
      className="flex items-center gap-2 rounded-md border border-border px-3 py-2 text-sm hover:bg-muted/50"
    >
      <StatusPill status={status} />
      <span className="min-w-0 flex-1 truncate">{label}</span>
    </Link>
  );
}

function ResolvedQuestion({ delegationId, question }: { delegationId: string; question: string }) {
  const { data } = useQuery({
    queryKey: ["escalation", delegationId],
    queryFn: () => api.getEscalation(delegationId),
  });
  return (
    <Section title={`Question (${data?.status ?? "resolved"})`} testId="outcome-question-resolved">
      <div className="space-y-1 rounded-md border border-border p-3 text-sm">
        <p className="whitespace-pre-wrap">{data?.question ?? question}</p>
        {data && (
          <p className="text-muted-foreground">
            {data.status === "answered" ? <>Answer: {data.response}</> : data.status === "skipped" ? "Skipped: the agent used its judgment." : "Timed out."}
          </p>
        )}
      </div>
    </Section>
  );
}

function ReasoningSection({ detail }: { detail: DelegationDetail }) {
  const blocks = (detail.transcript ?? []).filter((b) => b.reasoning);
  if (blocks.length === 0) return null;
  return (
    <details className="rounded-lg border border-border/60 p-3" data-testid="activity-reasoning">
      <summary className="cursor-pointer text-xs font-semibold uppercase tracking-wide text-muted-foreground">
        Reasoning
      </summary>
      <div className="mt-2 space-y-2">
        {blocks.map((b, i) => (
          <p key={b.user_message_id || i} className="whitespace-pre-wrap text-xs leading-relaxed text-muted-foreground">
            {b.reasoning}
          </p>
        ))}
      </div>
    </details>
  );
}

function BriefTab({ d, detail }: { d: Delegation; detail?: DelegationDetail }) {
  const sent = (detail?.transcript ?? []).filter((b) => b.prompt);
  return (
    <div className="space-y-5">
      <Section title="Task as written" testId="brief-task">
        <div className="rounded-md border border-border p-3">
          <Markdown source={d.task || "(empty)"} className="text-sm" />
        </div>
      </Section>
      {sent.length > 0 && (
        <Section title="Prompt as sent" testId="brief-sent">
          {detail?.transcript_scoped === false && (
            <p className="text-xs text-muted-foreground">
              This run's turn is not marked in its trace, so these are every turn of its engine session.
            </p>
          )}
          {sent.map((b, i) => (
            <details key={b.user_message_id || i} className="rounded-md border border-border p-3">
              <summary className="cursor-pointer text-xs text-muted-foreground">
                Turn {i + 1} · {(b.prompt ?? "").length.toLocaleString()} chars
              </summary>
              <pre className="mt-2 max-h-96 overflow-auto whitespace-pre-wrap break-words font-mono text-[11px]">
                {b.prompt}
              </pre>
            </details>
          ))}
        </Section>
      )}
    </div>
  );
}

function UsageTab({ d, detail }: { d: Delegation; detail: DelegationDetail }) {
  const actual = detail.estimate_vs_actual?.actual;
  const tok = actual?.tokens ?? detail.tokens;
  const secs = actual?.seconds ?? runSeconds(d);
  const cost = detail.price?.estimated_cost;
  const facts: Array<[string, string]> = [];
  if (tok) {
    facts.push(["Input", fmtTok(tok.input)], ["Output", fmtTok(tok.output)]);
    if (tok.reasoning) facts.push(["Reasoning", fmtTok(tok.reasoning)]);
    facts.push(["Cache read", fmtTok(tok.cache_read)]);
    if (tok.context_input) facts.push(["Peak context", fmtTok(tok.context_input)]);
  }
  if (typeof cost === "number") facts.push(["Cost", cost > 0 ? fmtUsd(cost) : detail.price?.free ? "Free" : "$0"]);
  if (secs !== null && secs !== undefined) facts.push(["Time", fmtDuration(secs)]);
  const ids: Array<[string, string | null | undefined]> = [
    ["Delegation", d.delegation_id],
    ["Task", d.task_id],
    ["Engine session", detail.engine_session_id ?? d.engine_session_id],
    ["Parent session", d.parent_session_id],
    ["Model", d.model],
    ["Branch", d.branch],
    ["Worktree", d.worktree_path],
    ["Pull request", d.pr_url],
  ];
  return (
    <div className="space-y-5">
      {facts.length > 0 && (
        <dl data-testid="usage-facts" className="grid grid-cols-2 gap-2 sm:grid-cols-3">
          {facts.map(([k, v]) => (
            <div key={k} className="rounded-md border border-border px-3 py-2">
              <dt className="text-[11px] uppercase tracking-wide text-muted-foreground">{k}</dt>
              <dd className="text-sm font-semibold tabular-nums">{v}</dd>
            </div>
          ))}
        </dl>
      )}
      {detail.status_timeline.length > 0 && (
        <Section title="Status history" testId="usage-status">
          <ol className="space-y-1">
            {detail.status_timeline.map((c, i) => (
              <li key={`${c.status}-${i}`} className="flex items-center gap-2 text-xs">
                <span className="h-1.5 w-1.5 shrink-0 rounded-full bg-muted-foreground" />
                <span className="font-mono">{c.status}</span>
                {c.source && <span className="text-muted-foreground">{c.source}</span>}
                {c.ts && <span className="ml-auto tabular-nums text-muted-foreground">{c.ts.replace("T", " ").slice(0, 19)}</span>}
              </li>
            ))}
          </ol>
        </Section>
      )}
      <Section title="Identifiers">
        <dl className="space-y-1 text-xs">
          {ids
            .filter(([, v]) => v)
            .map(([k, v]) => (
              <div key={k} className="flex gap-3">
                <dt className="w-28 shrink-0 text-muted-foreground">{k}</dt>
                <dd className="min-w-0 break-all font-mono">{v}</dd>
              </div>
            ))}
        </dl>
      </Section>
    </div>
  );
}
