/**
 * Chat-level actions beyond append (edit + resend / retry).
 *
 * `useSweaveChatRuntime` provides these alongside the assistant-ui
 * runtime; `Thread` consumes them via context so message components
 * stay decoupled from the hook. Null outside a live chat session
 * (e.g. the dev lab) — consumers must guard.
 */
import { createContext, useContext } from "react";

export interface ChatActions {
  /**
   * Re-run the turn starting at a user message. `content` set =
   * edit + resend; omitted = retry the same text. Optimistic
   * (supersede flags + content swap apply instantly); the WS events
   * for the new turn drive the rest.
   */
  rerun: (messageId: string, content?: string) => void;
  /**
   * Stop the live turn (Stop button). Fire-and-forget: the server
   * cancels the subtree and persists the partial reply as a
   * `cancelled` bubble; the WS events settle the thread. A raced
   * double-tap 404s server-side and is swallowed here.
   */
  cancel: () => void;
  undo: (messageId: string) => Promise<{ prompt?: string } | void>;
  redo: () => Promise<void>;
  /**
   * Stale-revision notice: the server rejected a command as
   * out-of-order and the thread was refetched to its authoritative
   * state. Rendered above the composer; dismissed by the user.
   */
  notice: string | null;
  dismissNotice: () => void;
}

export const ChatActionsContext = createContext<ChatActions | null>(null);

export function useChatActions(): ChatActions | null {
  return useContext(ChatActionsContext);
}
