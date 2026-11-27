import { describe, it, expect } from "vitest";
import { errorSummary, taskTitle } from "@/utils/taskText";

describe("taskTitle", () => {
  it("takes the first non-empty line, without markdown marks", () => {
    expect(taskTitle("\n\n## Build Task 3\n\nlots of brief")).toBe("Build Task 3");
    expect(taskTitle("- fix the bug\n- and another")).toBe("fix the bug");
  });

  it("caps a long line with an ellipsis", () => {
    const t = taskTitle("x".repeat(300), 20);
    expect(t).toHaveLength(20);
    expect(t.endsWith("…")).toBe(true);
  });

  it("is empty for an empty brief", () => {
    expect(taskTitle("   \n ")).toBe("");
  });
});

describe("errorSummary", () => {
  it("unwraps the engine's chat-error envelope", () => {
    expect(errorSummary("[chat error: provider_error: provider 429 on the chat transport]")).toBe(
      "provider_error: provider 429 on the chat transport",
    );
  });

  it("keeps a plain error and takes its first line", () => {
    expect(errorSummary("max_steps reached\nTraceback ...")).toBe("max_steps reached");
  });
});
