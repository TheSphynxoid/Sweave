/**
 * Read-only specialist conversation view (session-tree spec §4).
 */
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render, screen } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ConversationView } from "@/pages/conversation/ConversationView";
import { api } from "@/api/client";
import type { Conversation, ConversationTask } from "@/types";

vi.mock("@/api/client", () => ({
  api: { getConversation: vi.fn() },
}));

vi.mock("react-router-dom", () => ({
  Link: ({ to, children }: { to: string; children: React.ReactNode }) => (
    <a href={to}>{children}</a>
  ),
}));

const get = vi.mocked(api.getConversation);

function task(id: string, extra: Partial<ConversationTask> = {}): ConversationTask {
  return {
    delegation_id: id,
    title: `Task ${id}`,
    status: "done",
    branch: null,
    block_index: 0,
    placement: "exact",
    ...extra,
  };
}

function conversation(extra: Partial<Conversation> = {}): Conversation {
  return {
    conversation_id: "eng_a",
    agent: "backend",
    harness: "engine",
    transcript_available: true,
    blocks: [
      { user_message_id: "m1", prompt: "first", text: "one" },
      { user_message_id: "m2", prompt: "second", text: "two" },
    ] as never,
    tasks: [task("d1", { block_index: 0 }), task("d2", { block_index: 1 })],
    ...extra,
  };
}

function renderView() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ConversationView sessionId="s1" conversationId="eng_a" />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
});

afterEach(() => {
  vi.useRealTimers();
});

describe("ConversationView", () => {
  it("renders blocks with task markers before their block", async () => {
    get.mockResolvedValue(conversation());
    renderView();
    const marker = await screen.findByTestId("task-marker-d2");
    const block = screen.getByTestId("conversation-block-1");
    expect(marker.compareDocumentPosition(block) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    expect(marker.textContent).toContain("Task d2");
    expect(marker.querySelector("a")?.getAttribute("href")).toBe("/delegations/d2");
    expect(get).toHaveBeenCalledWith("s1", "eng_a");
  });

  it("shows the OpenCode banner with exact copy", async () => {
    get.mockResolvedValue(
      conversation({ harness: "opencode", transcript_available: false, blocks: [] }),
    );
    renderView();
    expect((await screen.findByTestId("conversation-banner")).textContent).toBe(
      "Full transcript unavailable on OpenCode.",
    );
  });

  it("shows unplaced tasks and approximate notes", async () => {
    get.mockResolvedValue(
      conversation({
        tasks: [
          task("d1", { block_index: 0, placement: "approximate" }),
          task("d3", { block_index: null, placement: "unplaced" }),
        ],
      }),
    );
    renderView();
    expect((await screen.findByTestId("task-marker-d1")).textContent).toContain(
      "approximate position",
    );
    expect(screen.getByTestId("unplaced-tasks").textContent).toContain("Task d3");
  });

  it("has no composer or message actions", async () => {
    get.mockResolvedValue(conversation());
    renderView();
    await screen.findByTestId("task-marker-d1");
    expect(screen.queryByRole("textbox")).toBeNull();
    expect(screen.queryByRole("button", { name: /undo|rerun|edit|send/i })).toBeNull();
    expect(screen.getByText("read-only")).toBeTruthy();
  });

  it("refetches while a task is running and shows the new marker", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    get
      .mockResolvedValueOnce(
        conversation({ tasks: [task("d1", { status: "running" })], blocks: [] as never }),
      )
      .mockResolvedValue(
        conversation({
          tasks: [task("d1", { status: "done" }), task("d2", { block_index: 1 })],
        }),
      );
    renderView();
    await screen.findByTestId("task-marker-d1");
    expect(screen.queryByTestId("task-marker-d2")).toBeNull();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4100);
    });
    expect(await screen.findByTestId("task-marker-d2")).toBeTruthy();
  });
});
