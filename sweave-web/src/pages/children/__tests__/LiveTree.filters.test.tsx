/**
 * The Children list (redesign 2026-11-27): scope, status and text
 * filters; the "Needs you" lane built from the list rows alone (the
 * list route carries an escalation summary, so no per-row request);
 * two-line rows with the brief's first line; the selected row.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { LiveTree, attentionReason } from "../LiveTree";
import { api } from "@/api/client";
import type { Delegation } from "@/types";

vi.mock("@/api/client", () => ({
  api: { promoteDelegation: vi.fn(), getEscalation: vi.fn() },
}));
const pushNotification = vi.fn();
vi.mock("@/context/AppProvider", () => ({ useApp: () => ({ pushNotification }) }));

function rec(overrides: Partial<Delegation>): Delegation {
  return {
    schema_version: 5,
    delegation_id: "d-1",
    task_id: "task-1",
    agent: "backend",
    model: "opencode/glm-5.3",
    task: "do a thing",
    status: "done",
    created_at: "2026-09-09T10:00:00",
    updated_at: "2026-09-09T10:16:00",
    started_at: null,
    completed_at: null,
    parent_session_id: null,
    project_name: "shop",
    output: "",
    error: null,
    worktree_path: null,
    branch: null,
    pr_url: null,
    parent_task_id: null,
    manifest: null,
    depth: 0,
    chain_root_id: null,
    coordination_tokens: 0,
    kind: "task",
    needs_attention: false,
    escalation: null,
    ...overrides,
  };
}

const RECORDS: Delegation[] = [
  rec({ delegation_id: "a", agent: "backend", task: "## Build the API\n\nlong brief", status: "running", created_at: "2026-09-09T10:03:00" }),
  rec({ delegation_id: "b", agent: "reviewer", task: "Review the diff", status: "review", needs_attention: true, created_at: "2026-09-09T10:02:00" }),
  rec({
    delegation_id: "c", agent: "frontend", task: "Style the page", status: "running", needs_attention: true,
    created_at: "2026-09-09T10:01:00",
    escalation: { status: "pending", kind: "question", audience: "human", question: "Which colour scheme?", created_at: null },
  }),
  rec({ delegation_id: "z", agent: "other", task: "Elsewhere", project_name: "blog", created_at: "2026-09-09T09:00:00" }),
];

function renderTree(props: Partial<React.ComponentProps<typeof LiveTree>> = {}) {
  const onOpen = vi.fn();
  const client = new QueryClient();
  render(
    <QueryClientProvider client={client}>
      <LiveTree delegations={RECORDS} activeProjectName="shop" onOpen={onOpen} {...props} />
    </QueryClientProvider>,
  );
  return { onOpen };
}

beforeEach(() => {
  vi.clearAllMocks();
});

describe("Children list", () => {
  it("shows this project by default and every project on request", () => {
    renderTree();
    expect(screen.queryByTestId("tree-row-z")).toBeNull();
    fireEvent.click(screen.getByTestId("children-scope-all"));
    expect(screen.getByTestId("tree-row-z")).toBeTruthy();
    expect(screen.getByTestId("project-group-blog")).toBeTruthy();
  });

  it("rows show the brief's first line, not the whole prompt", () => {
    renderTree();
    const row = screen.getByTestId("tree-row-open-a");
    expect(row.textContent).toContain("Build the API");
    expect(row.textContent).not.toContain("long brief");
  });

  it("status chips filter and count", () => {
    renderTree();
    expect(screen.getByTestId("children-status-active").textContent).toContain("2");
    fireEvent.click(screen.getByTestId("children-status-review"));
    expect(screen.getByTestId("tree-row-b")).toBeTruthy();
    expect(screen.queryByTestId("tree-row-a")).toBeNull();
  });

  it("search matches task or agent text", () => {
    renderTree();
    fireEvent.change(screen.getByTestId("children-search"), { target: { value: "frontend" } });
    expect(screen.getByTestId("tree-row-c")).toBeTruthy();
    expect(screen.queryByTestId("tree-row-a")).toBeNull();
    fireEvent.change(screen.getByTestId("children-search"), { target: { value: "nothing like it" } });
    expect(screen.getByTestId("live-tree-none")).toBeTruthy();
  });

  it("the lane lists who needs the user and why, without fetching escalations", () => {
    renderTree();
    const lane = screen.getByTestId("escalation-lane");
    const asks = within(lane).getByTestId("escalation-row-c");
    expect(asks.textContent).toContain("Asks a question");
    expect(asks.textContent).toContain("Which colour scheme?");
    expect(within(asks).getByTestId("answer-toggle-c")).toBeTruthy();
    const review = within(lane).getByTestId("escalation-row-b");
    expect(review.textContent).toContain("mark it done");
    expect(within(review).getByTestId("promote-b")).toBeTruthy();
    expect(within(lane).queryByTestId("escalation-row-a")).toBeNull();
    expect(api.getEscalation).not.toHaveBeenCalled();
  });

  it("Answer opens the record; Mark done promotes it", async () => {
    vi.mocked(api.promoteDelegation).mockResolvedValue(rec({ delegation_id: "b", status: "done" }));
    const { onOpen } = renderTree();
    fireEvent.click(screen.getByTestId("answer-toggle-c"));
    expect(onOpen).toHaveBeenCalledWith("c");
    fireEvent.click(screen.getByTestId("promote-b"));
    await vi.waitFor(() => expect(api.promoteDelegation).toHaveBeenCalledWith("b"));
  });

  it("marks the selected row", () => {
    renderTree({ selectedId: "a" });
    expect(screen.getByTestId("tree-row-open-a").getAttribute("aria-current")).toBe("true");
    expect(screen.getByTestId("tree-row-open-b").getAttribute("aria-current")).toBeNull();
  });
});

describe("attentionReason", () => {
  it("is null for a question addressed to the orchestrator", () => {
    expect(
      attentionReason(
        rec({ escalation: { status: "pending", kind: "escalation", audience: "orchestrator", question: "q", created_at: null } }),
      ),
    ).toBeNull();
  });

  it("names a permission ask", () => {
    expect(
      attentionReason(
        rec({ escalation: { status: "pending", kind: "permission", audience: "human", question: "q", created_at: null } }),
      ),
    ).toBe("Asks permission");
  });
});
