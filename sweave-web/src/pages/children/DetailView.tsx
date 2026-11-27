/**
 * Delegation detail as a modal (the chat surface's "Open full detail").
 *
 * Since the Children redesign (2026-11-27) the content is
 * `DelegationBody`, the same component the Children page shows in its
 * right pane; this file owns only the modal chrome: the portal to
 * document.body, the overlay, and Escape to close.
 *
 * Portal: the modal mounts inside the thread tree, where ancestors with
 * backdrop-blur, animations or sticky positioning trap `position: fixed`
 * in their stacking context (the overlay then painted UNDER the composer
 * and status bar). At body level z-50 wins unconditionally.
 */
import { useEffect } from "react";
import { createPortal } from "react-dom";
import { DelegationBody, type BodyTab } from "./detail/DelegationBody";

/** The pre-redesign tab names still map onto the new tabs. */
export type DetailTab = BodyTab | "overview" | "transcript" | "tools" | "prompt" | "tokens";

const TAB_ALIASES: Record<DetailTab, BodyTab> = {
  outcome: "outcome",
  activity: "activity",
  brief: "brief",
  usage: "usage",
  overview: "outcome",
  transcript: "activity",
  tools: "activity",
  prompt: "brief",
  tokens: "usage",
};

export interface DetailViewProps {
  delegationId: string;
  onClose: () => void;
  initialTab?: DetailTab;
}

export function DetailView({ delegationId, onClose, initialTab = "outcome" }: DetailViewProps) {
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    document.addEventListener("keydown", onKey);
    return () => document.removeEventListener("keydown", onKey);
  }, [onClose]);

  return createPortal(
    <div
      data-testid="detail-modal"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 p-0 sm:p-4"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="flex h-full w-full max-w-3xl flex-col border border-border bg-card shadow-xl sm:h-[90vh] sm:rounded-lg">
        <DelegationBody
          delegationId={delegationId}
          initialTab={TAB_ALIASES[initialTab] ?? "outcome"}
          onClose={onClose}
        />
      </div>
    </div>,
    document.body,
  );
}
