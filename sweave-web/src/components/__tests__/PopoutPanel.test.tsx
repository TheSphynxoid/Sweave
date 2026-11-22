/**
 * Pop-out panel: tabs, close, and Dock (session-tree spec §5).
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import { PopoutPanel } from "@/components/PopoutPanel";
import { usePanelStore } from "@/store/panel";

const navigate = vi.fn();
vi.mock("react-router-dom", () => ({ useNavigate: () => navigate }));

vi.mock("@/pages/conversation/ConversationView", () => ({
  ConversationView: ({ conversationId }: { conversationId: string }) => (
    <div data-testid="conversation-view">{conversationId}</div>
  ),
}));
vi.mock("@/components/SessionPane", () => ({
  SessionPane: ({ sessionId }: { sessionId: string }) => (
    <div data-testid="session-pane">{sessionId}</div>
  ),
}));

beforeEach(() => {
  vi.clearAllMocks();
  localStorage.clear();
  usePanelStore.setState({ tabs: [], activeIndex: 0 });
});

describe("PopoutPanel", () => {
  it("renders nothing without tabs", () => {
    const { container } = render(<PopoutPanel />);
    expect(container.innerHTML).toBe("");
  });

  it("PopoutPanel docks by navigating and closing the tab", () => {
    usePanelStore.getState().openTab({
      kind: "conversation", sessionId: "s1", conversationId: "eng_a", label: "backend",
    });
    usePanelStore.getState().openTab({ kind: "session", sessionId: "s2", label: "sub" });
    render(<PopoutPanel />);
    expect(screen.getByTestId("session-pane").textContent).toBe("s2");
    fireEvent.click(screen.getByRole("tab", { name: "backend" }));
    expect(screen.getByTestId("conversation-view").textContent).toBe("eng_a");
    fireEvent.click(screen.getByRole("button", { name: "Dock backend" }));
    expect(navigate).toHaveBeenCalledWith("/chat/s1/conversations/eng_a");
    expect(usePanelStore.getState().tabs.map((t) => t.label)).toEqual(["sub"]);
    fireEvent.click(screen.getByRole("button", { name: "Dock sub" }));
    expect(navigate).toHaveBeenLastCalledWith("/chat/s2");
    expect(usePanelStore.getState().tabs).toEqual([]);
  });

  it("closes a tab without navigating", () => {
    usePanelStore.getState().openTab({ kind: "session", sessionId: "s2", label: "sub" });
    render(<PopoutPanel />);
    fireEvent.click(screen.getByRole("button", { name: "Close sub" }));
    expect(navigate).not.toHaveBeenCalled();
    expect(usePanelStore.getState().tabs).toEqual([]);
  });
});
