/**
 * Topbar (M1.9 Step 1, R4.4 polish, consolidated 2026-09-13).
 *
 * Slim statusline: project breadcrumb on the left, theme switcher on
 * the right. Session switching lives ONLY in the sidebar tree, the
 * command palette launcher + connection state live in the sidebar
 * status row — nothing here duplicates them.
 */
import { useApp } from "@/context/AppProvider";
import { ThemeSwitcher } from "@/components/ThemeSwitcher";
import { Menu } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useUIStore } from "@/store/ui";

export function Topbar() {
  const { activeProject, activeSession } = useApp();
  const setNavOpen = useUIStore((s) => s.setNavOpen);

  return (
    <header className="relative z-50 h-14 flex items-center justify-between gap-2 sm:gap-4 border-b border-border bg-topbar/60 text-topbar-foreground backdrop-blur px-4 shadow-sm shadow-black/5 shrink-0">
      <div className="flex items-center gap-2 min-w-0 text-sm">
        <Button
          variant="ghost"
          size="icon"
          className="-ml-2 h-9 w-9 shrink-0 md:hidden"
          aria-label="Open menu"
          data-testid="topbar-menu"
          onClick={() => setNavOpen(true)}
        >
          <Menu size={18} />
        </Button>
        {activeProject ? (
          <span className="font-medium text-foreground truncate max-w-[40ch]">
            {activeProject.name}
          </span>
        ) : (
          <span className="text-muted-foreground">No project selected</span>
        )}
      </div>

      <div
        data-testid="topbar-session-title"
        className="hidden min-w-0 flex-1 truncate px-2 text-center text-sm text-muted-foreground sm:block"
        title={activeSession?.name ?? undefined}
      >
        {activeSession ? activeSession.name : activeProject ? "No active session" : ""}
      </div>

      <div className="flex items-center gap-2">
        <ThemeSwitcher />
      </div>
    </header>
  );
}
