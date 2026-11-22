// SSE frames on a /run stream, with token coalescing (load bench
// 2026-11-22: one HTTP write per streamed token was ~12% of engine CPU
// at 200 sessions with 20-delta replies; real replies carry hundreds).
//
// Consecutive `token` deltas (and consecutive `reasoning` deltas) on one
// stream merge into one frame, written at most TOKEN_COALESCE_MS after
// the first delta. Any other event writes the pending text first, and
// ending the stream does too, so the frame order and the joined text
// are exactly what the per-token stream carried. The orchestrator joins
// token texts (sweave/harness/engine.py), so a merged frame means the
// same thing. Only bare {event, text} deltas merge; anything else is
// written as is.

export const TOKEN_COALESCE_MS = 30;

const MERGEABLE = new Set(["token", "reasoning"]);
const pending = new WeakMap(); // res -> { event, text, timer }
const hooked = new WeakSet(); // responses whose end() flushes first

function writeFrame(res, obj) {
  res.write(`data: ${JSON.stringify(obj)}\n\n`);
}

function flush(res) {
  const p = pending.get(res);
  if (!p) return;
  pending.delete(res);
  clearTimeout(p.timer);
  // Client gone: the per-token path would have thrown and been caught
  // by the caller; dropping the tail is the same outcome.
  if (res.writableEnded || res.destroyed) return;
  writeFrame(res, { event: p.event, text: p.text });
}

// Every end path in serve.js calls res.end() directly (a dozen sites);
// hooking it here keeps the flush-before-end rule in one place.
function hookEnd(res) {
  if (hooked.has(res)) return;
  hooked.add(res);
  const end = res.end;
  res.end = function endAfterFlush(...args) {
    try {
      flush(res);
    } catch {}
    return end.apply(this, args);
  };
}

export function sseEvent(res, obj) {
  const mergeable =
    obj && MERGEABLE.has(obj.event) && typeof obj.text === "string" && Object.keys(obj).length === 2;
  if (!mergeable) {
    flush(res);
    writeFrame(res, obj);
    return;
  }
  const p = pending.get(res);
  if (p && p.event === obj.event) {
    p.text += obj.text;
    return;
  }
  flush(res);
  hookEnd(res);
  const timer = setTimeout(() => {
    try {
      flush(res);
    } catch {}
  }, TOKEN_COALESCE_MS);
  pending.set(res, { event: obj.event, text: obj.text, timer });
}
