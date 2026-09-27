/**
 * The staged-rollback phase the server owns (SESSION_LIFECYCLE_PLAN
 * Step 4, rulings 20-23).
 *
 * `Session.undo_state.status` is a transaction phase, not a boolean:
 *  - `staged`     the rollback is durable and reversible; Redo replays it;
 *  - `committing` that rollback is being finalised by the next message
 *                 (the engine history cut is in flight);
 *  - `applying`   a rollback is still being applied -- worktrees may be
 *                 half-rolled-back and the conversation tail is NOT
 *                 hidden yet, so this is not a staged undo yet.
 *
 * Only the first two are "staged" from the user's point of view. An
 * absent state (no rollback, or a pre-cursor session) is not staged.
 */
export type UndoPhase = "applying" | "staged" | "committing";

export function undoPhase(state: unknown): UndoPhase | undefined {
  const status = (state as { status?: unknown } | null | undefined)?.status;
  return status === "applying" || status === "staged" || status === "committing"
    ? status
    : undefined;
}

export function isStagedUndo(state: unknown): boolean {
  const phase = undoPhase(state);
  return phase === "staged" || phase === "committing";
}
