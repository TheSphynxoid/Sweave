/**
 * Stale-revision recovery + the Stop operation protocol (Step 1).
 *
 * The server owns every durable transition: a command carrying a
 * stale `expected_revision` is REJECTED (409
 * `revision_conflict`), so the client must never assert it happened.
 * These tests pin the client half of that contract:
 *
 *   (a) the conflict is read out of the 409 body and nothing else
 *       (the double-send 409 carries a turn snapshot, not a revision);
 *   (b) a rejected send drops the optimistic bubble, refetches the
 *       authoritative session, and says so — it never auto-resends;
 *   (c) a rejected undo/redo stages nothing locally and never replays
 *       itself (a retried undo would destroy a branch);
 *   (d) Stop carries an operation id, and on a revision-only conflict
 *       retries ONCE with the same id and no revision — a Stop
 *       destroys no state, so re-issuing it cannot lose work.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { revisionConflictFrom, useSweaveChatRuntime } from "../useSweaveChatRuntime";
import { api } from "@/api/client";
import type { SessionDetail, SessionMessage, WSEnvelope } from "@/types";
import type { AppendMessage } from "@assistant-ui/react";

vi.mock("@/api/client", () => ({
  api: {
    getSession: vi.fn(),
    getActiveTurn: vi.fn(),
    sendMessage: vi.fn(),
    rerunTurn: vi.fn(),
    undoTurn: vi.fn(),
    redoTurn: vi.fn(),
    cancelTurn: vi.fn(),
  },
}));

type Handler = (env: WSEnvelope) => void;
const handlers = new Map<string, Set<Handler>>();
const subscribe = vi.fn((event: string, handler: Handler) => {
  let set = handlers.get(event);
  if (!set) {
    set = new Set();
    handlers.set(event, set);
  }
  set.add(handler);
  return () => {
    set.delete(handler);
  };
});

vi.mock("@/context/WSProvider", () => ({
  useWS: () => ({ state: "open", subscribe }),
}));

const getSessionMock = vi.mocked(api.getSession);
const getActiveTurnMock = vi.mocked(api.getActiveTurn);
const sendMessageMock = vi.mocked(api.sendMessage);
const rerunTurnMock = vi.mocked(api.rerunTurn);
const undoTurnMock = vi.mocked(api.undoTurn);
const redoTurnMock = vi.mocked(api.redoTurn);
const cancelTurnMock = vi.mocked(api.cancelTurn);

function userMessage(id: string, content: string): SessionMessage {
  return {
    id,
    role: "user",
    content,
    timestamp: "2026-09-25T12:00:00Z",
    agent: null,
    tool_name: null,
    tool_result: null,
    metadata: { mode: "direct", turn_id: "turn-1" },
  };
}

function sessionDetail(
  messages: SessionMessage[] = [],
  revision = 7,
): SessionDetail {
  return {
    id: "s-1",
    name: "S",
    project_name: "p",
    created_at: "2026-09-25T00:00:00Z",
    updated_at: "2026-09-25T00:00:00Z",
    orchestrator_session_id: null,
    status: "active",
    memory_bank: "",
    child_count: 0,
    message_count: messages.length,
    active: true,
    messages,
    children: [],
    revision,
  };
}

/** AxiosError-shaped enough for `axios.isAxiosError` + our readers. */
function httpError(status: number, body: unknown): unknown {
  return Object.assign(new Error("Request failed"), {
    isAxiosError: true,
    response: { status, data: body },
  });
}

function revisionConflict(expected: number, current: number) {
  return httpError(409, {
    detail: {
      error: "revision_conflict",
      message: `Session revision conflict: expected ${expected}, current ${current}`,
      expected,
      current,
    },
  });
}

function appendMessage(text: string): AppendMessage {
  return {
    id: "local-1",
    parentId: null,
    createdAt: new Date(),
    content: [{ type: "text", text }],
    role: "user",
  } as unknown as AppendMessage;
}

/** Thread text of a projected message (string or part array). */
function textOf(m: { content: unknown }): string {
  if (typeof m.content === "string") return m.content;
  if (!Array.isArray(m.content)) return "";
  return m.content
    .map((p) => {
      const text = (p as { text?: unknown }).text;
      return typeof text === "string" ? text : "";
    })
    .join("");
}

function mkWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return function Wrapper({ children }: { children: ReactNode }) {
    return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
  };
}

async function renderChat(messages: SessionMessage[] = [], revision = 7) {
  const utils = renderHook(() => useSweaveChatRuntime("s-1"), {
    wrapper: mkWrapper(),
  });
  const res = () => utils.result.current;
  await waitFor(() => expect(getSessionMock).toHaveBeenCalledWith("s-1"));
  await waitFor(() => expect(getActiveTurnMock).toHaveBeenCalledWith("s-1"));
  return { utils, res, messages, revision };
}

beforeEach(() => {
  handlers.clear();
  subscribe.mockClear();
  getSessionMock.mockReset();
  getActiveTurnMock.mockReset();
  sendMessageMock.mockReset();
  rerunTurnMock.mockReset();
  undoTurnMock.mockReset();
  redoTurnMock.mockReset();
  cancelTurnMock.mockReset();
  getSessionMock.mockResolvedValue(sessionDetail());
  getActiveTurnMock.mockResolvedValue(null);
  sendMessageMock.mockResolvedValue({ success: true, assistant: {} as SessionMessage });
  rerunTurnMock.mockResolvedValue({ success: true, assistant: {} as SessionMessage });
  undoTurnMock.mockResolvedValue({
    success: true,
    session: sessionDetail(),
    undo_state: { status: "staged" },
  });
  redoTurnMock.mockResolvedValue({
    success: true,
    session: sessionDetail(),
    undo_state: null,
  });
  cancelTurnMock.mockResolvedValue({
    success: true,
    assistant: {} as SessionMessage,
  });
});

describe("revisionConflictFrom", () => {
  it("reads the machine-readable conflict, and nothing else", () => {
    expect(revisionConflictFrom(revisionConflict(3, 5))).toEqual({
      expected: 3,
      current: 5,
    });
    // The double-send guard is a DIFFERENT 409: it carries a turn
    // snapshot, so it must not be mistaken for a revision conflict.
    expect(
      revisionConflictFrom(
        httpError(409, { detail: { error: "turn_active", turn: { session_id: "s-1" } } }),
      ),
    ).toBeNull();
    expect(revisionConflictFrom(httpError(500, {}))).toBeNull();
    expect(revisionConflictFrom(new Error("offline"))).toBeNull();
  });
});

describe("useSweaveChatRuntime: stale-revision recovery", () => {
  it("(b) a rejected send drops the optimistic bubble, refetches, and never resends", async () => {
    const { res } = await renderChat();
    // Optimistic submit puts the text on screen before the POST.
    sendMessageMock.mockRejectedValue(revisionConflict(7, 9));
    getSessionMock.mockResolvedValue(
      sessionDetail([userMessage("m1", "older turn")], 9),
    );

    await act(async () => {
      await res().onNew(appendMessage("doomed message"));
    });

    // The optimistic bubble is gone: the server's conversation is shown.
    await waitFor(() => expect(getSessionMock.mock.calls.length).toBeGreaterThan(1));
    const texts = res().messages.map((m) => textOf(m));
    expect(texts.some((t) => t.includes("doomed message"))).toBe(false);
    expect(texts.some((t) => t.includes("older turn"))).toBe(true);
    // Surfaced once, and the send was NOT retried.
    expect(res().notice).toContain("revision 7 -> 9");
    expect(sendMessageMock).toHaveBeenCalledTimes(1);
  });

  it("(c) a rejected undo stages nothing and never replays itself", async () => {
    const { res } = await renderChat([userMessage("m1", "first turn")]);
    undoTurnMock.mockRejectedValue(revisionConflict(7, 11));
    getSessionMock.mockResolvedValue(
      sessionDetail([userMessage("m1", "first turn")], 11),
    );

    await act(async () => {
      await res().undo("m1");
    });

    expect(undoTurnMock).toHaveBeenCalledTimes(1);
    expect(res().notice).toContain("revision 7 -> 11");
  });

  it("(c) a rejected redo surfaces the notice without replaying", async () => {
    const { res } = await renderChat();
    redoTurnMock.mockRejectedValue(revisionConflict(7, 12));
    getSessionMock.mockResolvedValue(sessionDetail([], 12));

    await act(async () => {
      await res().redo();
    });

    expect(redoTurnMock).toHaveBeenCalledTimes(1);
    expect(res().notice).toContain("revision 7 -> 12");
  });

  it("(c) the notice can be dismissed", async () => {
    const { res } = await renderChat();
    redoTurnMock.mockRejectedValue(revisionConflict(7, 12));
    getSessionMock.mockResolvedValue(sessionDetail([], 12));

    await act(async () => {
      await res().redo();
    });
    expect(res().notice).not.toBeNull();

    act(() => {
      res().dismissNotice();
    });
    expect(res().notice).toBeNull();
  });
});

describe("useSweaveChatRuntime: the Stop command", () => {
  it("(d) carries the operation id and the known revision", async () => {
    const { res } = await renderChat();

    await act(async () => {
      await res().cancel();
    });

    expect(cancelTurnMock).toHaveBeenCalledTimes(1);
    const body = cancelTurnMock.mock.calls[0][1] as {
      operation_id: string;
      expected_revision: number;
    };
    expect(body.operation_id).toMatch(/^chat-op-/);
    expect(body.expected_revision).toBe(7);
  });

  it("(d) a revision conflict retries ONCE with the same id and no revision", async () => {
    const { res } = await renderChat();
    cancelTurnMock.mockRejectedValueOnce(revisionConflict(7, 9));

    await act(async () => {
      await res().cancel();
    });

    expect(cancelTurnMock).toHaveBeenCalledTimes(2);
    const [first, second] = cancelTurnMock.mock.calls.map(
      (call) => call[1] as { operation_id: string; expected_revision?: number },
    );
    // Same operation id: the server replays the recorded bubble rather
    // than treating the retry as a second kill.
    expect(second.operation_id).toBe(first.operation_id);
    expect(first.expected_revision).toBe(7);
    expect(second.expected_revision).toBeUndefined();
  });

  it("(d) a failing retry is swallowed once (no retry loop)", async () => {
    const { res } = await renderChat();
    // The first Stop conflicts on the revision; the retry dies on the
    // network. That is the end of it -- no third attempt.
    cancelTurnMock.mockRejectedValueOnce(revisionConflict(7, 9));
    cancelTurnMock.mockRejectedValue(new Error("network down"));

    await act(async () => {
      await res().cancel();
    });

    expect(cancelTurnMock).toHaveBeenCalledTimes(2);
  });

  it("(d) a non-conflict failure is NOT retried", async () => {
    const { res } = await renderChat();
    cancelTurnMock.mockRejectedValue(httpError(404, { detail: "no turn" }));

    await act(async () => {
      await res().cancel();
    });

    expect(cancelTurnMock).toHaveBeenCalledTimes(1);
  });
});
