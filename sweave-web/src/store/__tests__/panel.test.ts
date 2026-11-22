/**
 * Pop-out panel store (session-tree spec §5): one tabbed panel, persisted
 * per browser; storage is a convenience, never a requirement.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";
import { PANEL_STORAGE_KEY, usePanelStore, type PanelTab } from "@/store/panel";

const conv = (id: string): PanelTab => ({
  kind: "conversation",
  sessionId: "s1",
  conversationId: id,
  label: `backend ${id}`,
});

function reset() {
  usePanelStore.setState({ tabs: [], activeIndex: 0 });
}

beforeEach(() => {
  localStorage.clear();
  reset();
});

afterEach(() => {
  vi.restoreAllMocks();
});

describe("panel store", () => {
  it("panel store opens, focuses duplicates, closes and persists", () => {
    const s = usePanelStore.getState();
    s.openTab(conv("a"));
    s.openTab({ kind: "session", sessionId: "s2", label: "sub" });
    expect(usePanelStore.getState().activeIndex).toBe(1);
    usePanelStore.getState().openTab({ ...conv("a"), label: "renamed" });
    expect(usePanelStore.getState().tabs).toHaveLength(2);
    expect(usePanelStore.getState().activeIndex).toBe(0);
    const stored = JSON.parse(localStorage.getItem(PANEL_STORAGE_KEY) ?? "{}");
    expect(stored.tabs).toHaveLength(2);
    usePanelStore.getState().closeTab(0);
    expect(usePanelStore.getState().tabs.map((t) => t.kind)).toEqual(["session"]);
    expect(usePanelStore.getState().activeIndex).toBe(0);
    usePanelStore.getState().closeTab(0);
    expect(usePanelStore.getState().tabs).toEqual([]);
    expect(JSON.parse(localStorage.getItem(PANEL_STORAGE_KEY) ?? "{}").tabs).toEqual([]);
  });

  it("panel store survives throwing and corrupt storage", async () => {
    localStorage.setItem(PANEL_STORAGE_KEY, "{not json");
    const { loadPanelState } = await import("@/store/panel");
    expect(loadPanelState()).toEqual({ tabs: [], activeIndex: 0 });
    localStorage.setItem(PANEL_STORAGE_KEY, JSON.stringify({ tabs: [{ kind: "bogus" }], activeIndex: 9 }));
    expect(loadPanelState()).toEqual({ tabs: [], activeIndex: 0 });
    vi.spyOn(Storage.prototype, "getItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(loadPanelState()).toEqual({ tabs: [], activeIndex: 0 });
    expect(() => usePanelStore.getState().openTab(conv("b"))).not.toThrow();
    expect(usePanelStore.getState().tabs).toHaveLength(1);
  });
});
