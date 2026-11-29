/**
 * Provider page (spend limits Task 8): models with rates incl. cache,
 * billing selector, Sweave-measured spend, balance where the provider
 * publishes one. Never shows the key.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ProviderPage } from "@/components/settings/ProviderPage";
import { api } from "@/api/client";
import type { ProviderDetail } from "@/types";

vi.mock("@/api/client", () => ({
  api: { getProvider: vi.fn(), getProviderBalance: vi.fn(), putBilling: vi.fn() },
}));

const getProvider = vi.mocked(api.getProvider);
const getBalance = vi.mocked(api.getProviderBalance);
const putBilling = vi.mocked(api.putBilling);

function detail(over: Partial<ProviderDetail> = {}): ProviderDetail {
  return {
    id: "anthropic", connected: true, via: "sweave", billing: "pay_per_use",
    models: [{
      id: "anthropic/claude-x", context: 200000, max_output: 64000,
      rates: { input: 3, output: 15, cache_read: 0.3, cache_write: 3.75 }, variants: ["high"],
    }],
    spend: { today: 0.5, month: 4.25, all_time: 12, source: "rates" },
    last_allowance: null,
    ...over,
  };
}

function wrap(ui: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(<QueryClientProvider client={client}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  vi.clearAllMocks();
  putBilling.mockResolvedValue({} as never);
});

describe("ProviderPage", () => {
  it("renders rates including cache and no balance for anthropic", async () => {
    getProvider.mockResolvedValue(detail());
    getBalance.mockResolvedValue({ available: false });
    wrap(<ProviderPage providerId="anthropic" />);
    const row = await screen.findByTestId("provider-model-anthropic/claude-x");
    expect(row.textContent).toContain("$3");
    expect(row.textContent).toContain("$15");
    expect(row.textContent).toContain("$0.3");
    expect(row.textContent).toContain("$3.75");
    expect(row.textContent).toContain("200K");
    expect((await screen.findByTestId("provider-balance")).textContent).toContain(
      "Balance not available from this provider",
    );
    expect((await screen.findByTestId("provider-spend")).textContent).toContain("$4.25");
  });

  it("shows an OpenRouter balance", async () => {
    getProvider.mockResolvedValue(detail({ id: "openrouter" }));
    getBalance.mockResolvedValue({ available: true, limit_usd: 20, remaining_usd: 12.5, used_usd: 7.5 });
    wrap(<ProviderPage providerId="openrouter" />);
    expect((await screen.findByTestId("provider-balance")).textContent).toContain("$12.50");
  });

  it("changes the billing type", async () => {
    getProvider.mockResolvedValue(detail());
    getBalance.mockResolvedValue({ available: false });
    wrap(<ProviderPage providerId="anthropic" />);
    const select = (await screen.findByTestId("provider-billing")) as HTMLSelectElement;
    fireEvent.change(select, { target: { value: "subscription" } });
    await waitFor(() => expect(putBilling).toHaveBeenCalledWith("anthropic", "subscription"));
  });

  it("subscription providers say they are not limited", async () => {
    getProvider.mockResolvedValue(detail({ billing: "subscription" }));
    getBalance.mockResolvedValue({ available: false });
    wrap(<ProviderPage providerId="anthropic" />);
    expect(await screen.findByText(/subscription — not limited/)).toBeTruthy();
  });
});
