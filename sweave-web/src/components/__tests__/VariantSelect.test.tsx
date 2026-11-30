/**
 * Variant selection tests (model variants, 2026-11-30).
 *
 * The picker value is `{ model, variant }`: the variant is chosen
 * beside the model from the list the harness offers
 * (`GET /api/models` -> `variants[harness][model]`), never spelled as
 * a `+` suffix. The Radix Select popover cannot be opened in jsdom
 * (bare Radix popover hangs the worker — see docs/GOTCHAS.md), so
 * these pin the pure contract plus mount-only rendering. No test
 * clicks a popover trigger.
 */
import { describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import {
  ModelWithVariant,
  VariantSelect,
  nextModelChoice,
  offeredFor,
  variantsFor,
} from "@/components/VariantSelect";
import { api } from "@/api/client";
import type { ModelsConfig } from "@/types";

const INKLING = "openrouter/thinkingmachines/inkling:free";
const QWEN = "ollama/qwen3:8b";
const OFFERED = {
  [INKLING]: ["high", "low", "none"],
  [QWEN]: [],
};

describe("offeredFor / variantsFor", () => {
  const models = {
    providers: {},
    variants: { "sweave-engine": OFFERED },
  } as ModelsConfig;

  it("reads the harness's answer", () => {
    expect(offeredFor(models, "sweave-engine")).toEqual(OFFERED);
    expect(variantsFor(offeredFor(models, "sweave-engine"), INKLING)).toEqual(["high", "low", "none"]);
  });

  it("is null when the harness gave no answer (sidecar not running)", () => {
    expect(offeredFor(models, "opencode")).toBeNull();
    expect(offeredFor(undefined, "sweave-engine")).toBeNull();
    expect(variantsFor(null, INKLING)).toBeNull();
  });

  it("is null for a model the harness left out", () => {
    expect(variantsFor(OFFERED, "p/unknown")).toBeNull();
  });
});

describe("nextModelChoice", () => {
  it("keeps the variant when the new model offers it", () => {
    expect(nextModelChoice(INKLING, { model: INKLING, variant: "low" }, OFFERED)).toEqual({
      model: INKLING,
      variant: "low",
    });
  });

  it("clears the variant when the new model does not offer it", () => {
    expect(nextModelChoice(QWEN, { model: INKLING, variant: "low" }, OFFERED)).toEqual({
      model: QWEN,
      variant: null,
    });
  });

  it("clears the variant when there is no list to check it against", () => {
    expect(nextModelChoice(QWEN, { model: INKLING, variant: "low" }, null)).toEqual({
      model: QWEN,
      variant: null,
    });
  });
});

describe("VariantSelect", () => {
  it("lists nothing (renders nothing) when the model offers no variants", () => {
    const { container } = render(
      <VariantSelect value={null} variants={[]} onChange={vi.fn()} testId="variant" />,
    );
    expect(container.firstChild).toBeNull();
  });

  it("renders the current variant in the trigger", () => {
    render(
      <VariantSelect value="low" variants={["high", "low"]} onChange={vi.fn()} testId="variant" />,
    );
    const trigger = screen.getByTestId("variant");
    expect(trigger.textContent).toContain("low");
    expect(trigger.getAttribute("aria-label")).toBe("Variant");
  });

  it("shows a stored variant read-only when no list is available", () => {
    render(<VariantSelect value="high" variants={null} onChange={vi.fn()} testId="variant" />);
    const label = screen.getByTestId("variant");
    expect(label.tagName).not.toBe("BUTTON");
    expect(label.textContent).toContain("high");
  });

  it("renders nothing with no list and no stored variant", () => {
    const { container } = render(
      <VariantSelect value={null} variants={null} onChange={vi.fn()} testId="variant" />,
    );
    expect(container.firstChild).toBeNull();
  });
});

describe("ModelWithVariant", () => {
  const options = [INKLING, QWEN];

  it("shows the variant select for a model that offers variants", () => {
    render(
      <ModelWithVariant
        value={{ model: INKLING, variant: "low" }}
        onValueChange={vi.fn()}
        options={options}
        offered={OFFERED}
        testId="mv"
      />,
    );
    expect(screen.getByTestId("mv-variant").textContent).toContain("low");
    // The picker shows the model alone — never a + suffix.
    expect(screen.getByTestId("mv").textContent).not.toContain("+");
  });

  it("hides the variant select for a model without variants", () => {
    render(
      <ModelWithVariant
        value={{ model: QWEN, variant: null }}
        onValueChange={vi.fn()}
        options={options}
        offered={OFFERED}
        testId="mv"
      />,
    );
    expect(screen.queryByTestId("mv-variant")).toBeNull();
  });

  it("levels the variant trigger with the picker via variantClassName", () => {
    render(
      <ModelWithVariant
        value={{ model: INKLING, variant: "low" }}
        onValueChange={vi.fn()}
        options={options}
        offered={OFFERED}
        variantClassName="h-8 text-xs"
        testId="mv"
      />,
    );
    const trigger = screen.getByTestId("mv-variant");
    expect(trigger.className).toContain("h-8");
    expect(trigger.className).not.toContain("h-10");
  });
});

describe("ModelPicker trigger + provider caption (closed shell)", () => {
  const options = ["opencode/moonshotai/kimi-k2.5", QWEN];

  it("shows the model half in the trigger, provider on its own caption line", () => {
    render(
      <ModelWithVariant
        value={{ model: "opencode/moonshotai/kimi-k2.5", variant: null }}
        onValueChange={vi.fn()}
        options={options}
        offered={null}
        testId="model-cap"
      />,
    );
    const trigger = screen.getByTestId("model-cap");
    expect(trigger.textContent).toContain("moonshotai/kimi-k2.5");
    expect(trigger.textContent).not.toContain("opencode/");
    expect(screen.getByTestId("model-cap-provider").textContent).toBe("via opencode");
  });

  it("shows no caption for a bare id or an empty value", () => {
    const { rerender } = render(
      <ModelWithVariant
        value={{ model: "qwen3:8b", variant: null }}
        onValueChange={vi.fn()}
        options={options}
        offered={null}
        testId="model-cap"
      />,
    );
    expect(screen.getByTestId("model-cap").textContent).toContain("qwen3:8b");
    expect(screen.queryByTestId("model-cap-provider")).toBeNull();
    rerender(
      <ModelWithVariant
        value={{ model: "", variant: null }}
        onValueChange={vi.fn()}
        options={options}
        offered={null}
        testId="model-cap"
      />,
    );
    expect(screen.queryByTestId("model-cap-provider")).toBeNull();
  });
});

describe("outgoing bodies", () => {
  it("sends the variant beside the model, never a + suffix", async () => {
    const http = (api as unknown as { client: { put: (...a: unknown[]) => unknown } }).client;
    const put = vi.spyOn(http, "put").mockResolvedValue({ data: {} } as never);
    await api.setSpecialistModel("alpha", INKLING, "low");
    expect(put).toHaveBeenCalledWith("/specialists/alpha/model", { model: INKLING, variant: "low" });
    await api.setSpecialistModel("alpha", QWEN, null);
    expect(put).toHaveBeenLastCalledWith("/specialists/alpha/model", { model: QWEN, variant: null });
    put.mockRestore();
  });
});
