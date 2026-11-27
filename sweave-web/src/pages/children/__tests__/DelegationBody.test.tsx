/**
 * The delegation detail (redesign 2026-11-27): header facts, the four
 * tabs, the Outcome sections, Activity's compact rows with filters and
 * the whole output fetched on expand, and the modal's tab aliases.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { DelegationBody } from "../detail/DelegationBody";
import { DetailView } from "../DetailView";
import { api } from "@/api/client";
import type { Delegation, DelegationDetail, ToolTimelineEntry } from "@/types";

vi.mock("@/api/client", () => ({
  api: {
    getDelegation: vi.fn(),
    getDelegationDetail: vi.fn(),
    getDelegationToolCall: vi.fn(),
    getEscalation: vi.fn(),
    promoteDelegation: vi.fn(),
  },
}));
vi.mock("@/context/AppProvider", () => ({ useApp: () => ({ pushNotification: vi.fn() }) }));
// The full question card has its own tests; here it only has to mount.
vi.mock("@/components/thread/TurnQuestions", () => ({
  TurnQuestions: ({ delegationId }: { delegationId: string }) => <div data-testid={`questions-${delegationId}`} />,
}));

function rec(overrides: Partial<Delegation> = {}): Delegation {
  return {
    schema_version: 5,
    delegation_id: "d1",
    task_id: "t1",
    agent: "backend",
    model: "opencode/glm-5.3",
    task: "## Build the API\n\nwith tests",
    status: "done",
    created_at: "2026-09-09T10:00:00",
    updated_at: "2026-09-09T10:16:00",
    started_at: "2026-09-09T10:00:00",
    completed_at: "2026-09-09T10:12:30",
    parent_session_id: null,
    project_name: "shop",
    output: "All **done**.",
    error: null,
    worktree_path: null,
    branch: "feat/api",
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

function tool(callID: string, name: string, extra: Partial<ToolTimelineEntry> = {}): ToolTimelineEntry {
  return { callID, tool: name, status: "completed", input: { command: `run ${callID}` }, output: "ok", ...extra };
}

function detail(overrides: Partial<DelegationDetail> = {}): DelegationDetail {
  return {
    delegation_id: "d1",
    composed_prompt: null,
    tool_timeline: [
      tool("t1", "bash"),
      tool("t2", "read", { input: { filePath: "src/a.ts" } }),
      tool("t3", "bash", { status: "error", error: "exit 1" }),
    ],
    tokens: null,
    status_timeline: [{ status: "running", source: "harness", ts: "2026-09-09T10:00:05" }],
    transcript: [{ user_message_id: "u1", prompt: "the prompt as sent", text: "final words", reasoning: "thinking..." }],
    transcript_scoped: true,
    estimate_vs_actual: {
      estimate: null,
      actual: { tokens: { input: 1_500_000, output: 20_000, reasoning: 0, cache_read: 1_200_000, cache_write: 0, cost: 0 }, seconds: 750 },
    },
    price: { model: "opencode/glm-5.3", estimated_cost: 0.4213, free: false, source: "rates" },
    ...overrides,
  };
}

function renderBody(props: Partial<React.ComponentProps<typeof DelegationBody>> = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <DelegationBody delegationId="d1" {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  vi.mocked(api.getDelegation).mockResolvedValue(rec());
  vi.mocked(api.getDelegationDetail).mockResolvedValue(detail());
});

describe("DelegationBody", () => {
  it("titles the record by the brief's first line and shows its facts", async () => {
    renderBody();
    await waitFor(() => expect(screen.getByTestId("detail-title").textContent).toBe("Build the API"));
    const body = screen.getByTestId("delegation-body");
    expect(body.textContent).toContain("12m 30s");
    await waitFor(() => expect(body.textContent).toContain("$0.421"));
  });

  it("Outcome shows the result as markdown", async () => {
    renderBody();
    const result = await screen.findByTestId("outcome-result");
    expect(result.querySelector("strong")?.textContent).toBe("done");
  });

  it("a failed record leads with its error, unwrapped", async () => {
    vi.mocked(api.getDelegation).mockResolvedValue(
      rec({ status: "failed", output: "", error: "[chat error: provider_error: 429 rate limited]" }),
    );
    renderBody();
    const err = await screen.findByTestId("outcome-error");
    expect(err.textContent).toContain("provider_error: 429 rate limited");
    expect(err.textContent).not.toContain("[chat error");
  });

  it("an open question for the user mounts the answer card and an action", async () => {
    vi.mocked(api.getDelegation).mockResolvedValue(
      rec({
        status: "running",
        escalation: { status: "pending", kind: "question", audience: "human", question: "Which DB?", created_at: null },
      }),
    );
    renderBody();
    expect(await screen.findByTestId("questions-d1")).toBeTruthy();
    expect(screen.getByTestId("detail-answer")).toBeTruthy();
    expect(api.getEscalation).not.toHaveBeenCalled();
  });

  it("a record in review can be marked done from the header", async () => {
    vi.mocked(api.getDelegation).mockResolvedValue(rec({ status: "review" }));
    vi.mocked(api.promoteDelegation).mockResolvedValue(rec());
    renderBody();
    fireEvent.click(await screen.findByTestId("promote-d1"));
    await waitFor(() => expect(api.promoteDelegation).toHaveBeenCalledWith("d1"));
  });

  it("Activity lists calls newest first, filters, and loads a clipped output on expand", async () => {
    vi.mocked(api.getDelegationDetail).mockResolvedValue(
      detail({
        tool_timeline: [
          tool("t1", "bash"),
          tool("t2", "read", { input: { filePath: "src/a.ts" } }),
          tool("t3", "bash", { status: "error", error: "exit 1", output: "x".repeat(10), output_truncated: true, output_chars: 5000 }),
        ],
      }),
    );
    vi.mocked(api.getDelegationToolCall).mockResolvedValue(tool("t3", "bash", { output: "the whole output" }));
    renderBody({ initialTab: "activity" });
    const list = await screen.findByTestId("activity-list");
    const rows = within(list).getAllByRole("listitem").filter((li) => li.dataset.testid?.startsWith("activity-row-"));
    expect(rows.map((r) => r.dataset.testid)).toEqual(["activity-row-t3", "activity-row-t2", "activity-row-t1"]);
    expect(screen.getByTestId("activity-row-t2").textContent).toContain("src/a.ts");

    fireEvent.click(screen.getByTestId("activity-failed-only"));
    expect(screen.queryByTestId("activity-row-t1")).toBeNull();
    expect(screen.getByTestId("activity-row-t3")).toBeTruthy();

    fireEvent.click(within(screen.getByTestId("activity-row-t3")).getByRole("button", { expanded: false }));
    await waitFor(() => expect(api.getDelegationToolCall).toHaveBeenCalledWith("d1", "t3"));
    expect(api.getDelegationToolCall).toHaveBeenCalledTimes(1);
  });

  it("an unclipped output is not fetched again", async () => {
    renderBody({ initialTab: "activity" });
    fireEvent.click(within(await screen.findByTestId("activity-row-t1")).getByRole("button"));
    expect(api.getDelegationToolCall).not.toHaveBeenCalled();
  });

  it("Brief shows the task as written and the prompt as sent", async () => {
    renderBody({ initialTab: "brief" });
    expect((await screen.findByTestId("brief-task")).textContent).toContain("with tests");
    expect(screen.getByTestId("brief-sent").textContent).toContain("Turn 1");
  });

  it("Usage shows tokens, cost and time", async () => {
    renderBody({ initialTab: "usage" });
    const facts = await screen.findByTestId("usage-facts");
    expect(facts.textContent).toContain("1.5M");
    expect(facts.textContent).toContain("$0.421");
    expect(facts.textContent).toContain("12m 30s");
  });

  it("an unknown record says so instead of loading forever", async () => {
    vi.mocked(api.getDelegation).mockRejectedValue(new Error("404"));
    renderBody();
    await waitFor(() => expect(screen.getByTestId("detail-title").textContent).toBe("Delegation not found"));
  });
});

describe("DetailView modal", () => {
  it("maps the old tab names onto the new tabs", async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <DetailView delegationId="d1" onClose={() => {}} initialTab="transcript" />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(await screen.findByTestId("detail-modal")).toBeTruthy();
    const activity = await screen.findByTestId("tabcontent-activity");
    expect(activity.getAttribute("data-state")).toBe("active");
  });

  it("Escape and the close button close it", async () => {
    const onClose = vi.fn();
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <DetailView delegationId="d1" onClose={onClose} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    fireEvent.keyDown(document, { key: "Escape" });
    fireEvent.click(await screen.findByTestId("detail-close"));
    expect(onClose).toHaveBeenCalledTimes(2);
  });
});
