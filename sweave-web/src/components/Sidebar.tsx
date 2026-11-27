/**
 * Sidebar (M1.9 Step 1, R4.1 Step 2, R4.4 polish, consolidated 2026-09-13).
 *
 * Agent-shell nav, top to bottom: brand header + collapse toggle, the
 * primary nav (one list — Chat / Children / Plan / Stats / Memory /
 * Agents / Settings), then the project/session tree owning ALL leftover height
 * (the sole session-switching surface), then a pinned status row with
 * the command-palette launcher + connection dot. The slim topbar keeps
 * only the project breadcrumb + theme switcher, so nothing here
 * duplicates it. Active items get a left accent bar (expanded) or a
 * filled chip (collapsed).
 *
 * Nav items are deliberately SEPARATE rounded buttons with a small gap
 * (space-y-1) rather than a margin-less connected toolbar — that is the
 * shadcn / agent-UI convention and reads cleaner at 36px height.
 *
 * Below the md breakpoint (a phone) the rail would eat most of the
 * screen, so the sidebar is a drawer instead: hidden until the topbar's
 * menu button sets `navOpen`, drawn over the page with a backdrop, and
 * closed again by navigating, the backdrop, or Escape.
 */
import { NavLink, useLocation } from "react-router-dom";
import { type LucideIcon } from "lucide-react";
import {
  MessageSquare,
  Network,
  ListTodo,
  BarChart3,
  Brain,
  Users,
  Settings,
  ChevronLeft,
  ChevronRight,
  Command,
  X,
} from "lucide-react";
import { useEffect, useState } from "react";
import { cn } from "@/utils/cn";
import { useWS } from "@/context/WSProvider";
import { useUIStore } from "@/store/ui";
import { ProjectSessionTree } from "./ProjectSessionTree";
import { Kbd } from "@/components/ui/kbd";
import { Button } from "@/components/ui/button";

const NAV = [
  { to: "/chat", label: "Chat", icon: MessageSquare },
  { to: "/children", label: "Children", icon: Network },
  // TRACKING_PLAN Phase A: the plan board sits with the main nav
  // (same weight as Chat/Children, per the 2026-09-11 ruling).
  { to: "/plan", label: "Plan", icon: ListTodo },
  // Usage ledger: local telemetry over records + traces.
  { to: "/stats", label: "Stats", icon: BarChart3 },
  { to: "/memory", label: "Memory", icon: Brain },
  { to: "/agents", label: "Agents", icon: Users },
  { to: "/settings", label: "Settings", icon: Settings },
] as const;

type NavItemDef = { to: string; label: string; icon: LucideIcon };

function NavItem({ item, collapsed }: { item: NavItemDef; collapsed?: boolean }) {
  const location = useLocation();
  const active = location.pathname === item.to || location.pathname.startsWith(item.to);
  const Icon = item.icon;

  if (collapsed) {
    return (
      <NavLink
        to={item.to}
        title={item.label}
        aria-label={item.label}
        data-testid={`nav-${item.to.slice(1)}`}
        className={cn(
          "grid h-10 w-10 place-items-center rounded-lg transition-colors mx-auto",
          "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40",
          active
            ? "bg-primary/10 text-primary"
            : "text-muted-foreground hover:bg-muted hover:text-foreground",
        )}
      >
        <Icon size={18} className="shrink-0" />
      </NavLink>
    );
  }

  return (
    <NavLink
      to={item.to}
      data-testid={`nav-${item.to.slice(1)}`}
      className={cn(
        "group relative flex h-9 items-center gap-3 rounded-lg pl-4 pr-3 text-sm font-medium transition-colors",
        "focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/40",
        active
          ? "bg-primary/10 text-primary"
          : "text-muted-foreground hover:bg-muted hover:text-foreground",
      )}
    >
      {active && (
        <span className="absolute left-0.5 top-1/2 h-5 w-0.5 -translate-y-1/2 rounded-full bg-primary" />
      )}
      <Icon size={17} className="shrink-0" />
      <span className="flex-1 truncate">{item.label}</span>
    </NavLink>
  );
}

export function Sidebar() {
  const [rail, setRail] = useState(true);
  const { state: wsState } = useWS();
  const setCommandOpen = useUIStore((s) => s.setCommandOpen);
  const navOpen = useUIStore((s) => s.navOpen);
  const setNavOpen = useUIStore((s) => s.setNavOpen);
  const location = useLocation();
  // The drawer is always the full sidebar; the rail toggle is desktop's.
  const open = rail || navOpen;

  useEffect(() => {
    setNavOpen(false);
  }, [location.pathname, setNavOpen]);

  useEffect(() => {
    if (!navOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setNavOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [navOpen, setNavOpen]);

  const connClass =
    wsState === "open"
      ? "bg-emerald-500"
      : wsState === "reconnecting" || wsState === "connecting"
        ? "bg-amber-500"
        : "bg-rose-500";

  return (
    <>
    {navOpen && (
      <div
        data-testid="sidebar-backdrop"
        className="fixed inset-0 z-[55] bg-black/40 md:hidden"
        onClick={() => setNavOpen(false)}
      />
    )}
    <aside
      data-testid="sidebar"
      className={cn(
        "min-h-0 flex-col overflow-hidden border-r border-border bg-sidebar text-sidebar-foreground transition-[width] duration-200 ease-in-out md:static md:z-auto md:flex md:shadow-none",
        navOpen ? "fixed inset-y-0 left-0 z-[60] flex shadow-xl" : "hidden",
        open ? "w-64" : "w-[4.5rem]",
      )}
    >
      <div className="flex items-center justify-between h-14 px-3 border-b border-border shrink-0">
        {open ? (
          <div className="flex items-center gap-2 overflow-hidden">
            <div className="grid h-7 w-7 place-items-center rounded-md bg-primary text-primary-foreground font-bold text-sm shrink-0">
              S
            </div>
            <span className="text-base font-semibold tracking-tight truncate">Sweave</span>
          </div>
        ) : (
          <div className="mx-auto grid h-7 w-7 place-items-center rounded-md bg-primary text-primary-foreground font-bold text-sm">
            S
          </div>
        )}
        {navOpen ? (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 shrink-0"
            aria-label="Close menu"
            onClick={() => setNavOpen(false)}
          >
            <X size={16} />
          </Button>
        ) : (
          <Button
            variant="ghost"
            size="icon"
            className="h-7 w-7 shrink-0"
            aria-label={open ? "Collapse sidebar" : "Expand sidebar"}
            onClick={() => setRail(!rail)}
          >
            {open ? <ChevronLeft size={16} /> : <ChevronRight size={16} />}
          </Button>
        )}
      </div>

      {/* Primary nav first (single list, most-used on top), then the
          project/session tree owning ALL leftover height (min-h-0 so it
          can shrink) and scrolling internally — the nav + status rows
          stay pinned instead of being pushed out of the viewport. */}
      <nav aria-label="Primary" className="shrink-0 space-y-1 px-3 py-3">
        {NAV.map((item) => (
          <NavItem key={item.to} item={item} collapsed={!open} />
        ))}
      </nav>

      {open && (
        <div className="flex min-h-0 flex-1 flex-col border-y border-border p-3 pb-2">
          <ProjectSessionTree />
        </div>
      )}

      <div className={cn("p-3 space-y-2", !open && "flex flex-col items-center")}>
        <Button
          variant="outline"
          onClick={() => setCommandOpen(true)}
          data-testid="command-palette-trigger"
          className={cn(
            "w-full justify-start gap-2 text-sm text-muted-foreground",
            !open && "w-10 justify-center px-0",
          )}
          title="Command palette"
        >
          <Command size={15} />
          {open && (
            <>
              <span className="flex-1 text-left">Command</span>
              <Kbd>⌘K</Kbd>
            </>
          )}
        </Button>
        <div
          className={cn(
            "flex items-center gap-2 px-1 text-xs text-muted-foreground",
            !open && "flex-col gap-1 px-0",
          )}
        >
          <span className={cn("w-2 h-2 rounded-full shrink-0", connClass)} />
          {open ? (
            <span className="capitalize">
              {wsState === "open" ? "Connected" : wsState}
            </span>
          ) : (
            <span className="sr-only">
              {wsState === "open" ? "Connected" : wsState}
            </span>
          )}
        </div>
      </div>
    </aside>
    </>
  );
}
