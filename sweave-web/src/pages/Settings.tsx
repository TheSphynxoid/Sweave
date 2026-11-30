"use client";

import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Settings as SettingsIcon, Palette, Folder, Cpu, SlidersHorizontal, KeyRound, CircleDollarSign } from "lucide-react";
import { api } from "@/api/client";
import { useApp } from "@/context/AppProvider";
import {
  presetsByMode,
  type ThemeMode,
  useTheme,
  SYSTEM_PRESET_NAME,
} from "@/lib/theme";
import { useFontScale, FONT_SCALE_OPTIONS } from "@/lib/theme/fontScale";
import { PageHeader } from "@/components/PageHeader";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import { Skeleton } from "@/components/ui/skeleton";
import { CustomColorEditor } from "@/components/CustomColorEditor";
import { ModelPicker } from "@/components/ModelPicker";
import { VersionMatrix } from "@/components/VersionMatrix";
import { cn } from "@/utils/cn";
import { ProviderPage } from "@/components/settings/ProviderPage";
import { fmtUsd } from "@/components/thread/SpendMeter";
import type {
  HarnessInfo,
  ModelSyncReport,
  ModelsConfig,
  ProviderAvailability,
  SpendPeriod,
  SpendStatus,
  HistorySetting,
} from "@/types";

export function SettingsPage() {
  const { activeProject } = useApp();

  const { data: models } = useQuery<ModelsConfig>({
    queryKey: ["models"],
    queryFn: () => api.getModels(),
  });
  const { data: harnesses = [] } = useQuery<HarnessInfo[]>({
    queryKey: ["harnesses"],
    queryFn: () => api.listHarnesses(),
  });

  // Appearance (theme + font size), runtime defaults, models, providers,
  // and system are GLOBAL — they render with no active project. Only the
  // Project tab is per-project and keeps its own empty state.
  return (
    <div className="p-6 space-y-6" data-testid="page-settings">
      <PageHeader
        title="Settings"
        description={
          activeProject
            ? `Configuration for ${activeProject.name}.`
            : "Global configuration. Activate a project for project settings."
        }
        icon={<SettingsIcon size={20} />}
      />

      <Tabs defaultValue="appearance">
        <TabsList>
          <TabsTrigger value="appearance">
            <Palette size={14} className="mr-1.5" /> Appearance
          </TabsTrigger>
          <TabsTrigger value="project">
            <Folder size={14} className="mr-1.5" /> Project
          </TabsTrigger>
          <TabsTrigger value="models">
            <SlidersHorizontal size={14} className="mr-1.5" /> Models
          </TabsTrigger>
          <TabsTrigger value="providers">
            <KeyRound size={14} className="mr-1.5" /> Providers
          </TabsTrigger>
          <TabsTrigger value="spending">
            <CircleDollarSign size={14} className="mr-1.5" /> Spending
          </TabsTrigger>
          <TabsTrigger value="system">
            <Cpu size={14} className="mr-1.5" /> System
          </TabsTrigger>
        </TabsList>

        <TabsContent value="appearance">
          <AppearanceSettings />
        </TabsContent>

        <TabsContent value="project">
          {activeProject ? (
            <ProjectSettings />
          ) : (
            <Card>
              <CardContent className="pt-6 text-sm text-muted-foreground">
                No active project. Activate a project to see its configuration.
              </CardContent>
            </Card>
          )}
        </TabsContent>

        <TabsContent value="models">
          <ModelsSettings models={models} />
        </TabsContent>

        <TabsContent value="providers">
          <ProvidersSettings />
        </TabsContent>

        <TabsContent value="spending">
          <div className="space-y-3">
            <SpendingSettings />
            <HistorySettings />
          </div>
        </TabsContent>

        <TabsContent value="system">
          <div className="space-y-3">
            <RuntimeSettings />
            <SystemSettings harnesses={harnesses} />
            <VersionMatrix />
          </div>
        </TabsContent>
      </Tabs>
    </div>
  );
}

function AppearanceSettings() {
  const { theme, setPreset, setCustom, resetCustom } = useTheme();
  const [customOpen, setCustomOpen] = useState(false);
  const customCount = Object.keys(theme.custom).length;

  return (
    <div className="grid gap-4 md:grid-cols-2">
      <Card>
        <CardHeader>
          <CardTitle className="text-sm">Theme preset</CardTitle>
          <CardDescription>Pick a base palette. Custom overrides apply on top.</CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="space-y-2">
            <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
              System
            </p>
            <button
              type="button"
              onClick={() => setPreset(SYSTEM_PRESET_NAME)}
              data-testid="settings-preset-system"
              title="Follow the operating system"
              className={cn(
                "flex w-full items-center gap-2 rounded-lg border p-2.5 text-left transition-colors",
                theme.preset === SYSTEM_PRESET_NAME
                  ? "border-primary ring-1 ring-primary"
                  : "hover:bg-muted",
              )}
            >
              <span
                className="grid h-7 w-7 shrink-0 rounded-md"
                style={{
                  background: "linear-gradient(135deg, #0f172a 0 50%, #f8fafc 50% 100%)",
                }}
                aria-hidden
              />
              <span className="min-w-0">
                <span className="block truncate text-sm font-medium">System</span>
                <span className="block truncate text-[10px] text-muted-foreground">
                  Follow the operating system
                </span>
              </span>
            </button>
          </div>

          {(["light", "dark"] as const).map((mode: ThemeMode) => (
            <div key={mode} className="space-y-2">
              <p className="text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">
                {mode === "light" ? "Light" : "Dark"} · {presetsByMode(mode).length}
              </p>
              <div className="grid grid-cols-2 gap-2 lg:grid-cols-3">
                {presetsByMode(mode).map((preset) => {
                  const primary = `rgb(${preset.tokens.primary})`;
                  const bg = `rgb(${preset.tokens.background})`;
                  const accent = `rgb(${preset.tokens.accent})`;
                  const success = `rgb(${preset.tokens.success})`;
                  const isActive = theme.preset === preset.name;
                  return (
                    <button
                      key={preset.name}
                      type="button"
                      onClick={() => setPreset(preset.name)}
                      data-testid={`settings-preset-${preset.name}`}
                      title={`${preset.label} — ${preset.description}`}
                      className={cn(
                        "flex items-center gap-2 rounded-lg border p-2.5 text-left transition-colors",
                        isActive ? "border-primary ring-1 ring-primary" : "hover:bg-muted",
                      )}
                    >
                      <span
                        className="grid h-7 w-7 shrink-0 place-items-center rounded-md text-[11px] font-semibold"
                        style={{ background: primary, color: `rgb(${preset.tokens["primary-foreground"]})` }}
                      >
                        A
                      </span>
                      <span className="min-w-0">
                        <span className="block truncate text-[13px] font-medium">{preset.label}</span>
                        <span
                          className="mt-1 flex gap-1"
                          aria-hidden
                        >
                          <span className="h-2.5 w-2.5 rounded-full" style={{ background: bg, border: "1px solid rgba(127,127,127,0.3)" }} />
                          <span className="h-2.5 w-2.5 rounded-full" style={{ background: primary }} />
                          <span className="h-2.5 w-2.5 rounded-full" style={{ background: accent, border: "1px solid rgba(127,127,127,0.3)" }} />
                          <span className="h-2.5 w-2.5 rounded-full" style={{ background: success }} />
                        </span>
                      </span>
                    </button>
                  );
                })}
              </div>
            </div>
          ))}
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">Customize</CardTitle>
          <CardDescription>Fine-tune individual surface colors.</CardDescription>
        </CardHeader>
        <CardContent>
          <button
            type="button"
            onClick={() => setCustomOpen((o) => !o)}
            aria-expanded={customOpen}
            data-testid="settings-customize-toggle"
            className="flex w-full items-center justify-between rounded-lg border border-border px-3 py-2 text-sm transition-colors hover:bg-muted"
          >
            <span>
              {customCount > 0 ? `${customCount} override${customCount === 1 ? "" : "s"} active` : "Per-token color overrides"}
            </span>
            <span className="text-xs text-muted-foreground">{customOpen ? "Hide" : "Show"}</span>
          </button>
          {customOpen && (
            <div className="pt-2">
              <CustomColorEditor
                theme={theme}
                onChange={(next) => setCustom(next.custom)}
                onReset={resetCustom}
              />
            </div>
          )}
        </CardContent>
      </Card>

      <Card className="md:col-span-2">
        <CardHeader>
          <CardTitle className="text-sm">Font size</CardTitle>
          <CardDescription>
            Scales the whole interface (chrome, chat, and messages) relative to your
            browser default. Respects OS/browser zoom too.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <FontScaleControl />
        </CardContent>
      </Card>
    </div>
  );
}

function FontScaleControl() {
  const [scaleId, setScaleId] = useFontScale();
  return (
    <div className="space-y-3">
      <div
        className="inline-flex rounded-lg border p-1"
        role="group"
        aria-label="Font size"
        data-testid="settings-font-scale"
      >
        {FONT_SCALE_OPTIONS.map((opt) => {
          const isActive = scaleId === opt.id;
          return (
            <button
              key={opt.id}
              type="button"
              data-testid={`settings-font-scale-${opt.id}`}
              aria-pressed={isActive}
              title={`${opt.label} · ~${opt.basePx}px base`}
              onClick={() => setScaleId(opt.id)}
              className={cn(
                "rounded-md px-4 py-1.5 text-sm font-medium transition-colors",
                isActive ? "bg-primary text-primary-foreground" : "hover:bg-muted",
              )}
            >
              {opt.label}
            </button>
          );
        })}
      </div>
      <div className="space-y-1 rounded-lg border border-border bg-muted/40 px-3 py-2.5" aria-hidden>
        <p className="text-sm">The quick brown fox jumps over the lazy dog 0123456789</p>
        <p className="font-mono text-xs">const answer = await orchestrator.ask("ship it");</p>
      </div>
    </div>
  );
}

function ProjectSettings() {
  const { activeProject } = useApp();
  if (!activeProject) return null;
  const rows: [string, string][] = [
    ["Path", activeProject.path],
    ["Description", activeProject.description || "—"],
    ["Default harness", activeProject.default_harness],
    ["Memory bank", activeProject.memory_bank],
    ["Worktree base", activeProject.worktree_base ?? "global default"],
  ];
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-sm">{activeProject.name}</CardTitle>
        <CardDescription>Active project configuration.</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {rows.map(([k, v]) => (
          <div key={k} className="flex items-start justify-between gap-4 border-b border-border pb-2 last:border-0">
            <span className="text-sm text-muted-foreground">{k}</span>
            <span className="max-w-[60%] truncate text-right font-mono text-xs" title={v}>{v}</span>
          </div>
        ))}
        <p className="text-xs text-muted-foreground">
          Effective default is the Sweave engine: specialists created without an
          explicit harness run on <span className="font-mono">sweave-engine</span>.
          Change it per specialist on the Agents tab.
        </p>
        <div>
          <p className="text-sm text-muted-foreground mb-1">Model overrides</p>
          {Object.keys(activeProject.model_overrides).length === 0 ? (
            <p className="text-xs text-muted-foreground">None</p>
          ) : (
            <div className="flex flex-wrap gap-1.5">
              {Object.entries(activeProject.model_overrides).map(([k, v]) => (
                <Badge key={k} variant="outline" className="font-mono text-[10px]">
                  {k}: {v}
                </Badge>
              ))}
            </div>
          )}
        </div>
        <div>
          <p className="text-sm text-muted-foreground mb-1">Routing rules</p>
          {activeProject.routing_rules.length === 0 ? (
            <p className="text-xs text-muted-foreground">None</p>
          ) : (
            <div className="space-y-1">
              {activeProject.routing_rules.map((r, i) => (
                <div key={i} className="rounded-md border border-border bg-muted/40 px-2 py-1 text-xs font-mono">
                  {r.pattern} → {r.agent}
                  {r.model ? ` (${r.model})` : ""}
                </div>
              ))}
            </div>
          )}
        </div>
      </CardContent>
    </Card>
  );
}

/** What the last sync changed: a toast can't hold the removed names. */
function ModelSyncResult({ report }: { report: ModelSyncReport }) {
  const removed = Object.entries(report.removed_models ?? {});
  const deprecated = report.excluded?.deprecated ?? 0;
  const nonChat = report.excluded?.non_chat ?? 0;
  const stillSelected = report.still_selected ?? [];
  return (
    <div data-testid="models-sync-result" className="mt-3 space-y-2 border-t border-border/60 pt-3 text-xs">
      <p>
        <span className="font-medium">Last sync:</span> {report.added} added, {report.removed} removed.
        {deprecated + nonChat > 0 && (
          <span className="text-muted-foreground">
            {" "}
            Left out from models.dev: {deprecated} deprecated, {nonChat} non-chat (image, embedding,
            speech and similar).
          </span>
        )}
      </p>
      {report.source === "serve-only-fallback" && (
        <p className="text-amber-600 dark:text-amber-400">
          models.dev could not be reached, so your existing models were kept and only opencode's
          additions were applied. Sync again when you are back online.
        </p>
      )}
      {stillSelected.length > 0 && (
        <div
          data-testid="models-sync-still-selected"
          className="rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-2 text-amber-700 dark:text-amber-300"
        >
          <p className="font-medium">Removed but still selected. Choose another model for:</p>
          <ul className="mt-1 space-y-0.5">
            {stillSelected.map((s) => (
              <li key={`${s.used_by}:${s.model}`}>
                {s.used_by}: <span className="font-mono">{s.model}</span>
              </li>
            ))}
          </ul>
        </div>
      )}
      {removed.length > 0 && (
        <details data-testid="models-sync-removed">
          <summary className="cursor-pointer text-muted-foreground hover:text-foreground">
            Show removed models
          </summary>
          <ul className="mt-1.5 max-h-48 space-y-0.5 overflow-y-auto font-mono text-[10px] scrollbar-thin">
            {removed.flatMap(([provider, rows]) =>
              rows.map((row) => <li key={`${provider}/${row}`}>{provider}/{row}</li>),
            )}
          </ul>
        </details>
      )}
    </div>
  );
}

export function ModelsSettings({ models }: { models?: ModelsConfig }) {
  const qc = useQueryClient();
  const { pushNotification } = useApp();
  const [saving, setSaving] = useState(false);
  const [syncing, setSyncing] = useState(false);
  const [lastSync, setLastSync] = useState<ModelSyncReport | null>(null);

  const setDefault = async (model: string) => {
    setSaving(true);
    try {
      await api.setDefaultModel(model);
      // The last sync's "choose another default" warning is now answered.
      setLastSync((last) =>
        last && {
          ...last,
          still_selected: last.still_selected?.filter((s) => s.used_by !== "Default model"),
        },
      );
      await qc.invalidateQueries({ queryKey: ["models"] });
      pushNotification("success", `Default model set to ${model}.`);
    } catch (err) {
      pushNotification("error", `Failed to set default model: ${(err as Error).message}`);
    } finally {
      setSaving(false);
    }
  };

  const syncModels = async () => {
    setSyncing(true);
    try {
      const report = await api.regenerateModels();
      setLastSync(report);
      await qc.invalidateQueries({ queryKey: ["models"] });
      // The Providers tab counts catalog rows from the same registry.
      await qc.invalidateQueries({ queryKey: ["providers"] });
      pushNotification(
        "success",
        `Models synced: +${report.added}/−${report.removed} across ${report.providers} providers (${report.source}).`,
      );
    } catch (err) {
      // Prefer the server's reason (FastAPI `detail`) over axios's
      // generic status text — a sync failure names its cause
      // ("opencode not found", "empty registry refused") instead
      // of reading as a bare code.
      const detail = (err as { response?: { data?: { detail?: unknown } } })?.response?.data
        ?.detail;
      const reason =
        typeof detail === "string" && detail ? detail : (err as Error).message;
      pushNotification("error", `Model sync failed: ${reason}`);
    } finally {
      setSyncing(false);
    }
  };

  if (!models || !models.providers) {
    return (
      <div className="grid gap-3 sm:grid-cols-2" data-testid="models-loading">
        {Array.from({ length: 4 }).map((_, i) => (
          <div key={i} className="rounded-xl border border-border bg-card p-4 space-y-3">
            <div className="flex items-center justify-between">
              <Skeleton className="h-3.5 w-20" />
              <Skeleton className="h-5 w-16 rounded-full" />
            </div>
            <Skeleton className="h-2.5 w-full" />
            <Skeleton className="h-2.5 w-2/3" />
          </div>
        ))}
      </div>
    );
  }
  // An empty provider only holds its place in the sync scope.
  const providers = Object.entries(models.providers).filter(([, rows]) => rows.length > 0);
  const allModels = (models.all_models ?? []).length
    ? (models.all_models ?? [])
    : providers.flatMap(([provider, modelList]) =>
        modelList.map((m) => (m.includes("/") ? m : `${provider}/${m}`)),
      );
  return (
    <div className="space-y-3">
      <Card>
        <CardHeader className="pb-2">
          <div className="flex items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm">Default model</CardTitle>
              <CardDescription>
                Global default for the orchestrator and specialists without an
                explicit model. A project may override it in its own
                .sweave/config.yaml (project layer wins for that project).
              </CardDescription>
            </div>
            <div className="flex items-center gap-2">
              {models.default && <Badge variant="secondary" className="font-mono text-[10px]">{models.default}</Badge>}
              <button
                type="button"
                onClick={() => void syncModels()}
                disabled={syncing || saving}
                data-testid="models-sync"
                title="Regenerate the model registry from models.dev (the canonical source; the live serve overlay is added when opencode is installed). Deprecated and non-chat models are left out. Takes a minute."
                className="rounded-md border border-border px-2.5 py-1.5 text-xs font-medium hover:bg-muted disabled:opacity-50"
              >
                {syncing ? "Syncing…" : "Sync models"}
              </button>
            </div>
          </div>
        </CardHeader>
        <CardContent>
          {/* The global default is stored bare (ruling 2026-09-10): no
              variant select here — a variant is chosen per specialist. */}
          <ModelPicker
            value={models.default ?? ""}
            onValueChange={(m) => void setDefault(m)}
            options={allModels}
            placeholder="Select default model"
            disabled={saving}
            className="h-9 font-mono text-xs"
            testId="model-picker-default"
          />
          {lastSync && <ModelSyncResult report={lastSync} />}
        </CardContent>
      </Card>
    <div className="grid gap-3 sm:grid-cols-2">
      {providers.map(([provider, modelList]) => (
        <Card key={provider}>
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between">
              <CardTitle className="text-sm">{provider}</CardTitle>
              <Badge variant="secondary">{modelList.length} models</Badge>
            </div>
          </CardHeader>
          <CardContent className="text-xs">
            <details>
              <summary
                data-testid={`models-provider-${provider}`}
                className="cursor-pointer text-muted-foreground hover:text-foreground"
              >
                Show {modelList.length} models
              </summary>
              <div className="flex flex-wrap gap-1 pt-2">
                {modelList.map((model) => (
                  <Badge key={model} variant="outline" className="font-mono text-[10px]">
                    {provider}/{model}
                  </Badge>
                ))}
              </div>
            </details>
          </CardContent>
        </Card>
      ))}
    </div>
    </div>
  );
}

/** Short label for an opencode-store path: isolated copy vs real store. */
function shortStoreName(path: string): string {
  if (path.includes("opencode-data")) return "isolated copy";
  return "real store";
}

const RUNTIME_HARNESSES = ["sweave-engine", "opencode"] as const;

/**
 * Global runtime defaults (config tier): the default harness and the
 * provider-call retry budget. Both apply hot (new turns pick them up
 * without a restart) and both lose per turn to the specialist record,
 * the project overlay, and the per-task override — seed specialists
 * already run on sweave-engine, so flipping the harness here does not
 * move them. There is no silent harness fallback: a turn no tier can
 * place fails loud as harness_unresolved.
 */
export function RuntimeSettings() {
  const qc = useQueryClient();
  const { pushNotification } = useApp();
  const [harness, setHarness] = useState<string | null>(null);
  const [retries, setRetries] = useState<string | null>(null);
  const [saving, setSaving] = useState<"harness" | "retries" | null>(null);

  const harnessQuery = useQuery({
    queryKey: ["harness-default"],
    queryFn: () => api.getHarnessDefault(),
  });
  const rulesQuery = useQuery({
    queryKey: ["rules"],
    queryFn: () => api.getRules(),
  });

  const currentHarness = harness ?? harnessQuery.data ?? "opencode";
  const currentRetries =
    retries ?? (rulesQuery.data ? String(rulesQuery.data.turn_retries) : "3");

  const saveHarness = async () => {
    if (!(RUNTIME_HARNESSES as readonly string[]).includes(currentHarness)) {
      pushNotification("error", `Unknown harness ${currentHarness || "(empty)"}.`);
      return;
    }
    setSaving("harness");
    try {
      const res = await api.setHarnessDefault(currentHarness);
      await qc.invalidateQueries({ queryKey: ["harness-default"] });
      pushNotification("success", `Default harness set to ${res.harness} (new turns).`);
    } catch (err) {
      pushNotification("error", `Failed to set default harness: ${(err as Error).message}`);
    } finally {
      setSaving(null);
    }
  };

  const saveRetries = async () => {
    const value = Number.parseInt(currentRetries, 10);
    if (!Number.isInteger(value) || value < 0 || value > 10) {
      pushNotification("error", "Retries must be a whole number from 0 (disabled) to 10.");
      return;
    }
    setSaving("retries");
    try {
      const res = await api.setTurnRetries(value);
      await qc.invalidateQueries({ queryKey: ["rules"] });
      pushNotification(
        "success",
        value === 0
          ? "Provider retries disabled globally (new turns)."
          : `Provider retries set to ${res.turn_retries} per turn (new turns).`,
      );
    } catch (err) {
      pushNotification("error", `Failed to set retries: ${(err as Error).message}`);
    } finally {
      setSaving(null);
    }
  };

  return (
    <Card>
      <CardHeader className="pb-2">
        <CardTitle className="text-sm">Runtime defaults</CardTitle>
        <CardDescription>
          Global defaults for new turns (hot — no restart). A specialist&apos;s
          own harness, the project overlay, and the per-task override still win
          per turn; seed specialists already run on sweave-engine.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        <div className="flex items-center gap-2">
          <label htmlFor="runtime-harness" className="w-36 shrink-0 text-xs text-muted-foreground">
            Default harness
          </label>
          <select
            id="runtime-harness"
            data-testid="runtime-harness"
            value={currentHarness}
            onChange={(e) => setHarness(e.target.value)}
            disabled={harnessQuery.isLoading}
            className="h-8 min-w-0 flex-1 rounded-md border border-input bg-background px-2 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-ring"
          >
            {RUNTIME_HARNESSES.map((h) => (
              <option key={h} value={h}>{h}</option>
            ))}
          </select>
          <button
            type="button"
            onClick={() => void saveHarness()}
            disabled={saving !== null}
            data-testid="runtime-harness-save"
            className="h-8 shrink-0 rounded-md border border-border px-2.5 text-xs font-medium hover:bg-muted disabled:opacity-50"
          >
            {saving === "harness" ? "Saving…" : "Save"}
          </button>
        </div>
        <div className="flex items-center gap-2">
          <label htmlFor="runtime-retries" className="w-36 shrink-0 text-xs text-muted-foreground">
            Retries per turn
          </label>
          <input
            id="runtime-retries"
            data-testid="runtime-retries"
            inputMode="numeric"
            value={currentRetries}
            onChange={(e) => setRetries(e.target.value)}
            disabled={rulesQuery.isLoading}
            title="Provider-call retries after the first attempt (0 disables, max 10)"
            className="h-8 min-w-0 flex-1 rounded-md border border-input bg-background px-2 font-mono text-xs focus:outline-none focus:ring-1 focus:ring-ring"
          />
          <button
            type="button"
            onClick={() => void saveRetries()}
            disabled={saving !== null}
            data-testid="runtime-retries-save"
            className="h-8 shrink-0 rounded-md border border-border px-2.5 text-xs font-medium hover:bg-muted disabled:opacity-50"
          >
            {saving === "retries" ? "Saving…" : "Save"}
          </button>
        </div>
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          Retries cover transient provider failures only (429 / 5xx / network);
          auth, bad-request, quota, and context-overflow never retry. Unset
          turns resolve to no registered harness fail loud as
          harness_unresolved — nothing silently runs elsewhere.
        </p>
      </CardContent>
    </Card>
  );
}

export function ProvidersSettings() {
  const qc = useQueryClient();
  const { pushNotification } = useApp();
  const [keys, setKeys] = useState<Record<string, string>>({});
  const [saving, setSaving] = useState<string | null>(null);
  const [openPage, setOpenPage] = useState<string | null>(null);

  const { data, isLoading } = useQuery({
    queryKey: ["providers"],
    queryFn: () => api.listProviders(),
  });

  const refresh = () => qc.invalidateQueries({ queryKey: ["providers"] });

  const save = async (provider: string) => {
    const key = (keys[provider] ?? "").trim();
    if (!key) {
      pushNotification("warning", `Paste an API key for ${provider} first.`);
      return;
    }
    setSaving(provider);
    try {
      const res = await api.setCredential(provider, key);
      setKeys((prev) => ({ ...prev, [provider]: "" }));
      await refresh();
      const pushed = res.pushed.length ? ` (pushed to ${res.pushed.length} opencode store${res.pushed.length === 1 ? "" : "s"})` : "";
      pushNotification("success", `Key saved for ${provider}${pushed}.`);
    } catch (err) {
      pushNotification("error", `Failed to save key: ${(err as Error).message}`);
    } finally {
      setSaving(null);
    }
  };

  const remove = async (provider: string) => {
    try {
      await api.deleteCredential(provider);
      await refresh();
      pushNotification("success", `Sweave key removed for ${provider}.`);
    } catch (err) {
      pushNotification("error", `Failed to remove key: ${(err as Error).message}`);
    }
  };

  const importAll = async (providers?: string[]) => {
    try {
      const res = await api.importCredentials(providers);
      await refresh();
      const skipped = (res.skipped ?? []) as { provider?: string; reason?: string }[];
      const skippedNote = skipped.length
        ? ` Skipped: ${skipped.map((s) => `${s.provider ?? "?"} (${s.reason ?? "?"})`).join(", ")}.`
        : "";
      if (res.adopted.length) {
        pushNotification(
          "success",
          `Adopted keys for: ${res.adopted.join(",")}.${skippedNote}`,
        );
      } else if (skipped.length) {
        // Nothing adoptable (OAuth / keyless entries): say why instead
        // of the banner silently persisting.
        pushNotification("warning", `Nothing adopted.${skippedNote}`);
      } else {
        pushNotification("success", "Nothing new to adopt.");
      }
    } catch (err) {
      pushNotification("error", `Import failed: ${(err as Error).message}`);
    }
  };

  const resolve = async (provider: string, choice: "mine" | "theirs") => {
    try {
      const res = await api.resolveCredential(provider, choice);
      await refresh();
      pushNotification(
        "success",
        choice === "mine"
          ? `${provider}: kept ours everywhere (${res.pushed.length} store${res.pushed.length === 1 ? "" : "s"}).`
          : `${provider}: took theirs; all stores converged.`,
      );
    } catch (err) {
      pushNotification("error", `Resolve failed: ${(err as Error).message}`);
    }
  };

  const sync = async () => {
    try {
      await api.syncCredentials();
      await refresh();
      pushNotification("success", "Credential stores synced.");
    } catch (err) {
      pushNotification("error", `Sync failed: ${(err as Error).message}`);
    }
  };

  if (isLoading || !data) {
    return (
      <div className="grid gap-3 sm:grid-cols-2" data-testid="providers-loading">
        {Array.from({ length: 4 }).map((_, i) => (
          <div key={i} className="rounded-xl border border-border bg-card p-4 space-y-3">
            <div className="flex items-center justify-between">
              <Skeleton className="h-3.5 w-20" />
              <Skeleton className="h-5 w-16 rounded-full" />
            </div>
            <Skeleton className="h-2.5 w-full" />
            <Skeleton className="h-8 w-full rounded-lg" />
          </div>
        ))}
      </div>
    );
  }

  return (
    <div className="space-y-3" data-testid="providers-settings">
      <Card>
        <CardHeader className="pb-2">
          <div className="flex items-center justify-between gap-2">
            <div>
              <CardTitle className="text-sm">Provider keys</CardTitle>
              <CardDescription>
                Sweave-canonical keychain: keys live in ~/.sweave/credentials.json and are
                pushed through to the opencode auth stores. Suffixes only — secrets never
                come back to the UI.
              </CardDescription>
            </div>
            <button
              type="button"
              onClick={() => void sync()}
              data-testid="providers-sync"
              title="Adopt new opencode-side keys and push Sweave-side keys out"
              className="rounded-md border border-border px-2.5 py-1.5 text-xs font-medium hover:bg-muted"
            >
              Sync stores
            </button>
          </div>
        </CardHeader>
        {(data.pending_imports ?? []).length > 0 && (
          <CardContent className="pt-0">
            <div className="rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2.5 space-y-2">
              <div className="flex items-center justify-between gap-2">
                <p className="text-xs">
                  {data.pending_imports.length} opencode-side key{data.pending_imports.length === 1 ? "" : "s"} not
                  yet adopted
                </p>
                <div className="flex shrink-0 gap-2">
                  <button
                    type="button"
                    onClick={() => void importAll()}
                    data-testid="providers-import-all"
                    className="rounded-md border border-border px-2.5 py-1.5 text-xs font-medium hover:bg-muted"
                  >
                    Adopt all
                  </button>
                </div>
              </div>
              {data.pending_imports.map((p) => (
                <div
                  key={p.provider}
                  data-testid={`provider-pending-${p.provider}`}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-border bg-background px-2.5 py-1.5"
                >
                  <p className="text-xs">
                    <span className="font-mono font-medium">{p.provider}</span>
                    {p.reason && <span className="text-muted-foreground"> — {p.reason}</span>}
                    {(p.sources ?? []).length > 0 && (
                      <span className="text-muted-foreground">
                        {" "}({(p.sources ?? []).map(shortStoreName).join(" vs ")})
                      </span>
                    )}
                  </p>
                  <div className="flex gap-1.5">
                    <button
                      type="button"
                      onClick={() => void resolve(p.provider, "mine")}
                      data-testid={`provider-keep-${p.provider}`}
                      title="Push our key to every opencode store (backups kept)"
                      className="rounded-md border border-border px-2 py-1 text-[11px] font-medium hover:bg-muted"
                    >
                      Keep mine
                    </button>
                    <button
                      type="button"
                      onClick={() => void resolve(p.provider, "theirs")}
                      data-testid={`provider-take-${p.provider}`}
                      title="Adopt their key and converge all stores onto it (backups kept)"
                      className="rounded-md border border-border px-2 py-1 text-[11px] font-medium hover:bg-muted"
                    >
                      Take theirs
                    </button>
                  </div>
                </div>
              ))}
              <p className="text-[11px] text-muted-foreground">
                Adopt-all flips a two-store disagreement forever (each adopt makes the other
                side "rotated"). Keep-mine / take-theirs writes the winner everywhere at once.
              </p>
            </div>
          </CardContent>
        )}
      </Card>

      <div className="grid gap-3 sm:grid-cols-2">
        {data.providers.map((p: ProviderAvailability) => (
          <Card key={p.id} data-testid={`provider-card-${p.id}`}>
            <CardHeader className="pb-2">
              <div className="flex items-center justify-between">
                <CardTitle className="font-mono text-sm">{p.id}</CardTitle>
                {p.local ? (
                  <Badge variant="muted" data-testid={`provider-status-${p.id}`}>local · no key</Badge>
                ) : p.connected ? (
                  <Badge
                    variant="success"
                    data-testid={`provider-status-${p.id}`}
                    title={`Credential source: ${p.via ?? "unknown"}${p.key_suffix ? ` · …${p.key_suffix}` : ""}`}
                  >
                    connected{p.via ? ` · ${p.via}` : ""}{p.key_suffix ? ` · …${p.key_suffix}` : ""}
                  </Badge>
                ) : (
                  <Badge variant="outline" data-testid={`provider-status-${p.id}`}>no key</Badge>
                )}
              </div>
              <CardDescription className="flex items-center justify-between gap-2">
                <span>{p.models.length} models in catalog</span>
                <button
                  type="button"
                  onClick={() => setOpenPage((cur) => (cur === p.id ? null : p.id))}
                  data-testid={`provider-details-${p.id}`}
                  aria-expanded={openPage === p.id}
                  className="text-xs font-medium text-primary underline-offset-2 hover:underline"
                >
                  {openPage === p.id ? "Hide details" : "Details"}
                </button>
              </CardDescription>
            </CardHeader>
            {openPage === p.id && (
              <CardContent className="pt-0">
                <ProviderPage providerId={p.id} />
              </CardContent>
            )}
            {!p.local && (
              <CardContent className="space-y-2">
                <div className="flex gap-2">
                  <input
                    type="password"
                    value={keys[p.id] ?? ""}
                    onChange={(e) => setKeys((prev) => ({ ...prev, [p.id]: e.target.value }))}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") void save(p.id);
                    }}
                    placeholder={p.connected ? "Replace key…" : "Paste API key…"}
                    autoComplete="off"
                    data-testid={`provider-key-${p.id}`}
                    aria-label={`API key for ${p.id}`}
                    className="h-8 min-w-0 flex-1 rounded-md border border-input bg-background px-2.5 font-mono text-xs placeholder:text-muted-foreground/70 focus:outline-none focus:ring-1 focus:ring-ring"
                  />
                  <button
                    type="button"
                    onClick={() => void save(p.id)}
                    disabled={saving === p.id}
                    data-testid={`provider-save-${p.id}`}
                    className="h-8 shrink-0 rounded-md border border-border px-2.5 text-xs font-medium hover:bg-muted disabled:opacity-50"
                  >
                    {saving === p.id ? "Saving…" : "Save"}
                  </button>
                  {p.connected && p.via === "sweave" && (
                    <button
                      type="button"
                      onClick={() => void remove(p.id)}
                      data-testid={`provider-delete-${p.id}`}
                      title="Remove the Sweave-stored key (env/opencode copies untouched)"
                      className="h-8 shrink-0 rounded-md border border-border px-2.5 text-xs font-medium text-destructive hover:bg-muted"
                    >
                      Remove
                    </button>
                  )}
                </div>
              </CardContent>
            )}
          </Card>
        ))}
      </div>
    </div>
  );
}

/** Parse a dollar field: "" = no limit (null), a number >= 0, or undefined when invalid. */
function parseUsd(raw: string): number | null | undefined {
  const t = raw.trim();
  if (t === "") return null;
  const n = Number(t);
  return Number.isFinite(n) && n >= 0 ? n : undefined;
}

type SpendDraft = { limit: string; period: SpendPeriod; warn: string; perRun: string };

export function SpendingSettings() {
  const qc = useQueryClient();
  const { pushNotification } = useApp();
  const { data } = useQuery<SpendStatus>({
    queryKey: ["spend-status"],
    queryFn: () => api.getSpendStatus(),
  });
  const [draft, setDraft] = useState<SpendDraft | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (!data) {
    return <Skeleton className="h-40 w-full rounded-xl" data-testid="spending-loading" />;
  }
  const g = data.global;
  const form: SpendDraft = draft ?? {
    limit: g.limit_usd == null ? "" : String(g.limit_usd),
    period: g.period,
    warn: String(Math.round(g.warn_at * 100)),
    perRun: data.per_run_default_usd == null ? "" : String(data.per_run_default_usd),
  };
  const set = (patch: Partial<SpendDraft>) => setDraft({ ...form, ...patch });

  const save = async () => {
    const limit = parseUsd(form.limit);
    const perRun = parseUsd(form.perRun);
    const warnPct = Number(form.warn);
    if (limit === undefined || perRun === undefined) {
      setError("Limits are dollar amounts of 0 or more; leave a field empty for no limit.");
      return;
    }
    if (!Number.isFinite(warnPct) || warnPct <= 0 || warnPct > 100) {
      setError("The warning threshold is a percentage between 1 and 100.");
      return;
    }
    setError(null);
    try {
      const next = await api.putSpendConfig({
        global: { limit_usd: limit, period: form.period, warn_at: warnPct / 100 },
        per_run: { limit_usd: perRun },
      });
      qc.setQueryData(["spend-status"], next);
      setDraft(null);
      void qc.invalidateQueries({ queryKey: ["session-spend"] });
      pushNotification("success", "Spending limits saved.");
    } catch (err) {
      pushNotification("error", `Failed to save: ${(err as Error).message}`);
    }
  };

  const reset = async () => {
    try {
      const next = await api.resetSpend();
      qc.setQueryData(["spend-status"], next);
      void qc.invalidateQueries({ queryKey: ["session-spend"] });
      pushNotification("success", "Spending window reset.");
    } catch (err) {
      pushNotification("error", `Reset failed: ${(err as Error).message}`);
    }
  };

  const inputCls =
    "h-8 w-32 rounded-md border border-input bg-background px-2.5 text-xs tabular-nums focus:outline-none focus:ring-1 focus:ring-ring";
  return (
    <Card data-testid="spending-settings">
      <CardHeader className="pb-2">
        <CardTitle className="text-sm">Spending limits</CardTitle>
        <CardDescription>
          The global limit is a hard stop for every session and cannot be loosened per session or
          project. The per-run limit pauses a run and asks you to keep going or stop. Subscription
          providers are measured but never limited.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-xs">
        <p data-testid="spend-window" className="tabular-nums">
          This window: {fmtUsd(g.spent_usd)} pay per use
          {g.limit_usd != null && <> of {fmtUsd(g.limit_usd)}</>}
          {g.subscription_usd > 0 && <> · {fmtUsd(g.subscription_usd)} on subscriptions</>}
          {g.window_start && <> · since {new Date(g.window_start).toLocaleString()}</>}
          {g.halted && <span className="font-semibold text-destructive"> · limit reached</span>}
        </p>
        <div className="grid gap-3 sm:grid-cols-2">
          <label className="space-y-1">
            <span className="block text-muted-foreground">Global limit ($, empty = none)</span>
            <input
              type="number"
              min={0}
              step="0.01"
              value={form.limit}
              onChange={(e) => set({ limit: e.target.value })}
              data-testid="spend-global-limit"
              className={inputCls}
            />
          </label>
          <label className="space-y-1">
            <span className="block text-muted-foreground">Period</span>
            <select
              value={form.period}
              onChange={(e) => set({ period: e.target.value as SpendPeriod })}
              data-testid="spend-period"
              className={inputCls}
            >
              <option value="day">day</option>
              <option value="month">month</option>
              <option value="manual">until I reset</option>
            </select>
          </label>
          <label className="space-y-1">
            <span className="block text-muted-foreground">Warn at (% of the global limit)</span>
            <input
              type="number"
              min={1}
              max={100}
              value={form.warn}
              onChange={(e) => set({ warn: e.target.value })}
              data-testid="spend-warn"
              className={inputCls}
            />
          </label>
          <label className="space-y-1">
            <span className="block text-muted-foreground">Default per-run limit ($, empty = off)</span>
            <input
              type="number"
              min={0}
              step="0.01"
              value={form.perRun}
              onChange={(e) => set({ perRun: e.target.value })}
              data-testid="spend-per-run"
              className={inputCls}
            />
          </label>
        </div>
        {error && (
          <p data-testid="spend-error" className="text-destructive">
            {error}
          </p>
        )}
        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => void save()}
            data-testid="spend-save"
            className="rounded-md border border-border px-2.5 py-1.5 font-medium hover:bg-muted"
          >
            Save
          </button>
          {g.period === "manual" && (
            <button
              type="button"
              onClick={() => void reset()}
              data-testid="spend-reset"
              className="rounded-md border border-border px-2.5 py-1.5 font-medium hover:bg-muted"
            >
              Reset window
            </button>
          )}
          {g.period === "manual" && g.reset_at && (
            <span className="text-muted-foreground">
              last reset {new Date(g.reset_at).toLocaleString()}
            </span>
          )}
        </div>
        <p className="text-muted-foreground">
          A limit stops new model calls; each running session can finish the call it is in, so
          spend can land slightly past the limit (further on the opencode harness, which is stopped
          after the step that crossed it). Session titles use a small model call Sweave does not
          count; none run while the global limit is reached.
        </p>
      </CardContent>
    </Card>
  );
}

/**
 * How much history an engine turn keeps before summarising the older
 * part (`limits.compact_at_tokens`). Empty = the model default, a share
 * of the model's window (400k on a 1M model). A project's
 * `.sweave/config.yaml` may override it.
 */
export function HistorySettings() {
  const qc = useQueryClient();
  const { pushNotification } = useApp();
  const { data } = useQuery<HistorySetting>({
    queryKey: ["history-setting"],
    queryFn: () => api.getHistorySetting(),
  });
  const [draft, setDraft] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  if (!data) {
    return <Skeleton className="h-28 w-full rounded-xl" data-testid="history-loading" />;
  }
  const value = draft ?? (data.compact_at_tokens == null ? "" : String(data.compact_at_tokens));
  const onMillion = Math.round(1_000_000 * data.default_share_of_context);
  const pct = Math.round(data.default_share_of_context * 100);

  const save = async () => {
    const raw = value.trim();
    let next: number | null = null;
    if (raw !== "") {
      const n = Number(raw);
      if (!Number.isInteger(n) || n < 1000) {
        setError("Enter a whole number of tokens, at least 1000, or leave it empty for the default.");
        return;
      }
      next = n;
    }
    setError(null);
    try {
      const saved = await api.putHistorySetting({ compact_at_tokens: next });
      qc.setQueryData(["history-setting"], saved);
      setDraft(null);
      pushNotification("success", "History size saved.");
    } catch (err) {
      pushNotification("error", `Failed to save: ${(err as Error).message}`);
    }
  };

  return (
    <Card data-testid="history-settings">
      <CardHeader className="pb-2">
        <CardTitle className="text-sm">History size</CardTitle>
        <CardDescription>
          Every step re-reads the conversation so far, so a longer history makes each later step
          cost more. Past this size the engine summarises the older part once and keeps going.
          Empty uses the default: {pct}% of the model&apos;s context ({onMillion.toLocaleString("en-US")}{" "}
          tokens on a 1M model). A lower value is cheaper but a summary can drop a detail.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3 text-xs">
        <label className="space-y-1">
          <span className="block text-muted-foreground">Summarise at (tokens, empty = default)</span>
          <input
            type="number"
            min={1000}
            step={1000}
            value={value}
            onChange={(e) => setDraft(e.target.value)}
            data-testid="history-compact-at"
            className="h-8 w-40 rounded-md border border-input bg-background px-2.5 text-xs tabular-nums focus:outline-none focus:ring-1 focus:ring-ring"
          />
        </label>
        {error && (
          <p data-testid="history-error" className="text-destructive">
            {error}
          </p>
        )}
        <button
          type="button"
          onClick={() => void save()}
          data-testid="history-save"
          className="rounded-md border border-border px-2.5 py-1.5 font-medium hover:bg-muted"
        >
          Save
        </button>
        <p className="text-muted-foreground">
          Applies from each session&apos;s next engine turn. A project&apos;s .sweave/config.yaml can
          set its own value under limits.compact_at_tokens.
        </p>
      </CardContent>
    </Card>
  );
}

function SystemSettings({ harnesses }: { harnesses: HarnessInfo[] }) {
  return (
    <div className="grid gap-3 sm:grid-cols-2">
      {harnesses.map((h) => (
        <Card key={h.name}>
          <CardHeader className="pb-2">
            <div className="flex items-center justify-between">
              <CardTitle className="text-sm">{h.display_name ?? h.name}</CardTitle>
              <Badge variant="muted">{h.version}</Badge>
            </div>
          </CardHeader>
          <CardContent className="space-y-2 text-xs">
            <div className="flex flex-wrap gap-1">
              {h.providers.map((p) => (
                <Badge key={p} variant="outline" className="text-[10px]">
                  {p}
                </Badge>
              ))}
            </div>
            <p className="text-muted-foreground">{h.models.length} models available</p>
          </CardContent>
        </Card>
      ))}
    </div>
  );
}
