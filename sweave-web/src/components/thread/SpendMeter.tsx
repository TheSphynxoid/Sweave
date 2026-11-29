/**
 * Session spend meter + global halt banner (spend limits, 2026-11-29).
 *
 * The chip shows this session's latest run (spend / its per-run limit)
 * and the global window (spend / the global limit), coloured normal /
 * amber (at the warn threshold, or a run waiting on its keep/stop
 * question) / red (halted). Clicking it opens the per-session
 * controls: arm or disarm the per-run limit, an optional per-run
 * amount, hide the meter. Hiding hides the chip only — the halt
 * banner shows on every session while the global limit is reached.
 *
 * One query (`["session-spend", id]`, `GET /api/spend/session/{id}`)
 * feeds both. Freshness: every 3 s while this session's turn runs,
 * otherwise on WS events (`spend.warning`, `session.spend_changed`,
 * the session's messages and status changes). The dev lab renders
 * without a WSProvider; default to unsubscribed there.
 */
import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { CircleDollarSign, OctagonAlert } from "lucide-react";
import { api } from "@/api/client";
import { useWS } from "@/context/WSProvider";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import type { SessionSpend, SessionSpendPatch } from "@/types";
import { cn } from "@/utils/cn";

/** `$1.23`; unknown figures read "unpriced", never `$0`. */
export function fmtUsd(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return "unpriced";
  return `$${value.toFixed(2)}`;
}

function pair(spent: number, limit: number | null): string {
  return limit == null ? `${fmtUsd(spent)} · no limit` : `${fmtUsd(spent)} / ${fmtUsd(limit)}`;
}

type Tone = "normal" | "warn" | "halted";

export function spendTone(s: SessionSpend): Tone {
  if (s.global.halted) return "halted";
  const g = s.global;
  if (s.run?.waiting) return "warn";
  if (g.limit_usd != null && g.spent_usd >= g.warn_at * g.limit_usd) return "warn";
  if (s.run?.limit_usd != null && s.run.spent_usd >= s.run.limit_usd * g.warn_at) return "warn";
  return "normal";
}

function useSessionSpend(sessionId: string | null) {
  const qc = useQueryClient();
  const [running, setRunning] = useState(false);
  let subscribe: ((event: string, handler: (envelope: { data?: unknown }) => void) => () => void) | null =
    null;
  try {
    subscribe = useWS().subscribe;
  } catch {
    subscribe = null;
  }
  useEffect(() => {
    if (!subscribe || !sessionId) return;
    const refetch = () => void qc.invalidateQueries({ queryKey: ["session-spend", sessionId] });
    const offs = [
      subscribe("spend.warning", refetch),
      subscribe("session.spend_changed", (env) => {
        const data = (env as { data?: { id?: unknown } })?.data;
        if (data?.id === sessionId) refetch();
      }),
      subscribe("message.added", (env) => {
        const data = (env as { data?: { session_id?: unknown } })?.data;
        if (data?.session_id === sessionId) refetch();
      }),
      subscribe("delegation.status_changed", (env) => {
        const data = (env as { data?: { session_id?: unknown; status?: unknown; kind?: unknown } })?.data;
        if (data?.session_id === sessionId && data?.kind === "chat") {
          setRunning(data.status === "running" || data.status === "queued");
        }
        refetch();
      }),
    ];
    return () => offs.forEach((off) => off());
  }, [subscribe, qc, sessionId]);
  useEffect(() => setRunning(false), [sessionId]);
  return useQuery<SessionSpend>({
    queryKey: ["session-spend", sessionId],
    queryFn: () => api.getSessionSpend(sessionId as string),
    enabled: !!sessionId,
    refetchInterval: running ? 3000 : false,
  });
}

const TONE_CLASS: Record<Tone, string> = {
  normal: "border-border bg-muted/40 text-foreground",
  warn: "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300",
  halted: "border-destructive/40 bg-destructive/10 text-destructive",
};

/** The per-session controls (popover body). Exported so tests mount it
 * directly: a bare Radix popover hangs jsdom (docs/GOTCHAS.md). */
export function SpendControls({ sessionId, data }: { sessionId: string; data: SessionSpend }) {
  const qc = useQueryClient();
  const [override, setOverride] = useState(
    data.run_limit_override_usd != null ? String(data.run_limit_override_usd) : "",
  );
  const [error, setError] = useState<string | null>(null);

  const send = async (changes: SessionSpendPatch) => {
    await api.patchSessionSpend(sessionId, changes);
    void qc.invalidateQueries({ queryKey: ["session-spend", sessionId] });
  };
  const armed = data.run?.armed ?? data.run_limit_armed ?? false;
  const saveOverride = () => {
    const raw = override.trim();
    if (raw === "") {
      setError(null);
      void send({ run_limit_override_usd: null });
      return;
    }
    const n = Number(raw);
    if (!Number.isFinite(n) || n < 0) {
      setError("Enter an amount of 0 or more, or leave it empty for the default.");
      return;
    }
    setError(null);
    void send({ run_limit_override_usd: n });
  };

  return (
    <div data-testid="spend-controls" className="space-y-2.5 text-xs">
      <label className="flex items-center justify-between gap-2">
        <span>Per-run limit for this session</span>
        <button
          type="button"
          role="switch"
          aria-checked={armed}
          data-testid="spend-arm"
          onClick={() => void send({ run_limit_armed: !armed })}
          className={cn(
            "rounded-md border px-2 py-0.5 font-medium",
            armed ? "border-primary/50 bg-primary/10" : "border-border",
          )}
        >
          {armed ? "Armed" : "Off"}
        </button>
      </label>
      <div className="space-y-1">
        <span className="text-muted-foreground">Amount for this session (empty = the default)</span>
        <div className="flex gap-1.5">
          <input
            type="number"
            min={0}
            step="0.01"
            value={override}
            onChange={(e) => setOverride(e.target.value)}
            data-testid="spend-override"
            aria-label="Per-run amount for this session in dollars"
            className="h-7 min-w-0 flex-1 rounded-md border border-input bg-background px-2 tabular-nums"
          />
          <button
            type="button"
            data-testid="spend-override-save"
            onClick={saveOverride}
            className="h-7 rounded-md border border-border px-2 font-medium hover:bg-muted"
          >
            Set
          </button>
        </div>
        {error && (
          <p data-testid="spend-override-error" className="text-destructive">
            {error}
          </p>
        )}
      </div>
      <button
        type="button"
        data-testid="spend-hide"
        onClick={() => void send({ spend_meter_visible: false })}
        className="text-muted-foreground underline-offset-2 hover:underline"
      >
        Hide the meter
      </button>
    </div>
  );
}

export function SpendMeter({ sessionId }: { sessionId: string | null }) {
  const qc = useQueryClient();
  const { data } = useSessionSpend(sessionId);
  const [open, setOpen] = useState(false);

  useEffect(() => setOpen(false), [sessionId]);

  if (!sessionId || !data) return null;

  if (!data.meter_visible) {
    const show = async () => {
      await api.patchSessionSpend(sessionId, { spend_meter_visible: true });
      void qc.invalidateQueries({ queryKey: ["session-spend", sessionId] });
    };
    return (
      <button
        type="button"
        data-testid="spend-show"
        title="Show the spend meter"
        onClick={() => void show()}
        className="rounded-md p-1 text-muted-foreground hover:bg-muted"
      >
        <CircleDollarSign size={14} />
      </button>
    );
  }

  const tone = spendTone(data);
  return (
    // A portalled popover: the usage bar's row scrolls (overflow auto)
    // and clipped an in-place dropdown (found in the live check).
    <Popover open={open} onOpenChange={setOpen}>
      <PopoverTrigger asChild>
        <button
          type="button"
          data-testid="spend-meter"
          className={cn(
            "flex shrink-0 items-center gap-1.5 whitespace-nowrap rounded-full border px-2.5 py-0.5 text-[11px] font-medium tabular-nums",
            TONE_CLASS[tone],
          )}
          title="Spend: this run, and the global window"
        >
          <CircleDollarSign size={12} />
          {data.run ? (
            <span>run {pair(data.run.spent_usd, data.run.limit_usd)}</span>
          ) : (
            <span>no run yet</span>
          )}
          <span className="opacity-60">·</span>
          <span>global {pair(data.global.spent_usd, data.global.limit_usd)}</span>
          {data.run?.waiting && <span className="font-semibold">· waiting for you</span>}
          {tone === "halted" && <span className="font-semibold">· halted</span>}
        </button>
      </PopoverTrigger>
      <PopoverContent align="end" className="w-72 p-3">
        <SpendControls key={sessionId} sessionId={sessionId} data={data} />
      </PopoverContent>
    </Popover>
  );
}

export function SpendHaltBanner({ sessionId }: { sessionId: string | null }) {
  const { data } = useSessionSpend(sessionId);
  if (!data?.global.halted) return null;
  const g = data.global;
  return (
    <div
      data-testid="spend-halt-banner"
      role="alert"
      className="flex items-center gap-2 border-b border-destructive/30 bg-destructive/10 px-4 py-2 text-xs text-destructive"
    >
      <OctagonAlert size={14} />
      <span>
        Global spending limit reached: {fmtUsd(g.spent_usd)} of {fmtUsd(g.limit_usd)} this {g.period}{" "}
        window. New model calls are refused until the window resets or you raise the limit in
        Settings → Spending.
      </span>
    </div>
  );
}
