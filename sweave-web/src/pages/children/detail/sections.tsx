/**
 * Delegation detail — tab content components (container-agnostic).
 *
 * These are the presentational building blocks of the tabbed
 * `DetailView` (rescoped Step 4a). Per ruling Q6 the dock-deferred
 * plan, they MUST NOT assume a modal: no `createPortal`, no
 * `document.body` access, no `Escape`-key listeners, no window
 * reads. They are plain functions of props + their own local
 * expand/collapse state so they can graduate into a docked pane
 * later (see docs/SPECIALIST_VIEW_PLAN.md §Q6). The modal chrome
 * (portal, overlay, close affordance, live poll wiring) lives in
 * `DetailView.tsx`.
 *
 * Since the Children redesign (2026-11-27) the tabs themselves live in
 * `DelegationBody.tsx`; this module keeps the shared pieces: the tool
 * card router (`ToolTimelineRow`), the transcript block view (also used
 * by the conversation view) and the frozen-state notice.
 */

import { useState } from "react";
import { Markdown } from "@/components/thread/markdown/Markdown";
import { BashTool } from "@/components/agent-elements/tools/bash-tool";
import { EditTool } from "@/components/agent-elements/tools/edit-tool";
import { AgentToolCard } from "@/components/agent/AgentToolCard";
import { ToolDetailMeta } from "@/components/thread/ToolDetailMeta";
import type {
  ToolTimelineEntry,
  TranscriptBlock,
} from "@/types";

// ---------------------------------------------------------------------------
// Shared helpers (pure — no DOM, no hooks beyond local state)
// ---------------------------------------------------------------------------

function toBashPart(t: ToolTimelineEntry): Record<string, unknown> {
  const state =
    t.status === "completed"
      ? "output-available"
      : t.status === "running"
        ? "input-streaming"
        : "call";
  const input =
    typeof t.input === "object" && t.input
      ? (t.input as Record<string, unknown>)
      : { command: typeof t.input === "string" ? t.input : t.title ?? t.tool ?? "" };
  return {
    id: t.callID,
    toolCallId: t.callID,
    toolName: t.tool ?? "Bash",
    type: "tool-bash",
    state,
    input,
    output: t.output,
    result: t.error ? { error: t.error } : t.output,
    // The BashTool card shows the full command + output; the shared
    // `ToolDetailMeta` (mounted with `hideCommand`) renders exit +
    // truncated from the same additive `detail` blob.
    detail: t.detail ?? null,
  };
}

function isBashTool(t: ToolTimelineEntry): boolean {
  return /bash|shell|terminal|sh$/i.test(t.tool ?? "") || (t.title ?? "").includes("$");
}

/**
 * TOOL_CARDS step 2b: accept camelCase routes alongside snake_case.
 * The engine persists `filePath/oldString/newString/content` (and the
 * backend `detail` builder reads those), but the opencode v2 parts +
 * legacy rows used `file_path/old_string/new_string/path`. Either shape
 * must route to the `EditTool` diff card (snake_case-only used to fall
 * through to the raw `AgentToolCard` dump).
 */
function isEditTool(t: ToolTimelineEntry): boolean {
  const tool = t.tool ?? "";
  if (!/edit|write|create|file|patch/i.test(tool)) return false;
  const input = typeof t.input === "object" && t.input ? (t.input as Record<string, unknown>) : {};
  return (
    "filePath" in input ||
    "file_path" in input ||
    "oldString" in input ||
    "old_string" in input ||
    "newString" in input ||
    "new_string" in input ||
    "path" in input ||
    "content" in input
  );
}

function toEditPart(t: ToolTimelineEntry): Record<string, unknown> {
  const state =
    t.status === "completed"
      ? "output-available"
      : t.status === "running"
        ? "input-streaming"
        : "call";
  const input =
    typeof t.input === "object" && t.input ? (t.input as Record<string, unknown>) : {};
  const isWrite = /write|create/i.test(t.tool ?? "");
  return {
    id: t.callID,
    toolCallId: t.callID,
    // Capitalized so the shared `mapToolInvocationToStep` adapter matches
    // its `case "Write"/"Edit"` branches (the chat path emits lowercase
    // `tool-write`/`tool-edit` and is intentionally left as-is per the
    // Thread.tsx freeze — only the detail surface routes via this type).
    type: isWrite ? "tool-Write" : "tool-Edit",
    state,
    input,
    output: t.output,
    result: t.error ? { error: t.error } : t.output,
    // Feed the additive `detail` blob so the diff card can show the
    // write overwrite green/red (`detail.old_capture` = pre-write
    // bytes) and the create +N line stat. Absent detail degrades to
    // today's input-based diff.
    detail: t.detail ?? null,
  };
}

/**
 * Curated header tools (F6 — parameters + counts, never full dumps):
 * grep / glob / git / todo. These get a one-line audit row from the
 * shared `ToolDetailMeta` renderer and a collapsible raw-JSON toggle
 * (forensics only). Truly unknown tools still get the raw `AgentToolCard`.
 */
function isCuratedMetaTool(t: ToolTimelineEntry): boolean {
  const tool = (t.tool ?? "").toLowerCase();
  return tool === "grep" || tool === "glob" || tool === "git" || tool === "todo";
}

/**
 * Render a single tool timeline entry (TOOL_CARDS step 2b fold-in).
 *
 * Routing:
 *  - bash   → `BashTool` card (full command + output) + `ToolDetailMeta`
 *            with `hideCommand` (command already shown by the card; exit
 *            + truncated still render below it).
 *  - edit/write/create/file/patch → `EditTool` diff card (camelCase
 *            `filePath/oldString/newString/content` AND legacy
 *            snake_case both route here; `detail.old_capture` drives the
 *            write overwrite green/red). This fixes the engine's
 *            camelCase rows that used to fall to the raw `AgentToolCard`.
 *  - grep/glob/git/todo → curated audit row (the shared `ToolDetailMeta`
 *            renderer: pattern/counts/args/titles — F6, NEVER match
 *            content) with a collapsible raw-JSON toggle for forensics.
 *  - read   → curated `ToolDetailMeta` window row (F3) + raw toggle.
 *  - truly unknown tool → the raw `AgentToolCard` dump (last resort).
 *
 * The additive `detail` blob is the single source of shape (same builder
 * the chat surface uses), so the two renderers can never diverge.
 */
export function ToolTimelineRow({ tool }: { tool: ToolTimelineEntry }) {
  const bash = isBashTool(tool);
  const edit = isEditTool(tool);
  const curated = isCuratedMetaTool(tool) || (tool.tool ?? "").toLowerCase() === "read";
  return (
    <li
      key={tool.callID}
      data-testid={`tool-${tool.callID}`}
      className="animate-in fade-in-0 slide-in-from-bottom-1"
    >
      {bash ? (
        <>
          <BashTool part={toBashPart(tool)} />
          {/* The BashTool card already shows `$ command`; suppress the
              duplicate command row but keep exit/truncated (item 1). */}
          <ToolDetailMeta tool={tool.tool ?? ""} detail={tool.detail} hideCommand />
        </>
      ) : edit ? (
        <EditTool part={toEditPart(tool)} isCollapsible />
      ) : curated ? (
        // Curated audit row + collapsible raw JSON (forensics only).
        <CuratedToolRow tool={tool} />
      ) : (
        <AgentToolCard
          tool={tool.tool ?? "tool"}
          status={tool.status ?? "unknown"}
          input={tool.input}
          output={tool.output}
          error={tool.error}
        />
      )}
    </li>
  );
}

/**
 * Curated meta tool row: a one-line audit summary (`ToolDetailMeta`) plus
 * a "raw JSON" expander that reveals the full `input`/`output` the way
 * the old `AgentToolCard` did — but now behind an explicit toggle so the
 * default surface stays scan-safe (F6) and the ugly JSON wall isn't the
 * default.
 */
function CuratedToolRow({ tool }: { tool: ToolTimelineEntry }) {
  const [open, setOpen] = useState(false);
  return (
    <div data-testid={`curated-${tool.callID}`} className="space-y-1.5">
      <ToolDetailMeta tool={tool.tool ?? ""} detail={tool.detail} />
      {(() => {
        // The raw JSON toggle reveals the full additive `detail` blob +
        // input/output/error for forensics — available whenever there is
        // anything to inspect (the curated audit row is the default, so
        // the wall of JSON stays collapsed until asked).
        const hasRaw =
          tool.detail != null ||
          tool.input != null ||
          tool.output != null ||
          (tool.error != null && tool.error !== "");
        if (!hasRaw) return null;
        return (
          <button
            type="button"
            aria-expanded={open}
            aria-label={open ? "Hide raw JSON" : "Show raw JSON"}
            data-testid={`curated-raw-toggle-${tool.callID}`}
            onClick={() => setOpen((v) => !v)}
            className="inline-flex items-center gap-1 rounded border border-border/60 px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground hover:bg-muted hover:text-foreground"
          >
            {open ? "Hide raw JSON" : "Raw JSON"}
          </button>
        );
      })()}
      {open ? (
        <AgentToolCard
          tool={tool.tool ?? "tool"}
          status={tool.status ?? "unknown"}
          input={tool.input}
          output={tool.output}
          error={tool.error}
        />
      ) : null}
    </div>
  );
}

// ---------------------------------------------------------------------------
// Transcript blocks (rescoped 2a) and the frozen-state notice
// ---------------------------------------------------------------------------

/** Frozen-state copy (ruling 4c): replaces the dead bubble / empty
 *  promise when a running turn has produced no transcript yet. */
export function FrozenStateNotice() {
  return (
    <p
      data-testid="transcript-frozen"
      className="flex items-center gap-1.5 px-1 text-xs italic text-muted-foreground/70"
    >
      <span className="typing-dots" aria-hidden>
        <span />
        <span />
        <span />
      </span>
      No output yet — tool running, bounded.
    </p>
  );
}

export function TranscriptBlockView({ block }: { block: TranscriptBlock }) {
  return (
    <li data-testid={`transcript-block-${block.id}`} className="rounded-lg border border-border/60 bg-card/60 p-2.5">
      <div className="flex items-center gap-2 pb-1.5">
        <span className="text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
          {block.role}
        </span>
        <span className="font-mono text-[10px] text-muted-foreground">{block.id}</span>
      </div>
      {block.prompt != null && block.prompt !== "" && (
        <div className="mb-2">
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
            Prompt
          </div>
          <pre className="text-[11px] font-mono whitespace-pre-wrap break-words rounded bg-muted p-2 max-h-64 overflow-auto">
            {block.prompt}
          </pre>
        </div>
      )}
      {block.reasoning != null && block.reasoning !== "" && (
        <div className="mb-2">
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
            Reasoning
          </div>
          <p className="text-xs leading-relaxed text-muted-foreground break-words">
            {block.reasoning}
          </p>
        </div>
      )}
      {block.text != null && block.text !== "" && (
        <div className="mb-2">
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
            Assistant
          </div>
          <Markdown source={block.text} className="text-xs" />
        </div>
      )}
      {block.tools && block.tools.length > 0 && (
        <div className="mb-2">
          <div className="mb-1 text-[10px] font-semibold uppercase tracking-wide text-muted-foreground">
            Tools
          </div>
          <ul className="space-y-2">
            {block.tools.map((t) => (
              <ToolTimelineRow key={t.callID} tool={t} />
            ))}
          </ul>
        </div>
      )}
      {block.tokens && (
        <div className="text-[10px] text-muted-foreground">
          tokens: in {block.tokens.input ?? 0} · out {block.tokens.output ?? 0}
          {block.tokens.reasoning != null ? ` · reasoning ${block.tokens.reasoning}` : ""}
        </div>
      )}
    </li>
  );
}
