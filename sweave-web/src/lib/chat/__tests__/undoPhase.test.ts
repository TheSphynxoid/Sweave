/**
 * The staged-rollback phase predicate the composer renders from.
 *
 * The server owns the phase; the UI only reads it. The pin that matters
 * is `applying`: a rollback that is still being applied has NOT hidden
 * the conversation tail yet, so showing the "Undo staged / Redo" banner
 * for it would claim a reversibility the session does not have yet.
 */
import { describe, it, expect } from "vitest";

import { isStagedUndo, undoPhase } from "../undoPhase";

describe("undoPhase", () => {
  it("reads the phase the server recorded", () => {
    expect(undoPhase({ status: "staged" })).toBe("staged");
    expect(undoPhase({ status: "applying" })).toBe("applying");
    expect(undoPhase({ status: "committing" })).toBe("committing");
  });

  it("treats an absent, empty, or unknown state as no phase", () => {
    expect(undoPhase(null)).toBeUndefined();
    expect(undoPhase(undefined)).toBeUndefined();
    expect(undoPhase({})).toBeUndefined();
    expect(undoPhase({ status: "something_else" })).toBeUndefined();
    // A pre-cursor session recorded a state with no status at all.
    expect(undoPhase({ worktrees: [], hidden_message_ids: [] })).toBeUndefined();
  });
});

describe("isStagedUndo", () => {
  it("is true for a settled rollback and for the commit that finalises it", () => {
    expect(isStagedUndo({ status: "staged" })).toBe(true);
    expect(isStagedUndo({ status: "committing" })).toBe(true);
  });

  it("is false while the rollback is still being applied", () => {
    expect(isStagedUndo({ status: "applying", cursor: 1 })).toBe(false);
  });

  it("is false with no rollback at all", () => {
    expect(isStagedUndo(null)).toBe(false);
    expect(isStagedUndo({})).toBe(false);
  });
});
