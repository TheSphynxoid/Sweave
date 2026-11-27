import { describe, it, expect } from "vitest";
import { fmtUsd, relativeComputedAt, shortModel } from "@/pages/stats/primitives";
import { fillDays, windowRange } from "@/pages/stats/charts";
import type { StatsCell } from "@/types";

describe("fmtUsd", () => {
  it("shows cents from a dollar up and three figures below", () => {
    expect(fmtUsd(38.512)).toBe("$38.51");
    expect(fmtUsd(1234.5)).toBe("$1,234.50");
    expect(fmtUsd(0.004213)).toBe("$0.00421");
    expect(fmtUsd(0)).toBe("$0");
  });
});

describe("shortModel", () => {
  it("drops the shared provider so the model names stay apart", () => {
    expect(shortModel("opencode-go/glm-5.3-flash")).toBe("glm-5.3-flash");
    expect(shortModel("opencode-go/glm-5.3")).toBe("glm-5.3");
  });

  it("shortens a long name from the middle, keeping both ends", () => {
    const a = shortModel("p/an-extremely-long-model-name-flash");
    const b = shortModel("p/an-extremely-long-model-name-pro");
    expect(a).not.toBe(b);
    expect(a.length).toBeLessThanOrEqual(22);
    expect(a.startsWith("an-")).toBe(true);
  });
});

describe("relativeComputedAt", () => {
  it("already says 'ago' (the page must not add a second one)", () => {
    const now = new Date("2026-11-27T12:00:00Z");
    expect(relativeComputedAt("2026-11-27T11:01:00Z", now)).toBe("59m ago");
  });
});

describe("fillDays", () => {
  const cell = (day: string, input: number) => ({ day, turns: 1, failed: 0, input, output: 0 }) as { day: string } & StatsCell;

  it("fills the quiet days between the first and last with zeros, in order", () => {
    const out = fillDays([cell("2026-11-25", 5), cell("2026-11-22", 3)]);
    expect(out.map((r) => r.day)).toEqual(["2026-11-22", "2026-11-23", "2026-11-24", "2026-11-25"]);
    expect(out[1].input).toBe(0);
    expect(out[3].input).toBe(5);
  });

  it("leaves a single day alone without a range", () => {
    expect(fillDays([cell("2026-11-25", 5)])).toHaveLength(1);
  });

  it("spans the whole window when given one", () => {
    const range = windowRange("2026-11-27T02:37:22+00:00", 7);
    expect(range).toEqual({ from: "2026-11-21", to: "2026-11-27" });
    const out = fillDays([cell("2026-11-26", 5)], range);
    expect(out).toHaveLength(7);
    expect(out[5]).toMatchObject({ day: "2026-11-26", input: 5 });
  });
});
