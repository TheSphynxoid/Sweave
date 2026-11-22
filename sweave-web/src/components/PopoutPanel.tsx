/**
 * The one pop-out panel (session-tree spec §5): a tab strip plus the active
 * tab's body. Dock moves the tab into the main view and closes it here.
 * View only: it never changes a session or a hand-off link.
 */
import { useNavigate } from "react-router-dom";
import { PanelRightClose, X } from "lucide-react";
import { tabRoute, usePanelStore } from "@/store/panel";
import { ConversationView } from "@/pages/conversation/ConversationView";
import { SessionPane } from "@/components/SessionPane";
import { cn } from "@/utils/cn";

export function PopoutPanel() {
  const { tabs, activeIndex, closeTab, setActive } = usePanelStore();
  const navigate = useNavigate();
  if (tabs.length === 0) return null;
  const active = tabs[activeIndex] ?? tabs[0];
  const dock = () => {
    navigate(tabRoute(active));
    closeTab(tabs.indexOf(active));
  };
  return (
    <aside
      data-testid="popout-panel"
      className="flex w-[28rem] max-w-[45vw] shrink-0 flex-col border-l border-border bg-background"
    >
      <div className="flex items-center gap-1 border-b border-border px-1.5 py-1">
        <div role="tablist" className="flex min-w-0 flex-1 gap-1 overflow-x-auto scrollbar-thin">
          {tabs.map((t, i) => (
            <div
              key={`${t.kind}:${t.sessionId}:${t.kind === "conversation" ? t.conversationId : ""}`}
              className={cn(
                "flex shrink-0 items-center rounded-md text-xs",
                t === active ? "bg-muted text-foreground" : "text-muted-foreground hover:bg-muted/60",
              )}
            >
              <button
                type="button"
                role="tab"
                aria-selected={t === active}
                onClick={() => setActive(i)}
                className="max-w-[10rem] truncate px-2 py-1"
              >
                {t.label}
              </button>
              <button
                type="button"
                aria-label={`Close ${t.label}`}
                onClick={() => closeTab(i)}
                className="grid h-5 w-5 place-items-center rounded hover:text-foreground"
              >
                <X size={11} />
              </button>
            </div>
          ))}
        </div>
        <button
          type="button"
          aria-label={`Dock ${active.label}`}
          title="Dock: open in the main view"
          onClick={dock}
          className="grid h-6 w-6 shrink-0 place-items-center rounded text-muted-foreground hover:bg-muted hover:text-foreground"
        >
          <PanelRightClose size={13} />
        </button>
      </div>
      <div className="min-h-0 flex-1 overflow-auto">
        {active.kind === "conversation" ? (
          <ConversationView
            key={`${active.sessionId}:${active.conversationId}`}
            sessionId={active.sessionId}
            conversationId={active.conversationId}
            showPopOut={false}
          />
        ) : (
          <SessionPane key={active.sessionId} sessionId={active.sessionId} />
        )}
      </div>
    </aside>
  );
}
