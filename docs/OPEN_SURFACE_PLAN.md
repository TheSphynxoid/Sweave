# Open surface (observability + hooks) — plan of record

**Status:** planned 2026-11-30 (rulings + shape; steps are detailed when
the plan is scheduled). Not started. Order against run5 and B4: ask-user.

## Rulings (user-locked 2026-11-30)

1. **An open surface, not vendor support.** Sweave publishes its own
   versioned, secured surface; LangSmith, LangWatch, Langfuse, Phoenix
   or an OpenTelemetry pipeline are *consumers* anyone can write. No
   vendor SDK in the core.
2. **Two phases.** Phase 1 *observe* (read + event stream + observe-only
   hooks). Phase 2 *control* (hooks that can veto) starts only after
   Phase 1 is validated: a validated stream makes control cheaper to
   build and to trust.

## The question (A1)

What does an operator or an outside tool need to see, and later to
stop, that today needs a person reading journals? Run4's diagnosis was
done by hand-parsing engine journals: calls per step (91 of 111 single
calls), edit churn (31 of 67 edits were renumbers), a task reviewed
twice, one serial `pytest` of ~23 min. Gaps:

- per-tool-call time and what each call was;
- one tree per user request (orchestrator → specialist → reviewer);
- run-over-run comparison (hardening plan B3, Stats half);
- outcome labels (was a review needed?) for the study harness (B5 item 3).

Prior art: `docs/USAGE_LEDGER_PLAN.md` ("derive, don't instrument");
`docs/PLUGGABLES_PLAN.md` §7 (LangSmith/Langfuse cover output
observability; none sits inside a live orchestrator's records).

## Starting point (verified against the code 2026-11-30)

| Invariant | Owner today |
|---|---|
| What a delegation is and how it ended | `DelegationStore.add/update/update_if` → `_persist` (`sweave/runtime/delegation_store.py`), one store per project |
| What happened inside a delegation | `TraceLog.append` (`sweave/runtime/trace_log.py`) |
| Which build produced it | `process_build_stamp()` (`sweave/version.py`); records and traces carry projections |
| Live UI updates | `WSEventBus.publish` (`sweave/web/events.py`), **44 call sites**; vocabulary "locked in M1.prep" but unversioned; payloads include tool inputs, thinking and chat deltas; `MAX_SUBSCRIBERS = 64` |
| Who may read `/api/*` and `/ws` | `sweave/web/auth.py` (one token gate + origin check) |
| Stats | `sweave/web/routers/stats.py` (`/api/stats/summary`, `/api/stats/watch`); `scripts/watch_run.py` |

The UI bus is **not** the public stream's owner: it has 44 writers and
a UI-shaped vocabulary. Ruling candidate for Phase 1 (recommended): the
public stream is a **projection of record commits** (store writes +
trace appends), one emitter, so the records stay the one owner (A3) and
an event can always be checked against its record.

## Phase 1 — observe

1. **Read surface.** A documented, versioned export of records and
   traces (JSONL), and the Stats Measurement fields (B3's Stats half;
   whichever plan schedules it first owns it, the other points at it).
2. **Public event schema.** Its own version number and compatibility
   rule, separate from the engine protocol (which stays internal). Every
   event carries the build stamp and the ids that place it in the tree
   (session, delegation, parent, tool call).
3. **Transport.** An authenticated stream endpoint (same token gate),
   plus **observe hooks**: commands and webhooks registered in user
   config, fed from a bounded queue. A slow or failing hook never
   blocks or changes a run; drops are counted and visible.
4. **Reference consumer** outside the core (e.g. `examples/otel/`: the
   stream → OTLP spans, GenAI semantic conventions, which are still
   "development" status). It proves the surface is enough; it is not a
   Sweave dependency.

**Validation gate (ends Phase 1):** one dogfood run measured through
the surface alone — the run4 diagnosis (calls per step, tool timings,
the delegation tree, a duplicate review) reproduced from the stream and
export, with no journal parsing — and the reference consumer showing
the same run in an OTLP backend.

## Phase 2 — control (after the Phase 1 gate)

Hooks at named points (before a tool call, before a deferral, before a
review starts) that return **allow or deny
with a reason**. Never rewrite: a rewriting hook becomes a second owner
of the agent's actions (A3). Points, payload and the deny path are
detailed when Phase 2 is scheduled.

## Security (constraints, no knobs — B2)

- **Only the user registers hooks and consumers**, in user config. An
  agent can never add one or edit hook config (else a hook is an
  exfiltration channel). Step: verify the engine's write permission and
  the config routes cannot reach it; pin with a test.
- **Payload tiers**: metadata-only by default; prompts, code and diffs
  only by explicit opt-in. Secrets are redacted in every tier.
- **Local destinations by default**; a non-local URL is an explicit
  opt-in per consumer.
- Command hooks run as the user, with a timeout and no stdin from the
  agent.
- Every surface adds its `docs/SECURITY_PLAN.md` rows in the same
  change, each ✅ only with a pinned test.

## Defaults (B2 policy: evidenced default + knob)

Queue size, hook timeout, default tier, retry count. Each gets its
evidence when Phase 1's steps are detailed.

## Non-goals

- Vendor SDKs or vendor-specific code paths in Sweave.
- Hooks that rewrite tool calls or prompts.
- Making the engine protocol public (the public schema is separate).
- Replacing the UI bus in Phase 1 (it can become a consumer later).

## Open (ask-user)

- Order: before run5, after run5, or after B4.
- Phase 2: when a control hook times out or crashes, fail open or fail
  closed (and per point or global).
- Are public schema version bumps user-locked, like the engine protocol?

## Risks

- Two event vocabularies (UI bus + public) drift. Mitigation: the
  public one is derived from records; a later step can make the UI a
  consumer of it.
- Redaction is never complete; the metadata-only default is the real
  protection.
- A compatibility promise slows the schema down. That is the price of
  a surface others build on, so the version starts at 1 only at the
  Phase 1 gate (0.x before it, no promise).
