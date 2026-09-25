/**
 * Sweave chat runtime hook (R4.2 step 1).
 *
 * Bridges assistant-ui's `useExternalStoreRuntime` to our backend
 * contract. Our `SweaveThreadState` (see `./runtime`) is the source
 * of truth; `projectThread` is the projection assistant-ui renders.
 * WS events mutate the state in place; the backend stays
 * authoritative (`Session.messages`).
 *
 * State flow per user turn:
 *   1. `onNew` (composer submit) -> optimistic user append + POST
 *      `/api/sessions/{id}/messages`. Turns are serial: while a turn
 *      is in flight (`turn !== "idle"`), `isSendDisabled` blocks send.
 *   2. WS `message.added` (user)   -> reconcile the optimistic copy.
 *   3. WS `delegation.status_changed` (running) -> turn running.
 *   4. WS `chat.thinking` × N      -> append to the bubble's Thinking block.
 *   4b. WS `chat.tool` × N         -> upsert the bubble's tool rows.
 *   5. WS `chat.delta` × N        -> append to the streaming bubble.
 *   6. WS `message.added` (assistant) -> finalize + turn idle.
 */
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import {
  useExternalStoreRuntime,
  type AppendMessage,
} from "@assistant-ui/react";
import { api } from "@/api/client";
import { useWS } from "@/context/WSProvider";
import type { SessionMessage, SessionMode, TurnSnapshot } from "@/types";
import axios from "axios";
import {
  applyDelta,
  applyMessageAdded,
  applyRerun,
  applyStatusChanged,
  applySubmit,
  applyThinking,
  applyTool,
  applyTurnSnapshot,
  dropOptimistic,
  initialThreadState,
  mergeHistory,
  projectThread,
  stateFromHistory,
  type SweaveThreadState,
} from "./runtime";

/** Extract the concatenated text of an assistant-ui append message. */
export function extractAppendText(message: AppendMessage): string {
  return message.content
    .filter((p): p is { type: "text"; text: string } => p.type === "text")
    .map((p) => p.text)
    .join("");
}

function newOperationId(): string {
  return `chat-op-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

/**
 * Pull the ACTIVE-turn snapshot out of a turn-send error, when the
 * error IS the double-send guard (HTTP 409 whose body carries the
 * snapshot). Everything else (network, 500, 404) yields ``null`` --
 * callers fall through to the legacy silent-catch path.
 */
export function turnSnapshotFromSendError(err: unknown): TurnSnapshot | null {
  if (!axios.isAxiosError(err)) return null;
  const status = err.response?.status;
  const data = err.response?.data as { detail?: { turn?: TurnSnapshot } } | undefined;
  const turn = data?.detail?.turn;
  if (status !== 409 || !turn) return null;
  return turn;
}

/**
 * Read the server's session-revision conflict out of a command error.
 *
 * The server rejects a command whose ``expected_revision`` is stale
 * with 409 + ``{"error": "revision_conflict", "expected", "current"}``
 * (distinct from the 409 + snapshot double-send guard). Callers use it
 * to refetch authoritative state instead of asserting a local outcome.
 */
export function revisionConflictFrom(
  err: unknown,
): { expected: number; current: number } | null {
  if (!axios.isAxiosError(err)) return null;
  if (err.response?.status !== 409) return null;
  const detail = (err.response?.data as { detail?: Record<string, unknown> } | undefined)
    ?.detail;
  if (!detail || detail.error !== "revision_conflict") return null;
  const expected = typeof detail.expected === "number" ? detail.expected : null;
  const current = typeof detail.current === "number" ? detail.current : null;
  if (expected === null || current === null) return null;
  return { expected, current };
}

export function useSweaveChatRuntime(sessionId: string | null) {
  // The connection state doubles as the refresh/reconnect recovery
  // trigger: every transition to "open" (page load after the socket
  // comes up, or a reconnect) re-eyes the server's active-turn
  // snapshot for the current session (2026-09-10 recovery contract).
  const { state: wsState, subscribe } = useWS();
  const [state, setState] = useState<SweaveThreadState>(initialThreadState);
  const [draftMode, setDraftMode] = useState<SessionMode>("orchestrate");
  // One-shot user-facing note about a command the server rejected as
  // out-of-order (stale revision). Rendered above the composer.
  const [notice, setNotice] = useState<string | null>(null);
  const qc = useQueryClient();
  // Which session the local state belongs to. A session switch
  // replaces (never merges): merging would leak the old session's
  // in-flight bubble into the new thread.
  const stateSessionRef = useRef<string | null>(null);

  // History load: on session switch, replace the state with the REST
  // history (authoritative).
  const { data: sessionDetail } = useQuery({
    queryKey: ["session", sessionId],
    queryFn: () => (sessionId ? api.getSession(sessionId) : Promise.resolve(null)),
    enabled: !!sessionId,
  });

  useEffect(() => {
    if (sessionDetail) {
      // Guard against a stale query for the previous session (key
      // change refetches async): only fold history that belongs to
      // the active session, and merge so a mid-turn refetch never
      // wipes the optimistic/streaming entries.
      if (sessionDetail.id !== sessionId) return;
      if (stateSessionRef.current !== sessionId) {
        stateSessionRef.current = sessionId;
        setState(stateFromHistory(sessionDetail.messages));
        return;
      }
      const messages = sessionDetail.messages;
      setState((prev) =>
        prev.entries.length === 0 && prev.turn === "idle"
          ? stateFromHistory(messages)
          : mergeHistory(prev, messages),
      );
    } else if (sessionId === null) {
      stateSessionRef.current = null;
      setState(initialThreadState());
    }
  }, [sessionDetail, sessionId]);

  useEffect(() => {
    if (sessionDetail?.mode) {
      setDraftMode(sessionDetail.mode);
    }
  }, [sessionDetail?.id, sessionDetail?.mode]);

  // Active-turn recovery (2026-09-10 contract): on page load (the
  // first socket "open" after mount), on session activation, and on
  // every WS reconnect, ask the server whether a turn is still
  // running for this session. If so, restore the waiting/streaming
  // indicator + the accumulated partial text; the turn's completion
  // event via WS (authoritative `message.added`) clears it. In-memory
  // only: after a server restart the answer is always "no active
  // turn" and nothing is expressed. applyTurnSnapshot is defensive
  // against the live state already streaming for the same delegation.
  useEffect(() => {
    if (!sessionId || wsState !== "open" || !sessionDetail) return;
    if (sessionDetail.id !== sessionId) return;
    let cancelled = false;
    api.getActiveTurn(sessionId).then((snapshot) => {
      if (cancelled || !snapshot) return;
      // Stale-session guard: the snapshot must belong to the session
      // still active in this hook.
      if (snapshot.session_id !== sessionId) return;
      setState((s) => applyTurnSnapshot(s, snapshot));
    });
    return () => {
      cancelled = true;
    };
  }, [sessionId, wsState, sessionDetail]);

  // History staleness (2026-09-17): the ["session", id] query is
  // never invalidated elsewhere (no invalidate targets it anywhere
  // in the app), so without this a remount within the 5-min
  // staleTime rebuilds from pre-turn messages — the just-sent
  // user text vanishes until refresh. message.added (both roles)
  // invalidates; mergeHistory keeps the in-flight bubble across
  // the refetch by design.
  const touchSessionHistory = useCallback(() => {
    if (!sessionId) return;
    void qc.invalidateQueries({ queryKey: ["session", sessionId] });
  }, [qc, sessionId]);

  /**
   * Stale-revision recovery (Step 1 ruling): a command the server
   * rejected as out-of-order never ran, so every optimistic thing this
   * client drew about it is a lie. Drop it, refetch the authoritative
   * session, and say so once. Never auto-retry: resending user text or
   * replaying an undo on our own initiative could duplicate work or
   * destroy a branch.
   */
  const recoverStaleRevision = useCallback(
    async (conflict: { expected: number; current: number }) => {
      setNotice(
        `This session changed elsewhere (revision ${conflict.expected} -> ` +
          `${conflict.current}). Showing the server's state; resend to continue.`,
      );
      if (!sessionId) return;
      const detail = await qc
        .fetchQuery({
          queryKey: ["session", sessionId],
          queryFn: () => api.getSession(sessionId),
        })
        .catch(() => null);
      if (!detail || detail.id !== sessionId) return;
      setState((prev) => dropOptimistic(prev, detail.messages));
    },
    [qc, sessionId],
  );

  // WS subscriptions, scoped to the active session. `sessionId` is in
  // the dep list but the closures read the current value directly.
  useEffect(() => {
    if (!sessionId) return;
    const offDelta = subscribe("chat.delta", (env) => {
      const data = env.data as Record<string, unknown>;
      if (data.session_id !== sessionId) return;
      if (typeof data.delegation_id !== "string" || typeof data.text !== "string") return;
      const round = typeof data.round === "number" && data.round >= 0 ? Math.floor(data.round) : 0;
      setState((s) => applyDelta(s, data.delegation_id as string, data.text as string, round));
    });
    const offThinking = subscribe("chat.thinking", (env) => {
      const data = env.data as Record<string, unknown>;
      if (data.session_id !== sessionId) return;
      if (typeof data.delegation_id !== "string" || typeof data.text !== "string") return;
      const round = typeof data.round === "number" && data.round >= 0 ? Math.floor(data.round) : 0;
      setState((s) => applyThinking(s, data.delegation_id as string, data.text as string, round));
    });
    const offTool = subscribe("chat.tool", (env) => {
      const data = env.data as Record<string, unknown>;
      if (data.session_id !== sessionId) return;
      if (typeof data.delegation_id !== "string") return;
      if (!data.tool || typeof data.tool !== "object") return;
      const round = typeof data.round === "number" && data.round >= 0 ? Math.floor(data.round) : 0;
      setState((s) => applyTool(s, data.delegation_id as string, data.tool, round));
    });
    const offAdded = subscribe("message.added", (env) => {
      const data = env.data as Record<string, unknown>;
      if (data.session_id !== sessionId) return;
      const message = data.message as SessionMessage | undefined;
      if (!message) return;
      setState((s) => applyMessageAdded(s, message));
      touchSessionHistory();
    });
    const offStatus = subscribe("delegation.status_changed", (env) => {
      const data = env.data as Record<string, unknown>;
      if (data.session_id !== sessionId && data.session_id !== undefined) return;
      const delegationId = data.delegation_id;
      const status = data.status;
      if (typeof delegationId !== "string" || typeof status !== "string") return;
      setState((s) => applyStatusChanged(s, delegationId, status));
    });
    return () => {
      offDelta();
      offThinking();
      offTool();
      offAdded();
      offStatus();
    };
  }, [sessionId, subscribe, touchSessionHistory]);

  // Projection -> assistant-ui runtime.
  const messages = useMemo(() => projectThread(state), [state]);

  const rerun = useCallback(
    async (messageId: string, content?: string) => {
      if (!sessionId) return;
      // Optimistic supersede first (referential check: applyRerun
      // returns the same object when the target is missing, and we
      // must not POST a turn the thread doesn't show).
      let applied = false;
      setState((s) => {
        const next = applyRerun(s, messageId, content);
        applied = next !== s;
        return next;
      });
      if (!applied) return;
      const operationFields = {
        operation_id: newOperationId(),
        ...(sessionDetail?.revision !== undefined
          ? { expected_revision: sessionDetail.revision }
          : {}),
      };
      try {
        await api.rerunTurn(
          sessionId,
          content === undefined
            ? { from_message_id: messageId, ...operationFields }
            : { from_message_id: messageId, content, mode: draftMode, ...operationFields },
        );
      } catch (err: unknown) {
        // Stale revision (out-of-order command): the server refused it,
        // so undo the optimistic supersede and show what it believes.
        const conflict = revisionConflictFrom(err);
        if (conflict) {
          await recoverStaleRevision(conflict);
          return;
        }
        // Double-send guard (409 + snapshot): a turn was already
        // running for this session -- adopt the snapshot instead of
        // erroring. Other failures: the backend persists an error
        // assistant message; the WS `message.added` surfaces it.
        const snapshot = turnSnapshotFromSendError(err);
        if (snapshot && snapshot.session_id === sessionId) {
          setState((s) => applyTurnSnapshot(s, snapshot));
        }
      }
    },
    [sessionId, draftMode, sessionDetail?.revision, recoverStaleRevision],
  );

  const undo = useCallback(
    async (messageId: string) => {
      if (!sessionId) return;
      let result;
      try {
        result = await api.undoTurn(sessionId, {
          message_id: messageId,
          operation_id: newOperationId(),
          ...(sessionDetail?.revision !== undefined
            ? { expected_revision: sessionDetail.revision }
            : {}),
        });
      } catch (err: unknown) {
        // Nothing was staged server-side: refetch the authoritative
        // staged state rather than leaving a phantom rollback in the UI.
        const conflict = revisionConflictFrom(err);
        if (conflict) {
          await recoverStaleRevision(conflict);
          return;
        }
        throw err;
      }
      qc.setQueryData(["session", sessionId], result.session);
      setState(stateFromHistory(result.session.messages));
      const prompt =
        typeof result.undo_state?.prompt === "string"
          ? result.undo_state.prompt
          : undefined;
      return prompt ? { prompt } : undefined;
    },
    [qc, sessionDetail?.revision, sessionId, recoverStaleRevision],
  );

  const redo = useCallback(async () => {
    if (!sessionId) return;
    let result;
    try {
      result = await api.redoTurn(sessionId, {
        operation_id: newOperationId(),
        ...(sessionDetail?.revision !== undefined
          ? { expected_revision: sessionDetail.revision }
          : {}),
      });
    } catch (err: unknown) {
      const conflict = revisionConflictFrom(err);
      if (conflict) {
        await recoverStaleRevision(conflict);
        return;
      }
      throw err;
    }
    qc.setQueryData(["session", sessionId], result.session);
    setState(stateFromHistory(result.session.messages));
  }, [qc, sessionDetail?.revision, sessionId, recoverStaleRevision]);

  const onNew = useCallback(
    async (message: AppendMessage) => {
      if (!sessionId) return;
      const text = extractAppendText(message);
      if (!text.trim()) return;
      // Guard against double-submit: only applySubmit if turn is idle.
      // The UI's isSendDisabled should prevent this, but React state
      // updates are async so a rapid double-click/keypress can race.
      setState((s) => {
        if (s.turn !== "idle") return s;
        return applySubmit(s, text);
      });
      // The optimistic user message stays: the running turn's own
      // `message.added` (user) reconciles it against the persisted copy
      // (and invalidates the session query via the subscription above).
      try {
        await api.sendMessage(sessionId, {
          role: "user",
          content: text,
          mode: draftMode,
          operation_id: newOperationId(),
          ...(sessionDetail?.revision !== undefined
            ? { expected_revision: sessionDetail.revision }
            : {}),
        });
      } catch (err: unknown) {
        // Stale revision: the send never ran, so the optimistic bubble
        // is a lie -- drop it and show the server's conversation.
        const conflict = revisionConflictFrom(err);
        if (conflict) {
          await recoverStaleRevision(conflict);
          return;
        }
        // Double-send guard (HTTP 409 whose body carries the active
        // turn's snapshot): adopt the snapshot as if the turn were
        // locally started -- switch to the waiting/streaming view,
        // block the composer, resume via WS events. NO error path:
        // the user's message simply belongs to a turn that already
        // started. Everything else (network, 500, 404): the backend
        // persists an error assistant message; WS surfaces it.
        const snapshot = turnSnapshotFromSendError(err);
        if (snapshot && snapshot.session_id === sessionId) {
          setState((s) => applyTurnSnapshot(s, snapshot));
        }
      }
    },
    [sessionId, draftMode, sessionDetail?.revision, recoverStaleRevision],
  );

  // isRunning is the server-truth-derived composer gate: it reads the
  // restored turn (snapshot) exactly like a locally-started one, so a
  // refresh can never resurrect an editable composer while a turn
  // runs. isSendDisabled below is the SAME invariant.
  const isRunning = state.turn === "running" || state.turn === "queued";

  const cancel = useCallback(async () => {
    if (!sessionId) return;
    // One operation id for the whole Stop, so a double tap replays the
    // recorded bubble server-side instead of killing twice.
    const operationId = newOperationId();
    const revisionFields =
      sessionDetail?.revision !== undefined
        ? { expected_revision: sessionDetail.revision }
        : {};
    try {
      await api.cancelTurn(sessionId, { operation_id: operationId, ...revisionFields });
    } catch (err: unknown) {
      // A stale revision must not strand a live turn: refetch, then
      // retry the SAME operation without a revision. Exactly one
      // retry, and only for the revision conflict -- a Stop destroys
      // no conversation state, so re-issuing it cannot lose work (this
      // is why a retried undo stays forbidden).
      const conflict = revisionConflictFrom(err);
      if (conflict) {
        touchSessionHistory();
        try {
          await api.cancelTurn(sessionId, { operation_id: operationId });
        } catch {
          // Give up quietly; the turn's own completion events settle
          // the thread either way.
        }
      }
    } finally {
      // A Stop advances the revision even when it found nothing to
      // kill, so never leave a stale revision cached for the next
      // command.
      touchSessionHistory();
    }
  }, [sessionId, sessionDetail?.revision, touchSessionHistory]);

  return {
    runtime: useExternalStoreRuntime({
      messages,
      isRunning,
      isSendDisabled: isRunning,
      convertMessage: (m) => m,
      onNew,
    }),
    rerun,
    onNew,
    cancel,
    undo,
    redo,
    /** Projected thread for tests/telemetry; the Thread renders `runtime`. */
    messages,
    /** Exposed for tests/telemetry only -- the Thread renders `runtime`. */
    turn: state.turn,
    isRunning,
    mode: draftMode,
    setMode: setDraftMode,
    /** Stale-revision notice for the composer area (null = nothing to say). */
    notice,
    dismissNotice: useCallback(() => setNotice(null), []),
  };
}
