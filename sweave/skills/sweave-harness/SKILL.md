---
name: sweave-harness
description: How to use the Sweave delegation tools (defer, ask_human, escalate, verdict, hand_off, report_back, list_specialists) — their result prefixes, statuses, error remedies, and the never-poll rule.
---

# Sweave delegation tools

Plain-text tool results. The first token decides what happened. Ok
prefixes: `queued:`, `done:`, `failed:`, `timeout:`, `escalated:`,
`reported:`, `verdict:`, `Human answer:`, `Human answers:`, `Question `, plus
`list_specialists`' plain list. Failure prefixes: `rejected:` and
`error:`.

## The delegation contract (defer)

`defer` is keyed on what the call returns — read the prefix, not the
`blocking` you passed:

- Returns `done:` — the child's result is **in hand** (`blocking: true`
  resolved the join and the call waited for it). The result is the
  lines after `done: <id> (target=<name>, status=<status>)`. Continue
  the turn; no follow-up is coming for that child. A `defer` returns
  `done:` also when the child landed in `review` (status is spelled
  out).
- Returns `failed:` — the child failed; its `error` text follows
  `failed: <id> (target=<name>)`. Continue the turn (all of `done:`/
  `failed:`/`timeout:` are ok:true — they are outcomes of a successful
  call).
- Returns `queued: <id> (target=<name>)` — accepted, **end your turn**
  with a short status line. This is the opencode/MCP path, fire-and-
  forget children (`blocking: false`), and timed-out waits. The
  follow-up turn delivers the result.
- Returns `timeout: <id> still running — it lands in the Children
  lane; do not re-defer` — the turn's deadline expired before the
  child settled. Do NOT re-defer; it arrives via the Children lane.

Harness difference, one line: the engine path joins in-turn — a
joined `defer` returns `done:`/`failed:` with the child's result —
while the opencode path returns `queued:` + a synthesis turn.

**Never poll.** Do not re-defer the same task, and do not read
`.sweave/delegations.json` or any other state file to watch a child —
the result is in your tool result (`done:`/`failed:`) or the engine
re-invokes you with it (`queued:`/`timeout:`).

**Review choice (optional).** `defer` takes `review: true|false` — your
explicit choice on the automatic reviewer. Omitted = reviewed as today.
`review: false` = no automatic reviewer for that child: it still lands
in `review` for the human to promote (the promote card and
`needs_attention` are unchanged), so you skip the reviewer, not the
review. A skip REQUIRES a non-empty `review_reason` (at most 2000
chars) — a skip without one is rejected, fix the call and retry.
`review_reason` without an explicit `review` is also rejected (the
delegator's rationale already has `reason`). `review: true` needs no
reason.

For every `queued:` path the synthesis wait is bounded by the turn
timeout. If a joined child is still unsettled at the deadline, the
synthesis says so ("Join coverage PARTIAL") — don't treat the missing
child as complete; it lands in the Children lane when it settles
(check there, or defer a fresh ask). Fire-and-forget children
(`blocking: false`) also land in the Children lane, with no follow-up
turn guaranteed.

## Child statuses

| Status | Meaning |
|---|---|
| `queued` / `running` | submitted / executing |
| `review` | **waiting on the human** to promote, not on you |
| `done` / `failed` | terminal |

Join-settled statuses (a joined child counts as delivered on any of
them): `done`, `failed`, `review`. A `review` child may also carry a
review request; the synthesis note names the reviewer path. Promote is
the human's call.

## Result prefixes per tool

| Tool | Ok | Failure |
|---|---|---|
| `defer` | `done: <id> (target=<name>, status=<status>)` + output, `failed: <id> (target=<name>)` + error, `timeout: <id> still running — it lands in the Children lane; do not re-defer`, `queued: <id> (target=<name>)` | `rejected:`, `error:` |
| `hand_off` | `queued: <id> session <sid>`, `escalated: awaiting human confirmation (handoff <id>); nothing else to call, say so in your reply and end your turn` | `rejected:`, `error:` |
| `report_back` | `reported: <id> (delivered to the session that handed off; do not call report_back again)` | `rejected:`, `error:` |
| `ask_human` | `Human answer: <answer>`; batch of 2+: `Human answers:\n1) Q: … A: …`; unresolved: `Question <status> — proceed with best judgment.` | `rejected:`, `error:` |
| `escalate` | `escalated: <id> (to orchestrator; your turn continues — state the block in your summary too)` | `rejected:`, `error:` |
| `verdict` | `verdict: <decision> recorded on <id> (<agent>); …` then the fix outcome (`fix round N started (<fix id>, agent <a>)`, `fix round N proposed …; the human starts it`, or `no fix round: <reason>`) | `rejected:`, `error:` |
| `list_specialists` | one `<name> -- <description>` per line, or `(no specialists available)` | `error:` |
| unknown tool name | — | `rejected: unknown sweave tool: <name>` |

`escalated:` from `hand_off` means the human must approve the handoff:
say so in your reply and end your turn — no other tool call is needed.
`escalated:` from `escalate` is a non-blocking notice to the
orchestrator: your turn continues; state the block in your summary too.

## verdict: a reviewer's decision

Offered only to a reviewer started on a finished task (the task sits
in `review`). Call it **once, at the end**: `decision` is `approve`
or `request_changes`; `request_changes` needs `comments` naming the
blocking findings with file references. The verdict is recorded on
the task you were started on — you never name it, and you cannot
judge any other record. A `request_changes` verdict starts the fix
round (or proposes it for the human, per the project's review
setting); the orchestrator's next turn sees the verdict. Approving
does not promote: promote stays the human's call.

Use `verdict`, not `escalate`, for the review outcome: an escalation
reaches only an orchestrator turn that is still running. A
`rejected:` line says why (not a reviewer, the task is no longer in
review, a verdict is already on record) — then give the verdict in
your final summary instead and end your turn.

## Error remedies

Every failure names a cause. Three remedy classes:

| Prefix / cause | Remedy |
|---|---|
| `rejected: no delegation identity on this turn (runtime wiring — end your turn and report it; do not invent an id)` | **harness fault — do not retry**; never invent an id; end your turn and report it |
| `rejected: specialist busy …` | the specialist has an unsettled child on this chain — end your turn; **its result arrives in a follow-up turn**, or pick a different target |
| `rejected: depth …` / `rejected: chain budget exceeded …` | chain cap hit — wrap up the chain or let a child settle, then **fix the call and retry** |
| `rejected: '<field>' is required …`, `rejected: 'estimate' must be an object …`, `rejected: 'blocking' must be a boolean …`, `rejected: 'review' must be a boolean …`, `rejected: 'review_reason' is required when review is false` / `only valid when 'review' is stated` / `must be at most 2000 characters …`, `rejected: at most 5 questions per ask_human call …`, `rejected: unknown sweave tool: <name>`, `rejected: only the orchestrator can …` | malformed call — **fix the call and retry** |
| `error: <message>` | transport/server failure — **harness fault, do not retry** blindly; report the message and end your turn |
| a child `failed:` with `spend_halted` (global spending limit reached), `spend_stopped` (the human stopped the run at its per-run limit), `spend_unpriced` (a limit is armed but the model's spend cannot be counted) or `spend_gate_unreachable` (no spend verdict, no call was made) | a **spending limit**, not a fault in the work — **do not re-defer** (every model call is refused until the human acts); tell the human which limit stopped it and end your turn |

Server rejections come back verbatim and already carry their remedy —
read the rest of the line before deciding anything. The one
**harness-fault, do-not-retry** rejection every tool can return:
`no delegation identity on this turn (runtime wiring — end your turn
and report it; do not invent an id)`.

## ask_human: how to ask well

- Single ask: `question` (string) + `options` (list of strings,
  optional). Free text is always available.
- Batch: `questions: [{question, options?}]`, max 5 — one card, the
  human answers every question before the turn continues. `questions`
  wins over `question` when both are present.
- Batch answers come back as `Human answers:` with one `N) Q: … A: …`
  line per question; a skip applies to the whole batch ("proceed with
  best judgment").
- No multi-select today. Batch related questions instead of calling
  `ask_human` repeatedly; never batch unrelated ones. Don't use it for
  repo-factual questions — read the files.

## Scratch folder

Each delegation gets a per-delegation scratch folder pre-granted for
read and write — the turn prompt names it (`Scratch folder
(pre-granted for read and write): …`); write scratch/temp files there
and they never ask. Other temp paths may ask; an "always allow" on one
covers that path's folder and everything under it, except guarded
folders (a drive root, the home folder, a folder containing or inside
a secret store, or a folder with more than N subfolders — the
per-project limit), which stay exact-path — the ask card says which
it is.
