/**
 * Settings → Spending → History size (cost pass, 2026-11-29).
 *
 * Pins: empty = the model default (40% of the window, 400k on 1M) and
 * saves null; a number saves as tokens; a value under 1000 or not a
 * whole number is refused before any request.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HistorySettings } from "../Settings";
import { api } from "@/api/client";

vi.mock("@/api/client", () => ({
  api: { getHistorySetting: vi.fn(), putHistorySetting: vi.fn() },
}));
const pushNotification = vi.fn();
vi.mock("@/context/AppProvider", () => ({ useApp: () => ({ pushNotification }) }));

const getSetting = vi.mocked(api.getHistorySetting);
const putSetting = vi.mocked(api.putHistorySetting);

function wrap() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <HistorySettings />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  getSetting.mockResolvedValue({ compact_at_tokens: null, default_share_of_context: 0.4 });
  putSetting.mockResolvedValue({ compact_at_tokens: 150000, default_share_of_context: 0.4 });
});

describe("HistorySettings", () => {
  it("states the default when unset", async () => {
    wrap();
    const field = (await screen.findByTestId("history-compact-at")) as HTMLInputElement;
    expect(field.value).toBe("");
    expect(screen.getByTestId("history-settings").textContent).toContain("400,000");
  });

  it("saves a token count", async () => {
    wrap();
    const field = await screen.findByTestId("history-compact-at");
    fireEvent.change(field, { target: { value: "150000" } });
    fireEvent.click(screen.getByTestId("history-save"));
    await waitFor(() => expect(putSetting).toHaveBeenCalledWith({ compact_at_tokens: 150000 }));
  });

  it("empty saves the default (null)", async () => {
    getSetting.mockResolvedValue({ compact_at_tokens: 200000, default_share_of_context: 0.4 });
    wrap();
    const field = (await screen.findByTestId("history-compact-at")) as HTMLInputElement;
    await waitFor(() => expect(field.value).toBe("200000"));
    fireEvent.change(field, { target: { value: "" } });
    fireEvent.click(screen.getByTestId("history-save"));
    await waitFor(() => expect(putSetting).toHaveBeenCalledWith({ compact_at_tokens: null }));
  });

  it("refuses a bad value without a request", async () => {
    wrap();
    const field = await screen.findByTestId("history-compact-at");
    for (const bad of ["500", "1500.5", "-3"]) {
      fireEvent.change(field, { target: { value: bad } });
      fireEvent.click(screen.getByTestId("history-save"));
      expect(await screen.findByTestId("history-error")).toBeTruthy();
    }
    expect(putSetting).not.toHaveBeenCalled();
  });
});
