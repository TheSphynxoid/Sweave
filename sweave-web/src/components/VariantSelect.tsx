"use client";

/**
 * Variant selection beside the model (model variants, 2026-11-30).
 *
 * A variant (a reasoning preset such as `high` or `thinking`) is
 * chosen beside the model, never spelled into it: the value is
 * `{ model, variant }` and request bodies carry `variant` as its own
 * field. Which names a model offers is the harness's answer
 * (`GET /api/models` -> `variants[harness][model]`); this control only
 * shows it. With no answer (the engine sidecar not running yet) a
 * stored variant is shown read-only instead of a list.
 */
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { ModelPicker } from "@/components/ModelPicker";
import type { ModelsConfig } from "@/types";
import { cn } from "@/utils/cn";

/** The picker's value: a model and the variant chosen beside it. */
export interface ModelChoice {
  model: string;
  variant: string | null;
}

/** One harness's offered names per qualified model id; null = no answer. */
export type OfferedVariants = Record<string, string[]> | null;

/** The offered names for *harness*, or null when it gave no answer. */
export function offeredFor(
  models: ModelsConfig | undefined,
  harness: string | null | undefined,
): OfferedVariants {
  if (!models?.variants || !harness) return null;
  return models.variants[harness] ?? null;
}

/** The names offered for *model*; null when the harness cannot say. */
export function variantsFor(offered: OfferedVariants, model: string): string[] | null {
  if (!offered) return null;
  return offered[model] ?? null;
}

/**
 * Next value after picking a model: keep the variant only when the
 * new model offers it (with no list to check against, clear it).
 * Pure so the keep/clear contract is unit-tested (the picker popover
 * itself can't be clicked in jsdom).
 */
export function nextModelChoice(
  pickedModel: string,
  current: ModelChoice,
  offered: OfferedVariants,
): ModelChoice {
  const names = variantsFor(offered, pickedModel) ?? [];
  const keep = current.variant && names.includes(current.variant) ? current.variant : null;
  return { model: pickedModel, variant: keep };
}

export interface VariantSelectProps {
  /** The selected variant, or null for the model's default. */
  value: string | null;
  /** Offered names for the model; [] hides the control, null = no list. */
  variants: string[] | null;
  onChange: (variant: string | null) => void;
  testId?: string;
  className?: string;
  disabled?: boolean;
}

export function VariantSelect({
  value,
  variants,
  onChange,
  testId,
  className,
  disabled,
}: VariantSelectProps) {
  if (variants === null) {
    if (!value) return null;
    return (
      <span
        data-testid={testId}
        title="The harness has not offered a variant list yet (it starts with the first turn)"
        className={cn(
          "inline-flex h-10 w-32 shrink-0 items-center rounded-md border border-dashed border-border px-3 font-mono text-xs text-muted-foreground",
          className,
        )}
      >
        {value}
      </span>
    );
  }
  if (variants.length === 0) return null;
  return (
    <Select
      value={value ?? "default"}
      onValueChange={(v) => onChange(v === "default" ? null : v)}
      disabled={disabled}
    >
      <SelectTrigger
        data-testid={testId}
        aria-label="Variant"
        title="Variant for this model (the model's default when unset)"
        className={cn("w-32 shrink-0 font-mono text-xs [&>span]:truncate", className)}
      >
        <SelectValue placeholder="Variant" />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value="default">Default</SelectItem>
        {variants.map((v) => (
          <SelectItem key={v} value={v}>
            {v}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  );
}

export interface ModelWithVariantProps {
  value: ModelChoice;
  onValueChange: (choice: ModelChoice) => void;
  options: string[];
  /** The harness's offered names (see {@link offeredFor}). */
  offered: OfferedVariants;
  placeholder?: string;
  disabled?: boolean;
  className?: string;
  /** Extra classes for the variant trigger (match the picker height, e.g. "h-8 text-xs"). */
  variantClassName?: string;
  testId?: string;
}

/**
 * Model picker + variant select as one control. Changing the model
 * keeps the variant only when the new model offers it; changing the
 * variant leaves the model alone.
 */
export function ModelWithVariant({
  value,
  onValueChange,
  options,
  offered,
  placeholder,
  disabled,
  className,
  variantClassName,
  testId,
}: ModelWithVariantProps) {
  return (
    // items-start: tops stay level — the provider caption flows under
    // the picker button without pushing the variant trigger down. The
    // caller matches heights via className/variantClassName (twMerge
    // lets the caller's h-* win over each control's default).
    <div className="flex min-w-0 flex-1 items-start gap-2">
      <ModelPicker
        value={value.model}
        onValueChange={(m) => onValueChange(nextModelChoice(m, value, offered))}
        options={options}
        placeholder={placeholder}
        disabled={disabled}
        className={cn("min-w-0 flex-1", className)}
        testId={testId}
      />
      <VariantSelect
        value={value.variant}
        variants={value.model ? variantsFor(offered, value.model) : []}
        onChange={(variant) => onValueChange({ model: value.model, variant })}
        disabled={disabled}
        className={variantClassName}
        testId={testId ? `${testId}-variant` : undefined}
      />
    </div>
  );
}
