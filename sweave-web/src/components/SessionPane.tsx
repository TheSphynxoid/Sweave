/**
 * A session's chat in the pop-out panel: its own runtime, scoped to the
 * session id exactly like the main Chat page (session-tree spec §5).
 */
import { AssistantRuntimeProvider } from "@assistant-ui/react";
import { useSweaveChatRuntime } from "@/lib/chat/useSweaveChatRuntime";
import { ChatActionsContext } from "@/lib/chat/actions";
import { Thread } from "@/components/thread/Thread";

export function SessionPane({ sessionId }: { sessionId: string }) {
  const { runtime, rerun, cancel, undo, redo, mode, setMode, notice, dismissNotice } =
    useSweaveChatRuntime(sessionId);
  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <ChatActionsContext.Provider value={{ rerun, cancel, undo, redo, notice, dismissNotice }}>
        <Thread sessionId={sessionId} mode={mode} onModeChange={setMode} />
      </ChatActionsContext.Provider>
    </AssistantRuntimeProvider>
  );
}
