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
import { HandoffPanel } from "@/components/thread/HandoffPanel";
import { orderSessionsForTree } from "@/components/ProjectSessionTree";
import { api } from "@/api/client";
import type { SessionHandoffs, SessionSummary } from "@/types";

vi.mock("@/api/client", () => ({
  api: {
    getSessionHandoffs: vi.fn(),
    reportHandoff: vi.fn(),
    createHandoff: vi.fn(),
    cancelHandoff: vi.fn(),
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
      "Docs written and linked", "README updated", "feat/docs", "Publish now?", "completed",
    ]) {
      expect(card.textContent).toContain(text);
    }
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
