/**
 * Session tree: conversations under a session, detached sub-sessions at the
 * top level, and detach from a sub-session row (session-tree spec §3, §6).
 */
import { describe, it, expect, vi, beforeEach, beforeAll } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ProjectSessionTree, orderSessionsForTree } from "@/components/ProjectSessionTree";
import { api } from "@/api/client";
import type { ConversationSummary, SessionSummary } from "@/types";

vi.mock("@/api/client", () => ({
  api: {
    listProjects: vi.fn(),
    listSessions: vi.fn(),
    deleteSession: vi.fn(),
    deleteProject: vi.fn(),
    createSession: vi.fn(),
    listConversations: vi.fn(),
    detachHandoff: vi.fn(),
  },
}));

const pushNotification = vi.fn();
vi.mock("@/context/AppProvider", () => ({
  useApp: () => ({
    activeProject: { name: "demo" },
    activeSession: { id: "o1", name: "origin", project_name: "demo" },
    setActiveProject: vi.fn().mockResolvedValue(undefined),
    setActiveSession: vi.fn().mockResolvedValue(undefined),
    pushNotification,
  }),
}));

vi.mock("@/store/ui", () => ({ useUIStore: () => vi.fn() }));

const navigate = vi.fn();
vi.mock("react-router-dom", () => ({
  useNavigate: () => navigate,
  useParams: () => ({}),
}));

function session(id: string, name: string, extra: Partial<SessionSummary> = {}): SessionSummary {
  return {
    id,
    name,
    project_name: "demo",
    created_at: "2026-11-22T00:00:00Z",
    updated_at: "2026-11-22T00:00:00Z",
    orchestrator_session_id: null,
    status: "active",
    message_count: 0,
    child_count: 0,
    memory_bank: "",
    active: id === "o1",
    ...extra,
  } as SessionSummary;
}

function conv(id: string, agent: string, extra: Partial<ConversationSummary> = {}): ConversationSummary {
  return {
    conversation_id: id,
    agent,
    harness: "engine",
    latest_status: "done",
    task_count: 1,
    last_activity: "2026-11-22T00:00:00Z",
    earlier: false,
    ...extra,
  };
}

function renderTree() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ProjectSessionTree />
    </QueryClientProvider>,
  );
}

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.listProjects).mockResolvedValue([
    {
      name: "demo",
      path: "C:/tmp/demo",
      description: "",
      created_at: "",
      updated_at: "",
      default_harness: "sweave-engine",
      memory_bank: "",
      model_overrides: {},
      routing_rules: [],
      worktree_base: null,
      active: true,
    },
  ] as never);
  vi.mocked(api.listSessions).mockResolvedValue([
    session("o1", "origin"),
    session("t1", "sub", { handoff_of: "h1", handoff_origin: "o1" }),
  ]);
  vi.mocked(api.listConversations).mockResolvedValue([
    conv("eng_a", "backend"),
    conv("eng_old", "backend", { earlier: true }),
  ]);
});

describe("orderSessionsForTree", () => {
  it("puts a detached sub-session at the top level", () => {
    const ordered = orderSessionsForTree([
      session("o1", "origin"),
      session("t1", "sub", {
        handoff_of: "h1",
        handoff_origin: "o1",
        handoff_detached_at: "2026-11-22T01:00:00",
      }),
    ]);
    expect(ordered.map((r) => [r.session.id, r.depth])).toEqual([
      ["o1", 0],
      ["t1", 0],
    ]);
  });
});

describe("conversation rows", () => {
  it("expanding a session lists its conversations by agent label", async () => {
    renderTree();
    await screen.findByTestId("session-tree-item-o1");
    expect(api.listConversations).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Show specialists of origin" }));
    expect(await screen.findByTestId("conversation-row-eng_a")).toBeTruthy();
    expect(api.listConversations).toHaveBeenCalledWith("o1");
    expect(screen.getByTestId("conversation-row-eng_a").textContent).toContain("backend");
  });

  it("earlier conversations are labelled", async () => {
    renderTree();
    await screen.findByTestId("session-tree-item-o1");
    fireEvent.click(screen.getByRole("button", { name: "Show specialists of origin" }));
    expect((await screen.findByTestId("conversation-row-eng_old")).textContent).toContain(
      "(earlier)",
    );
  });

  it("opening a conversation navigates by engine session id", async () => {
    renderTree();
    await screen.findByTestId("session-tree-item-o1");
    fireEvent.click(screen.getByRole("button", { name: "Show specialists of origin" }));
    fireEvent.click(await screen.findByTestId("conversation-row-eng_a"));
    expect(navigate).toHaveBeenCalledWith("/chat/o1/conversations/eng_a");
  });
});

describe("detach", () => {
  it("confirms, calls detachHandoff with handoff_of, and is absent on top-level rows", async () => {
    vi.mocked(api.detachHandoff).mockResolvedValue({
      outcome: "detached",
      delegation_id: "h1",
      target_session_id: "t1",
    });
    renderTree();
    await screen.findByTestId("session-tree-item-t1");
    expect(screen.queryByRole("button", { name: "Detach origin" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Detach sub" }));
    expect(api.detachHandoff).not.toHaveBeenCalled();
    fireEvent.click(await screen.findByTestId("confirm-detach-session-dialog-confirm"));
    await waitFor(() => expect(api.detachHandoff).toHaveBeenCalledWith("h1"));
  });

  it("a refused detach says so instead of doing nothing", async () => {
    vi.mocked(api.detachHandoff).mockRejectedValue(new Error("rejected: already closed"));
    renderTree();
    await screen.findByTestId("session-tree-item-t1");
    fireEvent.click(screen.getByRole("button", { name: "Detach sub" }));
    fireEvent.click(await screen.findByTestId("confirm-detach-session-dialog-confirm"));
    await waitFor(() =>
      expect(pushNotification).toHaveBeenCalledWith(
        "error",
        expect.stringContaining("rejected: already closed"),
      ),
    );
  });
});
