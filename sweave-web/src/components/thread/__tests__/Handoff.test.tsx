/**
 * Session handoff v1 UI.
 *
 * Pins: an outgoing handoff shows a report card (summary, outcomes,
 * artifacts, open questions) once reported; a handed-off session shows
 * the origin + brief banner with a Send report form that posts once and
 * then disables; Send report is disabled when the origin is gone; the
 * sidebar nests a handed-off session under its origin.
 */
import { describe, it, expect, vi, beforeEach, beforeAll } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { HandoffPanel, HandoffStartButton } from "@/components/thread/HandoffPanel";
import { orderSessionsForTree } from "@/components/ProjectSessionTree";
import { api } from "@/api/client";
import type { SessionHandoffs, SessionSummary } from "@/types";

vi.mock("@/api/client", () => ({
  api: {
    getSessionHandoffs: vi.fn(),
    reportHandoff: vi.fn(),
    createHandoff: vi.fn(),
    cancelHandoff: vi.fn(),
    detachHandoff: vi.fn(),
  },
}));

vi.mock("@/context/WSProvider", () => ({
  useWS: () => ({ state: "open", subscribe: () => () => {} }),
}));

const getMock = vi.mocked(api.getSessionHandoffs);
const reportMock = vi.mocked(api.reportHandoff);
const cancelMock = vi.mocked(api.cancelHandoff);

function renderPanel(sessionId: string) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <HandoffPanel sessionId={sessionId} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const reported = {
  delegation_id: "h1",
  task: "Write the docs",
  status: "review",
  target_session_id: "T1",
  report: {
    status: "completed",
    summary: "Docs written and linked",
    outcomes: ["README updated"],
    artifacts: [{ kind: "branch", ref: "feat/docs" }],
    open_questions: ["Publish now?"],
    cost: { tokens: 1200, price: null },
    reported_by: "orchestrator",
    reported_at: "2026-11-05T10:00:00",
  },
};

function incoming(originExists: boolean): SessionHandoffs {
  return {
    incoming: {
      delegation_id: "h1",
      task: "Write the docs",
      status: "running",
      target_session_id: "T1",
      report: null,
      origin_session_id: "S1",
      origin_name: originExists ? "planning" : null,
      origin_exists: originExists,
    },
    outgoing: [],
  };
}

beforeAll(() => {
  Element.prototype.scrollIntoView = vi.fn();
});

beforeEach(() => {
  vi.clearAllMocks();
});

describe("HandoffPanel", () => {
  it("renders report card with summary, outcomes, artifacts, open questions", async () => {
    getMock.mockResolvedValue({ incoming: null, outgoing: [reported] } as SessionHandoffs);
    renderPanel("S1");
    const card = await screen.findByTestId("handoff-report-h1");
    for (const text of [
      "Docs written and linked", "README updated", "feat/docs", "Publish now?", "Finished",
    ]) {
      expect(card.textContent).toContain(text);
    }
  });

  it("renders nothing for a session with no handoffs", async () => {
    getMock.mockResolvedValue({ incoming: null, outgoing: [] } as SessionHandoffs);
    renderPanel("S1");
    await waitFor(() => expect(getMock).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r));
    expect(screen.queryByTestId("handoff-panel")).toBeNull();
  });

  it("says what a queued or running handoff means, not the stored status", async () => {
    const queued = { ...reported, delegation_id: "q", status: "queued", target_session_id: null, report: null };
    const running = { ...reported, delegation_id: "r", status: "running", report: null };
    getMock.mockResolvedValue({ incoming: null, outgoing: [queued, running] } as SessionHandoffs);
    renderPanel("S1");
    expect((await screen.findByTestId("handoff-report-q")).textContent).toContain("Needs your approval");
    expect(screen.getByTestId("handoff-cancel-q").textContent).toBe("Cancel request");
    expect(screen.getByTestId("handoff-report-r").textContent).toContain("No report yet");
    expect(screen.getByTestId("handoff-cancel-r").textContent).toBe("Stop waiting");
  });

  it("explains a handoff the service closed instead of showing its log line", async () => {
    const closed = {
      ...reported,
      status: "failed",
      report: { ...reported.report, status: "abandoned", summary: "target session deleted" },
    };
    getMock.mockResolvedValue({ incoming: null, outgoing: [closed] } as SessionHandoffs);
    renderPanel("S1");
    const card = await screen.findByTestId("handoff-report-h1");
    expect(card.textContent).toContain("Session deleted");
    expect(card.textContent).not.toContain("target session deleted");
    expect(screen.queryByTestId("handoff-open-h1")).toBeNull();
  });

  it("doesn't claim a report was sent when the origin closed the handoff", async () => {
    const view = incoming(true);
    view.incoming!.status = "failed";
    view.incoming!.report = {
      ...reported.report, status: "abandoned", summary: "cancelled by user",
    } as never;
    getMock.mockResolvedValue(view);
    renderPanel("T1");
    expect((await screen.findByTestId("handoff-send-report")).textContent).toBe("Hand-off closed");
  });

  it("shows the server's reason in plain words when a report is refused", async () => {
    getMock.mockResolvedValue(incoming(true));
    reportMock.mockRejectedValue(
      Object.assign(new Error("Request failed with status code 409"), {
        response: { data: { detail: "rejected: already reported" } },
      }),
    );
    renderPanel("T1");
    fireEvent.click(await screen.findByTestId("handoff-send-report"));
    fireEvent.change(screen.getByTestId("handoff-report-summary"), { target: { value: "x" } });
    fireEvent.click(screen.getByTestId("handoff-report-submit"));
    expect(await screen.findByText(/already has a report/)).toBeTruthy();
  });

  it("links an outgoing handoff to its session", async () => {
    getMock.mockResolvedValue({ incoming: null, outgoing: [reported] } as SessionHandoffs);
    renderPanel("S1");
    const link = (await screen.findByTestId("handoff-open-h1")) as HTMLAnchorElement;
    expect(link.getAttribute("href")).toBe("/chat/T1");
  });

  it("offers cancel only while the handoff is live", async () => {
    const live = { ...reported, delegation_id: "h2", status: "running", report: null };
    getMock.mockResolvedValue({ incoming: null, outgoing: [reported, live] } as SessionHandoffs);
    cancelMock.mockResolvedValue({ delegation_id: "h2", status: "cancelled" });
    renderPanel("S1");
    fireEvent.click(await screen.findByTestId("handoff-cancel-h2"));
    await waitFor(() => expect(cancelMock).toHaveBeenCalledWith("h2"));
    expect(screen.queryByTestId("handoff-cancel-h1")).toBeNull();
  });

  it("pre-fills the report from the session's last assistant message", async () => {
    const view = incoming(true);
    view.incoming!.suggested_summary = "Here is what I did";
    getMock.mockResolvedValue(view);
    renderPanel("T1");
    fireEvent.click(await screen.findByTestId("handoff-send-report"));
    const box = screen.getByTestId("handoff-report-summary") as HTMLTextAreaElement;
    expect(box.value).toBe("Here is what I did");
  });

  it("banner shows origin and brief", async () => {
    getMock.mockResolvedValue(incoming(true));
    renderPanel("T1");
    const banner = await screen.findByTestId("handoff-banner");
    expect(banner.textContent).toContain("planning");
    expect(banner.textContent).toContain("Write the docs");
  });

  it("send report posts and disables after success", async () => {
    getMock.mockResolvedValue(incoming(true));
    reportMock.mockResolvedValue({ delegation_id: "h1", status: "queued" });
    renderPanel("T1");
    fireEvent.click(await screen.findByTestId("handoff-send-report"));
    fireEvent.change(screen.getByTestId("handoff-report-summary"), {
      target: { value: "All done" },
    });
    fireEvent.click(screen.getByTestId("handoff-report-submit"));
    await waitFor(() =>
      expect(reportMock).toHaveBeenCalledWith("h1", expect.objectContaining({
        status: "completed", summary: "All done",
      })),
    );
    await waitFor(() =>
      expect((screen.getByTestId("handoff-send-report") as HTMLButtonElement).disabled).toBe(true),
    );
  });

  it("send report disabled when origin missing", async () => {
    getMock.mockResolvedValue(incoming(false));
    renderPanel("T1");
    const button = (await screen.findByTestId("handoff-send-report")) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    expect((await screen.findByTestId("handoff-banner")).textContent).toContain("no longer exists");
  });
});

describe("HandoffPanel detach", () => {
  it("Handoff panel detaches with confirm and shows the detached line", async () => {
    getMock.mockResolvedValue(incoming(true));
    vi.mocked(api.detachHandoff).mockResolvedValue({
      outcome: "detached", delegation_id: "h1", target_session_id: "T1",
    });
    renderPanel("T1");
    fireEvent.click(await screen.findByRole("button", { name: "Detach" }));
    expect(api.detachHandoff).not.toHaveBeenCalled();
    const detached = incoming(true);
    detached.incoming!.detached_at = "2026-11-22T09:30:00";
    detached.incoming!.status = "done";
    getMock.mockResolvedValue(detached);
    fireEvent.click(await screen.findByTestId("confirm-detach-handoff-dialog-confirm"));
    await waitFor(() => expect(api.detachHandoff).toHaveBeenCalledWith("h1"));
    const line = await screen.findByTestId("handoff-detached");
    expect(line.textContent).toMatch(/^Detached from planning at .+\.$/);
    expect(screen.queryByRole("button", { name: "Detach" })).toBeNull();
    expect((screen.getByTestId("handoff-send-report") as HTMLButtonElement).disabled).toBe(true);
  });

  it("a refused detach shows why", async () => {
    getMock.mockResolvedValue(incoming(true));
    vi.mocked(api.detachHandoff).mockRejectedValue(new Error("rejected: already closed"));
    renderPanel("T1");
    fireEvent.click(await screen.findByRole("button", { name: "Detach" }));
    fireEvent.click(await screen.findByTestId("confirm-detach-handoff-dialog-confirm"));
    expect((await screen.findByTestId("handoff-detach-error")).textContent).toContain(
      "already closed",
    );
  });
});

describe("HandoffPanel copy and dialog state", () => {
  it("says no session started when a queued request is cancelled", async () => {
    const closed = {
      ...reported,
      status: "failed",
      target_session_id: null,
      report: { ...reported.report, status: "abandoned", summary: "cancelled by user" },
    };
    getMock.mockResolvedValue({ incoming: null, outgoing: [closed] } as SessionHandoffs);
    renderPanel("S1");
    const card = await screen.findByTestId("handoff-report-h1");
    expect(card.textContent).toContain("no session was started");
    expect(card.textContent).not.toContain("still be running");
  });

  it("drops the link and the advice to open when the target was deleted later", async () => {
    const closed = {
      ...reported,
      status: "failed",
      target_exists: false,
      report: { ...reported.report, status: "abandoned", summary: "cancelled by user" },
    };
    getMock.mockResolvedValue({ incoming: null, outgoing: [closed] } as SessionHandoffs);
    renderPanel("S1");
    const card = await screen.findByTestId("handoff-report-h1");
    expect(card.textContent).toContain("since been deleted");
    expect(screen.queryByTestId("handoff-open-h1")).toBeNull();
  });

  it("promises the next-message read only until the report is seen", async () => {
    const seen = {
      ...reported,
      report_seen_at: "2026-11-05T11:00:00",
    };
    getMock.mockResolvedValue({ incoming: null, outgoing: [seen] } as SessionHandoffs);
    renderPanel("S1");
    expect((await screen.findByTestId("handoff-report-h1")).textContent).not.toContain("next message");
  });

  it("keeps typed text and clears the error when the report dialog reopens", async () => {
    const view = incoming(true);
    view.incoming!.suggested_summary = "Draft";
    getMock.mockResolvedValue(view);
    reportMock.mockRejectedValue(new Error("Network Error"));
    renderPanel("T1");
    fireEvent.click(await screen.findByTestId("handoff-send-report"));
    fireEvent.change(screen.getByTestId("handoff-report-summary"), { target: { value: "Typed" } });
    fireEvent.click(screen.getByTestId("handoff-report-submit"));
    await screen.findByText("Network Error");
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByTestId("handoff-send-report"));
    expect((screen.getByTestId("handoff-report-summary") as HTMLTextAreaElement).value).toBe("Typed");
    await waitFor(() => expect(screen.queryByText("Network Error")).toBeNull());
  });

  it("doesn't carry the report dialog's choices into another session", async () => {
    const t1 = incoming(true);
    const t2 = incoming(true);
    t2.incoming!.delegation_id = "h2";
    getMock.mockImplementation(async (id: string) => (id === "T1" ? t1 : t2));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const tree = (id: string) => (
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <HandoffPanel sessionId={id} />
        </MemoryRouter>
      </QueryClientProvider>
    );
    await client.prefetchQuery({ queryKey: ["session-handoffs", "T2"], queryFn: async () => t2 });
    const { rerender } = render(tree("T1"));
    fireEvent.click(await screen.findByTestId("handoff-send-report"));
    fireEvent.click(screen.getByRole("radio", { name: "Couldn't finish" }));
    rerender(tree("T2"));
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
    fireEvent.click(screen.getByTestId("handoff-send-report"));
    expect(screen.getByRole("radio", { name: "Finished" }).getAttribute("aria-checked")).toBe("true");
  });
});

describe("HandoffStartButton", () => {
  it("explains the handoff, starts it from the brief, and closes", async () => {
    vi.mocked(api.createHandoff).mockResolvedValue({ delegation_id: "h9", status: "queued" } as never);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <HandoffStartButton sessionId="S1" />
      </QueryClientProvider>,
    );
    fireEvent.click(screen.getByTestId("handoff-start"));
    expect(screen.getByRole("dialog").textContent).toContain("can't see this conversation");
    const submit = screen.getByTestId("handoff-submit") as HTMLButtonElement;
    expect(submit.disabled).toBe(true);
    fireEvent.change(screen.getByTestId("handoff-brief"), { target: { value: "Write the docs" } });
    fireEvent.click(submit);
    await waitFor(() =>
      expect(api.createHandoff).toHaveBeenCalledWith("S1", { brief: "Write the docs", title: undefined }),
    );
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  });
});

describe("session tree", () => {
  function s(id: string, extra: Partial<SessionSummary> = {}): SessionSummary {
    return {
      id, name: id, project_name: "demo", created_at: "", updated_at: "",
      orchestrator_session_id: null, status: "active", message_count: 0,
      child_count: 0, memory_bank: "", active: false, ...extra,
    };
  }

  it("nests a handed-off session under its origin", () => {
    const ordered = orderSessionsForTree([
      s("T1", { handoff_of: "h1", handoff_origin: "S1" }),
      s("S2"),
      s("S1"),
    ]);
    expect(ordered.map((r) => [r.session.id, r.depth])).toEqual([
      ["S2", 0], ["S1", 0], ["T1", 1],
    ]);
  });

  it("keeps an orphan handed-off session at the top level", () => {
    const ordered = orderSessionsForTree([s("T1", { handoff_of: "h1", handoff_origin: "gone" })]);
    expect(ordered.map((r) => [r.session.id, r.depth])).toEqual([["T1", 0]]);
  });
});
