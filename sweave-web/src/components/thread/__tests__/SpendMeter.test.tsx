/**
 * Session spend meter (spend limits Task 8).
 *
 * Pins: run and global figures from the session spend endpoint; the
 * arm toggle and override PATCH the session; a negative override is
 * refused before any request; the halt banner shows whatever the
 * meter's visibility; hiding hides the chip only. The controls panel is
 * mounted directly — a bare Radix popover hangs jsdom (docs/GOTCHAS.md);
 * the popover shell was checked in the browser (live check, Task 9).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { SpendControls, SpendMeter, SpendHaltBanner, fmtUsd } from "@/components/thread/SpendMeter";
import { api } from "@/api/client";
import type { SessionSpend } from "@/types";

vi.mock("@/api/client", () => ({
  api: { getSessionSpend: vi.fn(), patchSessionSpend: vi.fn() },
}));
vi.mock("@/context/WSProvider", () => ({
  useWS: () => ({ state: "open", subscribe: () => () => {} }),
}));

const getSpend = vi.mocked(api.getSessionSpend);
const patch = vi.mocked(api.patchSessionSpend);

function spend(over: Partial<SessionSpend> = {}): SessionSpend {
  return {
    run: { chain_root_id: "c1", spent_usd: 0.42, limit_usd: 2, armed: true, waiting: false },
    global: {
      limit_usd: 10, period: "month", reset_at: null, window_start: "2026-11-01T00:00:00",
      spent_usd: 3.5, subscription_usd: 1, warn_at: 0.8, halted: false,
    },
    meter_visible: true,
    run_limit_armed: null,
    run_limit_override_usd: null,
    ...over,
  };
}

function wrap(ui: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  vi.clearAllMocks();
  patch.mockResolvedValue({});
});

describe("SpendMeter", () => {
  it("shows the run and global figures", async () => {
    getSpend.mockResolvedValue(spend());
    wrap(<SpendMeter sessionId="s1" />);
    const chip = await screen.findByTestId("spend-meter");
    expect(chip.textContent).toContain("$0.42 / $2.00");
    expect(chip.textContent).toContain("$3.50 / $10.00");
  });

  it("arm toggle patches the session", async () => {
    wrap(<SpendControls sessionId="s1" data={spend()} />);
    fireEvent.click(await screen.findByTestId("spend-arm"));
    await waitFor(() => expect(patch).toHaveBeenCalledWith("s1", { run_limit_armed: false }));
  });

  it("refuses a negative override without a request", async () => {
    wrap(<SpendControls sessionId="s1" data={spend()} />);
    const input = (await screen.findByTestId("spend-override")) as HTMLInputElement;
    fireEvent.change(input, { target: { value: "-1" } });
    fireEvent.click(await screen.findByTestId("spend-override-save"));
    expect(await screen.findByTestId("spend-override-error")).toBeTruthy();
    expect(patch).not.toHaveBeenCalled();
    fireEvent.change(input, { target: { value: "1.5" } });
    fireEvent.click(await screen.findByTestId("spend-override-save"));
    await waitFor(() => expect(patch).toHaveBeenCalledWith("s1", { run_limit_override_usd: 1.5 }));
  });

  it("hidden meter shows only a show button", async () => {
    getSpend.mockResolvedValue(spend({ meter_visible: false }));
    wrap(<SpendMeter sessionId="s1" />);
    fireEvent.click(await screen.findByTestId("spend-show"));
    await waitFor(() => expect(patch).toHaveBeenCalledWith("s1", { spend_meter_visible: true }));
    expect(screen.queryByTestId("spend-meter")).toBeNull();
  });

  it("waiting and unpriced states", async () => {
    getSpend.mockResolvedValue(spend({
      run: { chain_root_id: "c1", spent_usd: 2.1, limit_usd: 2, armed: true, waiting: true },
    }));
    wrap(<SpendMeter sessionId="s1" />);
    expect((await screen.findByTestId("spend-meter")).textContent).toContain("waiting for you");
    expect(fmtUsd(null)).toBe("unpriced");
  });
});

describe("SpendHaltBanner", () => {
  it("renders while halted, even with the meter hidden", async () => {
    const g = spend().global;
    getSpend.mockResolvedValue(spend({ meter_visible: false, global: { ...g, spent_usd: 10, halted: true } }));
    wrap(<SpendHaltBanner sessionId="s1" />);
    expect((await screen.findByTestId("spend-halt-banner")).textContent).toContain(
      "Global spending limit reached",
    );
  });

  it("renders nothing when not halted", async () => {
    getSpend.mockResolvedValue(spend());
    wrap(<SpendHaltBanner sessionId="s1" />);
    await waitFor(() => expect(getSpend).toHaveBeenCalled());
    expect(screen.queryByTestId("spend-halt-banner")).toBeNull();
  });
});
