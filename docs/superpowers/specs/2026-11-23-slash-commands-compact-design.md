# Slash commands and `/compact` — design

Status: draft for approval (2026-11-23). Builds on A2b compaction
(`docs/HARNESS_HARDENING_PLAN.md`, `sweave-engine/src/sessions.js`).

## Intent

Users expect to compact a conversation on demand, as other agents allow,
rather than wait for the engine's automatic trigger at 0.8 of the history
budget. Exposing `/compact` needs a command surface in the chat box, and
that surface is the traditional one: `/name args`. Skills ride the same
surface, so `/skill-name args` starts a turn with that skill loaded.

Compaction should also be **visible**: today it happens silently inside
the engine loop. The user should watch it happen (the model's thinking
while it writes the summary, then the summary itself), the way OpenCode
shows its summarize step. This applies to automatic compactions too.

## Goals

- `/compact [focus]` compacts the session now; optional focus text steers
  the summary ("keep the API decisions, drop the test noise").
- A `/` menu in the chat box lists the commands and the session's skills,
  filters as you type, and says why a command is unavailable.
- `/skill-name args` sends a turn whose prompt starts with the skill's full
  SKILL.md body plus the arguments.
- Every compaction, manual or automatic, shows in the thread as a block:
  live thinking while it runs, then the summary (collapsed), messages
  covered, files read/changed, and a fallback flag when the summary call
  failed.

## Non-goals

- OpenCode sessions (user ruling 2026-11-23: native engine only for now;
  OpenCode support itself may be dropped). On an OpenCode session
  `/compact` is listed as unavailable with the reason.
- User-defined command files (`.sweave/commands/*.md` style). Skills
  already cover "a named prompt you can invoke".
- Other built-in commands. The registry is built to take more (`/help`,
  `/model`, `/clear` are obvious later candidates), but only `/compact`
  ships.
- A per-project knob for the automatic thresholds (still open in A2b).

## Anti-goals (would be a failure even if it works)

- A compaction that rewrites the journal. The A2b invariant holds: a
  compaction is a record on the engine session; undo/revert keep working.
- A manual compaction running while a turn runs on the same session.
- The transcript showing the expanded skill body as if the user typed it.
  The record keeps what the user typed (`/name args`); only the prompt
  the model sees carries the body (A2: one referent per record).
- Compaction events leaking into the assistant's answer text.

## Approaches considered (user picked B, 2026-11-23)

| | How | Trade-off |
|---|---|---|
| A. New engine route `POST /compact` | Standalone summary call | Duplicates `/run`'s model/provider/key resolution; new protocol surface, likely a v4→v5 bump (user-locked) |
| **B. Optional `/run` field `compact`** (picked) | A run that compacts and ends without a model step or a new user message | Additive like `max_steps`, no bump; reuses model resolution, abort, telemetry |
| C. Flag the next turn | Compact at the start of the next message | No feedback until you send something; defeats "compact now" |

## Design

### Owners (anti-confusion A3)

| Invariant | Owner | Consumers |
|---|---|---|
| What a compaction is, what it covers, the effective history | `sweave-engine/src/sessions.js` (unchanged owner) | `loop.js`, `serve.js` |
| Which commands exist and whether one is available for a session | new `sweave/chat/commands.py` (one registry) | the list route, the message route, the UI menu |
| The SSE event vocabulary | `sweave/engine/protocol.py` `TRACE_EVENT_NAMES` (mirrored in `serve.js`) | `harness/engine.py`, `stats/run_watch.py` |
| One turn at a time per session | `ChatLoop` per-session lock (unchanged) | the compact command runs under it |
| Skill discovery | `discover_skills` / `read_skill_body` in `sweave/chat/context.py` | the registry |

### Engine (`sweave-engine/`)

- `/run` gains optional `compact: { focus?: string }` (validated in
  `serve.js` and `RUN_REQUEST_OPTIONAL`; `focus` a string ≤ 2000 chars).
  When `compact` is present, `composed_prompt` may be empty and no user
  message is appended.
- A compact run calls the same summary path the automatic one uses
  (extract the block in `loop.js` into one function both call), with two
  differences: it skips the 0.8 threshold, and the focus text is appended
  to `COMPACTION_INSTRUCTION`. Coverage for a manual compaction: the
  whole effective history except the pinned user messages and the newest
  complete step (so the summary has something verbatim after it).
  Builder's call on the exact tail rule, but it must never start the kept
  range with a tool result (A2b rule). Nothing to cover → the run ends
  with `done` and a `compaction` event `phase: "skipped"`, reason
  "nothing to compact".
- **Visibility.** One new event name, `compaction`, with `phase`:
  `started {id, trigger: "manual"|"auto", focus?}`,
  `reasoning {text}`, `text {text}` (the summary streaming),
  `done {id, coveredMessages, filesRead, filesChanged, fallback, summary}`,
  `skipped {reason}`. The summary call's `onReasoning`/`onToken` (no-ops
  today) feed it. The existing `step.boundary` reason `compaction` stays
  as the token/cost record (the watcher already counts it). This adds a
  name to the frozen vocabulary without a version bump: an older Python
  side ignores unknown kinds (the dispatch in `harness/engine.py` falls
  through), an older engine just never emits it. *My call, flagged: the
  vocabulary comment says new shapes are proposed to the transparency
  track first; this design is that proposal.*

### Python

- `sweave/chat/commands.py`: `list_commands(session) -> [Command]` with
  `{name, kind: "builtin"|"skill", description, available, reason}`.
  Built-ins: `compact` (available when the session's harness is the
  native engine and no turn is active). Skills: from `discover_skills`
  for the session's project. A built-in name shadows a skill of the same
  name; the shadowed skill is listed as unavailable with the reason.
- `GET /api/sessions/{id}/commands` returns that list.
- `POST /api/sessions/{id}/messages` gains optional
  `command: {name, args}`. One entry point, so the per-session lock and
  409-on-active-turn apply unchanged.
  - `compact`: no user message is persisted. `ChatLoop` runs an engine
    run with `compact: {focus: args}` on the session's engine session,
    with the model the session's next turn would use. In an orchestrator
    chat that is the orchestrator's engine session only; specialists'
    sessions are their own (a specialist chat in the session tree has
    its own `/compact`).
  - a skill: the user message is persisted as typed (`/name args`); the
    composed prompt is the skill body, then the args, under a short
    header naming the skill. Unknown or unavailable name → 400 with the
    registry's reason, nothing persisted.
- `harness/engine.py` forwards `compaction` events to a new
  `on_compaction` callback and traces them. `ChatLoop` emits
  `chat.compaction` over the WebSocket (thinking/text deltas through the
  existing coalescer pattern) and, on `done`/`skipped`, persists a
  transcript entry of kind `compaction` (trigger, focus, summary,
  thinking, covered, files, fallback). Automatic compactions inside a
  normal turn produce the same entry, ordered before that turn's
  assistant reply.

### UI (`sweave-web/`)

- Composer: typing `/` at the start opens a menu (built-ins first, then
  skills; name + description; unavailable ones greyed with the reason).
  Arrow keys/Enter/Tab select; the selected command fills `/name ` and
  the rest of the line is its args. Sending a line that starts with a
  known `/name` posts `command`; an unknown `/name` is sent as plain
  text (a path like `/usr/bin` must still be sendable).
- Thread: a compaction block. While running: "Compacting conversation
  (manual|automatic)" with live thinking (same rendering as the Thinking
  block). When done: one line ("Compacted N messages · M files"), the
  summary collapsed under it, a fallback badge if the summary call
  failed. Skipped: one muted line with the reason.

### Security register

New rows in `docs/SECURITY_PLAN.md` in the same change: the commands
route (session-scoped, same auth as messages); skill bodies injected into
a prompt come only from `discover_skills` roots (project, global,
built-in), never from a path in the request; `focus` is length-capped and
only ever appended to the summary instruction.

## Testing

- Engine (`node:test`): a compact run with history compacts regardless of
  the threshold, appends no user message, emits
  `compaction` started → reasoning/text → done in order; focus text
  reaches the summary request; nothing to cover → `skipped`; a failed
  summary call → fallback, `done.fallback: true`, the run still ends
  `done`. Automatic compaction emits the same events.
- Python: registry availability (engine vs OpenCode session, active
  turn, shadowed skill); `/messages` with `command` (compact persists no
  user message and a compaction entry; skill persists the typed text and
  composes the body; unknown → 400); `on_compaction` forwarding;
  `run_watch` unaffected (it still counts the `step.boundary`).
- UI (vitest): the menu filters and selects; unknown `/x` sends as text;
  the compaction block renders running/done/fallback/skipped.
- Live gate: a dogfood session, `/compact keep the decisions`, watch the
  block stream, then the next turn's cache-read share (the first real
  post-compaction measurement A2b still lacks).

## Left to the builder

The exact manual tail rule (within the constraints above); the skill
header wording; menu styling within the existing composer; coalescer
intervals (reuse the thinking ones).
