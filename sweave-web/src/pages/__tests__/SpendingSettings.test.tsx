/**
 * Settings → Spending (spend limits Task 8): global limit, period,
 * warn threshold, default per-run limit, the manual Reset, and the
 * plain statement of the overshoot.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SpendingSettings } from "../Settings";
import { api } from "@/api/client";
import type { SpendStatus } from "@/types";

vi.mock("@/api/client", () => ({
  api: { getSpendStatus: vi.fn(), putSpendConfig: vi.fn(), resetSpend: vi.fn() },
}));
const pushNotification = vi.fn();
vi.mock("@/context/AppProvider", () => ({ useApp: () => ({ pushNotification }) }));

const getStatus = vi.mocked(api.getSpendStatus);
const putConfig = vi.mocked(api.putSpendConfig);
const reset = vi.mocked(api.resetSpend);

function status(period: "day" | "month" | "manual" = "month"): SpendStatus {
  return {
    global: {
      limit_usd: 10, period, reset_at: null, window_start: "2026-11-01T00:00:00",
      spent_usd: 3.5, subscription_usd: 1, warn_at: 0.8, halted: false,
    },
    per_run_default_usd: null,
    billing: { anthropic: "pay_per_use", "opencode-go": "subscription" },
  };
}

function wrap() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <SpendingSettings />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  putConfig.mockResolvedValue(status());
  reset.mockResolvedValue(status("manual"));
});

describe("SpendingSettings", () => {
  it("saves the limit and period", async () => {
    getStatus.mockResolvedValue(status());
    wrap();
    const limit = (await screen.findByTestId("spend-global-limit")) as HTMLInputElement;
    fireEvent.change(limit, { target: { value: "25" } });
    fireEvent.change(screen.getByTestId("spend-period"), { target: { value: "day" } });
    fireEvent.click(screen.getByTestId("spend-save"));
    await waitFor(() =>
      expect(putConfig).toHaveBeenCalledWith({
        global: { limit_usd: 25, period: "day", warn_at: 0.8 },
        per_run: { limit_usd: null },
      }),
    );
  });

  it("an empty limit means no limit; a negative one is refused", async () => {
    getStatus.mockResolvedValue(status());
    wrap();
    const limit = (await screen.findByTestId("spend-global-limit")) as HTMLInputElement;
    fireEvent.change(limit, { target: { value: "-3" } });
    fireEvent.click(screen.getByTestId("spend-save"));
    expect(await screen.findByTestId("spend-error")).toBeTruthy();
    expect(putConfig).not.toHaveBeenCalled();
    fireEvent.change(limit, { target: { value: "" } });
    fireEvent.click(screen.getByTestId("spend-save"));
    await waitFor(() =>
      expect(putConfig).toHaveBeenCalledWith(
        expect.objectContaining({ global: expect.objectContaining({ limit_usd: null }) }),
      ),
    );
  });

  it("shows Reset only for the manual period", async () => {
    getStatus.mockResolvedValue(status("month"));
    const { unmount } = wrap();
    await screen.findByTestId("spend-global-limit");
    expect(screen.queryByTestId("spend-reset")).toBeNull();
    unmount();
    getStatus.mockResolvedValue(status("manual"));
    wrap();
    fireEvent.click(await screen.findByTestId("spend-reset"));
    await waitFor(() => expect(reset).toHaveBeenCalled());
  });

  it("states the overshoot plainly", async () => {
    getStatus.mockResolvedValue(status());
    wrap();
    expect(await screen.findByText(/spend can land slightly past the limit/)).toBeTruthy();
    expect(screen.getByTestId("spend-window").textContent).toContain("$3.50");
  });
});
