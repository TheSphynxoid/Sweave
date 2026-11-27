/**
 * Phone layout (UI pass 2026-11-27): below `md` the sidebar is a drawer.
 * The topbar's menu button opens it; the backdrop, Escape, the close
 * button and navigating all close it. jsdom applies no CSS, so these
 * assert the state the classes are keyed on, not pixel visibility.
 */
import { describe, it, expect, vi, beforeEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter, useNavigate } from "react-router-dom";
import { Sidebar } from "@/components/Sidebar";
import { Topbar } from "@/components/Topbar";
import { useUIStore } from "@/store/ui";

vi.mock("@/context/WSProvider", () => ({ useWS: () => ({ state: "open" }) }));
vi.mock("@/context/AppProvider", () => ({
  useApp: () => ({ activeProject: { name: "demo" }, activeSession: null }),
}));
vi.mock("@/components/ProjectSessionTree", () => ({ ProjectSessionTree: () => null }));
vi.mock("@/components/ThemeSwitcher", () => ({ ThemeSwitcher: () => null }));

let navigate: (to: string) => void = () => {};
function NavProbe() {
  navigate = useNavigate();
  return null;
}

function renderShell() {
  return render(
    <MemoryRouter initialEntries={["/chat"]}>
      <NavProbe />
      <Sidebar />
      <Topbar />
    </MemoryRouter>,
  );
}

describe("sidebar drawer", () => {
  beforeEach(() => useUIStore.setState({ navOpen: false }));

  it("is closed by default: no backdrop, the aside is hidden below md", () => {
    renderShell();
    expect(screen.queryByTestId("sidebar-backdrop")).toBeNull();
    expect(screen.getByTestId("sidebar").className).toMatch(/(^|\s)hidden(\s|$)/);
    expect(screen.getByTestId("sidebar").className).toContain("md:flex");
  });

  it("the menu button opens it over the page, full width", () => {
    renderShell();
    fireEvent.click(screen.getByTestId("topbar-menu"));
    expect(screen.getByTestId("sidebar-backdrop")).toBeTruthy();
    const cls = screen.getByTestId("sidebar").className;
    expect(cls).toContain("fixed");
    expect(cls).toContain("w-64");
    expect(screen.getByLabelText("Close menu")).toBeTruthy();
  });

  it("the backdrop, Escape and the close button each close it", () => {
    renderShell();
    fireEvent.click(screen.getByTestId("topbar-menu"));
    fireEvent.click(screen.getByTestId("sidebar-backdrop"));
    expect(useUIStore.getState().navOpen).toBe(false);

    fireEvent.click(screen.getByTestId("topbar-menu"));
    fireEvent.keyDown(window, { key: "Escape" });
    expect(useUIStore.getState().navOpen).toBe(false);

    fireEvent.click(screen.getByTestId("topbar-menu"));
    fireEvent.click(screen.getByLabelText("Close menu"));
    expect(useUIStore.getState().navOpen).toBe(false);
  });

  it("navigating closes it", () => {
    renderShell();
    fireEvent.click(screen.getByTestId("topbar-menu"));
    act(() => navigate("/stats"));
    expect(useUIStore.getState().navOpen).toBe(false);
  });
});
