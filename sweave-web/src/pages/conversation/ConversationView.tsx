/**
 * Read-only view of one specialist conversation (session-tree spec §4).
 *
 * Keyed by the engine session id, never the specialist's name. Content is
 * the engine journal rendered server-side; task markers sit before the
 * block their delegation began. Watch-only on purpose: no composer, no
 * message actions (user ruling 2026-11-22, "exactly for the transparency").
 * Live updates: polls every 4 s while any task is queued or running (plan
 * amendment 2 — the same cadence as the delegation detail view).
 */
import { Fragment } from "react";
import { Link, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { PanelRightOpen } from "lucide-react";
import { usePanelStore } from "@/store/panel";
import { api } from "@/api/client";
import { TranscriptBlockView } from "@/pages/children/detail/sections";
import type { ConversationBlock, ConversationTask, TranscriptBlock } from "@/types";

export const CONVERSATION_POLL_MS = 4000;

const OPENCODE_BANNER = "Full transcript unavailable on OpenCode.";
const MISSING_JOURNAL_BANNER =
  "Full transcript unavailable: the engine journal for this conversation is missing.";

/** The journal's blocks carry `user_message_id` but no `id`/`role`; the
 * shared block view needs both (plan amendment 1). */
function toTranscriptBlock(b: ConversationBlock, i: number): TranscriptBlock {
  return { ...b, id: b.user_message_id || `block-${i}`, role: "prompt" };
}

function isLive(tasks: ConversationTask[] | undefined): boolean {
  return !!tasks?.some((t) => t.status === "queued" || t.status === "running");
}

function TaskMarker({ task }: { task: ConversationTask }) {
  return (
    <div
      data-testid={`task-marker-${task.delegation_id}`}
      className="flex items-center gap-2 border-l-2 border-primary/60 pl-2 text-xs text-muted-foreground"
    >
      <span className="font-semibold uppercase tracking-wide text-[10px]">task</span>
      <Link to={`/delegations/${encodeURIComponent(task.delegation_id)}`} className="truncate text-foreground hover:underline">
        {task.title}
      </Link>
      <span className="text-[10px] uppercase tracking-wide">{task.status}</span>
      {task.placement === "approximate" && (
        <span className="text-[10px] italic">approximate position</span>
      )}
    </div>
  );
}

export function ConversationView({
  sessionId,
  conversationId,
  showPopOut = true,
}: {
  sessionId: string;
  conversationId: string;
  /** False inside the pop-out panel itself. */
  showPopOut?: boolean;
}) {
  const openTab = usePanelStore((p) => p.openTab);
  const { data, isLoading, error } = useQuery({
    queryKey: ["conversation", sessionId, conversationId],
    queryFn: () => api.getConversation(sessionId, conversationId),
    refetchInterval: (q) => (isLive(q.state.data?.tasks) ? CONVERSATION_POLL_MS : false),
  });

  if (isLoading) return <p className="p-4 text-sm text-muted-foreground">Loading…</p>;
  if (error || !data) {
    return <p className="p-4 text-sm text-destructive">Conversation not found.</p>;
  }

  const placed = new Map<number, ConversationTask[]>();
  const unplaced: ConversationTask[] = [];
  for (const t of data.tasks) {
    if (t.block_index == null || t.placement === "unplaced") unplaced.push(t);
    else placed.set(t.block_index, [...(placed.get(t.block_index) ?? []), t]);
  }
  // Markers whose block has not been journaled yet still show, at the end.
  const trailing = [...placed.entries()]
    .filter(([i]) => i >= data.blocks.length)
    .flatMap(([, ts]) => ts);

  const banner = !data.transcript_available
    ? data.harness === "opencode"
      ? OPENCODE_BANNER
      : MISSING_JOURNAL_BANNER
    : null;

  return (
    <div className="flex h-full flex-col gap-3 overflow-auto p-4">
      <header className="flex items-center gap-2">
        <h1 className="text-sm font-semibold">{data.agent}</h1>
        <span className="font-mono text-[10px] text-muted-foreground">{data.conversation_id}</span>
        <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] uppercase tracking-wide text-muted-foreground">
          read-only
        </span>
        {showPopOut && (
          <button
            type="button"
            aria-label={`Pop out ${data.agent}`}
            title="Pop out into the side panel"
            onClick={() =>
              openTab({ kind: "conversation", sessionId, conversationId, label: data.agent })
            }
            className="ml-auto grid h-6 w-6 place-items-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
          >
            <PanelRightOpen size={13} />
          </button>
        )}
      </header>
      {banner && (
        <p data-testid="conversation-banner" className="rounded-md border border-border bg-muted/50 p-2 text-xs text-muted-foreground">
          {banner}
        </p>
      )}
      <div className="space-y-2">
        {data.blocks.map((b, i) => (
          <Fragment key={b.user_message_id || i}>
            {(placed.get(i) ?? []).map((t) => (
              <TaskMarker key={t.delegation_id} task={t} />
            ))}
            <ol data-testid={`conversation-block-${i}`}>
              <TranscriptBlockView block={toTranscriptBlock(b, i)} />
            </ol>
          </Fragment>
        ))}
        {trailing.map((t) => (
          <TaskMarker key={t.delegation_id} task={t} />
        ))}
      </div>
      {unplaced.length > 0 && (
        <section data-testid="unplaced-tasks" className="space-y-1">
          <h2 className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
            Tasks not placed in the transcript
          </h2>
          <div className="space-y-1">
            {unplaced.map((t) => (
              <TaskMarker key={t.delegation_id} task={t} />
            ))}
          </div>
        </section>
      )}
    </div>
  );
}

/** Route wrapper: `/chat/:sessionId/conversations/:conversationId`. */
export function ConversationPage() {
  const { sessionId, conversationId } = useParams();
  if (!sessionId || !conversationId) return null;
  return <ConversationView sessionId={sessionId} conversationId={conversationId} />;
}
