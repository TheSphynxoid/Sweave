/**
 * Display helpers for the delegation detail (UI pass 2026-11-27).
 * Pure functions over the wire shapes; no React.
 */
import type { Delegation, ToolTimelineEntry } from "@/types";

function field(input: unknown, ...keys: string[]): string | null {
  if (!input || typeof input !== "object") return null;
  const rec = input as Record<string, unknown>;
  for (const k of keys) {
    const v = rec[k];
    if (typeof v === "string" && v.trim()) return v.trim();
  }
  return null;
}

/** One line saying what a tool call did: the command, path or pattern. */
export function toolSummary(t: ToolTimelineEntry): string {
  const detail = (t.detail ?? {}) as Record<string, unknown>;
  const fromDetail = typeof detail.command === "string" ? detail.command : null;
  const s =
    fromDetail ??
    field(t.input, "command", "cmd", "filePath", "file_path", "path", "pattern", "query", "url", "agent", "task") ??
    (t.title ? String(t.title) : null) ??
    (typeof t.input === "string" ? t.input : null) ??
    "";
  const line = s.split(/\r?\n/)[0];
  return line.length > 160 ? `${line.slice(0, 159)}…` : line;
}

export type ToolOutcome = "ok" | "failed" | "running" | "aborted" | "unknown";

export function toolOutcome(t: ToolTimelineEntry): ToolOutcome {
  const s = (t.status ?? "").toLowerCase();
  if (t.error || s === "error" || s === "failed") return "failed";
  if (s === "completed") return "ok";
  if (s === "running" || s === "pending") return "running";
  if (s === "aborted") return "aborted";
  return "unknown";
}

/** Milliseconds a call took, when its state carries start and end. */
export function toolMillis(t: ToolTimelineEntry): number | null {
  const start = t.time?.start;
  const end = t.time?.end;
  if (typeof start === "number" && typeof end === "number" && end >= start) return end - start;
  return null;
}

export function fmtMillis(ms: number): string {
  if (ms < 1000) return `${ms}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(s < 10 ? 1 : 0)}s`;
  const m = Math.floor(s / 60);
  return `${m}m ${String(Math.round(s % 60)).padStart(2, "0")}s`;
}

/** Seconds from start (or creation) to completion, or to `now` while live. */
export function runSeconds(d: Pick<Delegation, "started_at" | "created_at" | "completed_at">, now = Date.now()): number | null {
  const start = Date.parse(d.started_at ?? d.created_at);
  if (!Number.isFinite(start)) return null;
  const end = d.completed_at ? Date.parse(d.completed_at) : now;
  if (!Number.isFinite(end) || end < start) return null;
  return (end - start) / 1000;
}

export function isLiveStatus(status: string | null | undefined): boolean {
  return status === "running" || status === "queued";
}
