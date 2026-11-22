/**
 * Pop-out panel store (session-tree spec §5).
 *
 * One tabbed panel beside the main view. "Pop out" opens a tab here and
 * "Dock" moves it back into the main view; both are view-only, they never
 * touch a session or a link (distinct from Detach). The tab list is a
 * per-browser convenience persisted in localStorage: every read and write
 * is guarded, and corrupt or blocked storage yields an empty panel.
 */
import { create } from "zustand";

export const PANEL_STORAGE_KEY = "sweave.panel.v1";

export type PanelTab =
  | { kind: "conversation"; sessionId: string; conversationId: string; label: string }
  | { kind: "session"; sessionId: string; label: string };

export interface PanelState {
  tabs: PanelTab[];
  activeIndex: number;
}

const EMPTY: PanelState = { tabs: [], activeIndex: 0 };

function isTab(v: unknown): v is PanelTab {
  if (!v || typeof v !== "object") return false;
  const t = v as Record<string, unknown>;
  if (typeof t.sessionId !== "string" || typeof t.label !== "string") return false;
  if (t.kind === "session") return true;
  return t.kind === "conversation" && typeof t.conversationId === "string";
}

/** Same tab = same target; the label is display only. */
export function sameTab(a: PanelTab, b: PanelTab): boolean {
  if (a.kind !== b.kind || a.sessionId !== b.sessionId) return false;
  if (a.kind === "session") return true;
  return a.conversationId === (b as typeof a).conversationId;
}

export function loadPanelState(): PanelState {
  try {
    const raw = localStorage.getItem(PANEL_STORAGE_KEY);
    if (!raw) return EMPTY;
    const parsed = JSON.parse(raw) as { tabs?: unknown; activeIndex?: unknown };
    if (!Array.isArray(parsed.tabs) || !parsed.tabs.every(isTab)) return EMPTY;
    const tabs = parsed.tabs as PanelTab[];
    if (tabs.length === 0) return EMPTY;
    const idx = typeof parsed.activeIndex === "number" ? parsed.activeIndex : 0;
    return { tabs, activeIndex: idx >= 0 && idx < tabs.length ? idx : 0 };
  } catch {
    return EMPTY;
  }
}

function save(state: PanelState) {
  try {
    localStorage.setItem(
      PANEL_STORAGE_KEY,
      JSON.stringify({ tabs: state.tabs, activeIndex: state.activeIndex }),
    );
  } catch {
    // Storage is a convenience; the panel works without it.
  }
}

interface PanelStore extends PanelState {
  openTab(tab: PanelTab): void;
  closeTab(index: number): void;
  setActive(index: number): void;
}

export const usePanelStore = create<PanelStore>((set, get) => {
  const commit = (next: PanelState) => {
    set(next);
    save(next);
  };
  return {
    ...loadPanelState(),
    openTab(tab) {
      const { tabs } = get();
      const existing = tabs.findIndex((t) => sameTab(t, tab));
      if (existing >= 0) commit({ tabs, activeIndex: existing });
      else commit({ tabs: [...tabs, tab], activeIndex: tabs.length });
    },
    closeTab(index) {
      const { tabs, activeIndex } = get();
      if (index < 0 || index >= tabs.length) return;
      const next = tabs.filter((_, i) => i !== index);
      let active = activeIndex > index ? activeIndex - 1 : activeIndex;
      if (active >= next.length) active = Math.max(0, next.length - 1);
      commit({ tabs: next, activeIndex: active });
    },
    setActive(index) {
      const { tabs } = get();
      if (index >= 0 && index < tabs.length) commit({ tabs, activeIndex: index });
    },
  };
});

/** The main-view route a tab docks to. */
export function tabRoute(tab: PanelTab): string {
  const s = encodeURIComponent(tab.sessionId);
  return tab.kind === "conversation"
    ? `/chat/${s}/conversations/${encodeURIComponent(tab.conversationId)}`
    : `/chat/${s}`;
}
