/**
 * SessionUsageBar tests (chat session-detail header).
 *
 * Pins: context/cost/turns pills render the server `display`
 * strings; unknown future items render as generic pills (the
 * extendible contract); the expand toggle reveals per-model limits;
 * stale servers without `display` fall back to local formatting; a
 * failed fetch renders nothing (usage is supplementary, never
 * load-bearing).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SessionUsageBar, fallbackDisplay, fmtTok } from "@/components/thread/SessionUsageBar";
import { api } from "@/api/client";
import type { SessionUsage } from "@/types";

vi.mock("@/api/client", () => ({
  api: { getSessionUsage: vi.fn() },
}));

const handlers = new Map<string, Array<(env: unknown) => void>>();
vi.mock("@/context/WSProvider", () => ({
  useWS: () => ({
    state: "open",
    subscribe: (event: string, handler: (env: unknown) => void) => {
      const list = handlers.get(event) ?? [];
      list.push(handler);
      handlers.set(event, list);
      return () => {
        handlers.set(
          event,
          (handlers.get(event) ?? []).filter((h) => h !== handler),
        );
      };
    },
  }),
}));

const usageMock = vi.mocked(api.getSessionUsage);

function usage(overrides: Partial<SessionUsage> = {}): SessionUsage {
  return {
    session_id: "sess-1",
    turns: 3,
    chat_turns: 2,
    task_turns: 1,
    tokens: { input: 300, output: 60, reasoning: 0, cache_read: 0, cache_write: 0, context_input: 245_000 },
    price: { estimated_cost: 0.0234, cost_source: "rates", unpriced: false, free: false },
    context: {
      used: 245_000,
      limit: 1_000_000,
      model: "prov/m",
      pct: 0.245,
      per_model: [
        { model: "prov/m", turns: 2, input: 200, output: 40, context_used: 245_000, context_limit: 1_000_000, context_pct: 0.245 },
        { model: "prov/other", turns: 1, input: 100, output: 20, context_used: 50_000, context_limit: 200_000, context_pct: 0.25 },
      ],
    },
    by_model: [
      { model: "prov/m", turns: 2, input: 200, output: 40, context_used: 245_000, context_limit: 1_000_000, context_pct: 0.245, estimated_cost: 0.02, unpriced: false },
      { model: "prov/other", turns: 1, input: 100, output: 20, context_used: 50_000, context_limit: 200_000, context_pct: 0.25, estimated_cost: 0.0034, unpriced: false },
    ],
    prompt_composition: {
      delegation_id: "chat-1",
      sections: [
        { key: "memory_chars", label: "Memory", chars: 600, pct: 0.6 },
        { key: "user_chars", label: "User message", chars: 200, pct: 0.2 },
        { key: "synthesis_chars", label: "Synthesis", chars: 200, pct: 0.2 },
      ],
      total_chars: 1000,
      dropped: { Memory: 2 },
    },
    tools: {
      total_calls: 3,
      total_errors: 1,
      output_chars: 1000,
      by_tool: [
        { tool: "read", calls: 1, errors: 0, output_chars: 800, share: 0.8 },
        { tool: "bash", calls: 1, errors: 0, output_chars: 200, share: 0.2 },
        { tool: "edit", calls: 1, errors: 1, output_chars: 0, share: 0 },
      ],
    },
    items: [
      { key: "context", label: "Context", value: 245_000, display: "245K/1.0M", hint: "peak live context", tone: "default" },
      { key: "cost", label: "Cost", value: 0.0234, display: "$0.0234", hint: "estimated from rates", tone: "default" },
      { key: "turns", label: "Turns", value: 3, display: "3", hint: "2 chat · 1 task", tone: "default" },
    ],
    generated_at: "2026-09-20T10:00:00",
    ...overrides,
  };
}

function renderBar(sessionId: string | null = "sess-1") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SessionUsageBar sessionId={sessionId} />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  handlers.clear();
});

describe("SessionUsageBar", () => {
  it("renders the context, cost and turns pills", async () => {
    usageMock.mockResolvedValue(usage());
    renderBar();
    await waitFor(() => expect(screen.getByTestId("session-usage-context")).toBeTruthy());
    expect(screen.getByTestId("session-usage-context").textContent).toContain("245K/1.0M");
    expect(screen.getByTestId("session-usage-cost").textContent).toContain("$0.0234");
    expect(screen.getByTestId("session-usage-turns").textContent).toContain("3");
  });

  it("renders unknown future items as generic pills (extendible)", async () => {
    const u = usage({
      items: [
        ...usage().items,
        { key: "memory", label: "Memory", value: 12, display: "12 entries", hint: "bank rows", tone: "default" },
      ],
    });
    usageMock.mockResolvedValue(u);
    renderBar();
    await waitFor(() => expect(screen.getByTestId("session-usage-item-memory")).toBeTruthy());
    expect(screen.getByTestId("session-usage-item-memory").textContent).toContain("12 entries");
  });

  it("expand reveals per-model limits", async () => {
    usageMock.mockResolvedValue(usage());
    renderBar();
    await waitFor(() => expect(screen.getByTestId("session-usage-expand")).toBeTruthy());
    fireEvent.click(screen.getByTestId("session-usage-expand"));
    await waitFor(() => expect(screen.getByTestId("session-usage-models")).toBeTruthy());
    expect(screen.getByTestId("session-usage-model-prov/m").textContent).toContain("245K/1.0M");
    expect(screen.getByTestId("session-usage-model-prov/other").textContent).toContain("50K/200K");
  });

  it("renders nothing when the fetch fails", async () => {
    usageMock.mockRejectedValue(new Error("boom"));
    const { container } = renderBar();
    await waitFor(() => {
      expect(usageMock).toHaveBeenCalled();
      expect(container.querySelector('[data-testid="session-usage-bar"]')).toBeNull();
    });
  });

  it("renders nothing without a session", () => {
    const { container } = renderBar(null);
    expect(container.querySelector('[data-testid="session-usage-bar"]')).toBeNull();
    expect(usageMock).not.toHaveBeenCalled();
  });

  it("falls back to local formatting on stale servers (no display)", () => {
    const u = usage();
    const noDisplay = {
      ...u,
      items: u.items.map((i) => ({ ...i, display: null })),
    };
    expect(fallbackDisplay(noDisplay.items[0], noDisplay)).toBe("245K/1.0M");
    expect(fallbackDisplay(noDisplay.items[1], noDisplay)).toBe("$0.0234");
    expect(fallbackDisplay(noDisplay.items[2], noDisplay)).toBe("3");
    expect(fmtTok(245_000)).toBe("245K");
    expect(fmtTok(1_000_000)).toBe("1.0M");
  });

  it("subscribes to message.added + delegation.status_changed", async () => {
    usageMock.mockResolvedValue(usage());
    renderBar();
    await waitFor(() => expect(screen.getByTestId("session-usage-context")).toBeTruthy());
    expect(handlers.has("message.added")).toBe(true);
    expect(handlers.has("delegation.status_changed")).toBe(true);
  });

  async function openDetails() {
    usageMock.mockResolvedValue(usage());
    renderBar();
    await waitFor(() => expect(screen.getByTestId("session-usage-expand")).toBeTruthy());
    fireEvent.click(screen.getByTestId("session-usage-expand"));
    await waitFor(() => expect(screen.getByTestId("session-usage-detail")).toBeTruthy());
  }

  it("details show prompt composition with shares + dropped notes", async () => {
    await openDetails();
    expect(screen.getByTestId("detail-composition-bar")).toBeTruthy();
    const memory = screen.getByTestId("detail-composition-row-memory_chars");
    expect(memory.textContent).toContain("Memory");
    expect(memory.textContent).toContain("60.0%");
    expect(screen.getByTestId("detail-composition-dropped").textContent).toContain("Memory ×2");
  });

  it("details show token totals with the peak-context note", async () => {
    await openDetails();
    expect(screen.getByTestId("detail-tokens-row-input").textContent).toContain("300");
    expect(screen.getByTestId("session-usage-detail").textContent).toContain("Peak live context");
  });

  it("details show tool-call shares with errors flagged", async () => {
    await openDetails();
    const read = screen.getByTestId("detail-tools-row-read");
    expect(read.textContent).toContain("80.0%");
    expect(screen.getByTestId("detail-tools-row-edit").textContent).toContain("✕1");
  });

  it("details show cost total + per-model rows", async () => {
    await openDetails();
    expect(screen.getByTestId("detail-cost-total").textContent).toContain("$0.0234");
    expect(screen.getByTestId("detail-cost-row-prov/m").textContent).toContain("$0.0200");
  });

  it("stale servers degrade each breakdown section honestly", async () => {
    const u = usage();
    delete (u as Partial<typeof u>).prompt_composition;
    delete (u as Partial<typeof u>).tools;
    usageMock.mockResolvedValue(u);
    renderBar();
    await waitFor(() => expect(screen.getByTestId("session-usage-expand")).toBeTruthy());
    fireEvent.click(screen.getByTestId("session-usage-expand"));
    await waitFor(() => expect(screen.getByTestId("session-usage-detail")).toBeTruthy());
    expect(screen.getByTestId("detail-composition-empty")).toBeTruthy();
    expect(screen.getByTestId("detail-tools-empty")).toBeTruthy();
  });
});
