---
name: sweave-harness
description: How to use the Sweave delegation tools (defer, ask_human, escalate, hand_off, report_back, list_specialists) — their result prefixes, statuses, error remedies, and the never-poll rule.
---

# Sweave delegation tools

Plain-text tool results. The first token decides what happened. Ok
prefixes: `queued:`, `escalated:`, `reported:`, `Human answer:`,
`Human answers:`, `Question `, plus `list_specialists`' plain list.
Failure prefixes: `rejected:` and `error:`.

## The delegation contract (defer)

`defer` returns `queued: <id> (target=<name>)` **immediately** — the
call never blocks, whatever you passed for `blocking`. `blocking`
answers "does the join wait-set include this child", not "does the
call wait". The follow-up synthesis turn delivers the child's result.

After any `queued:` result: end your turn with a short status line.
**Never poll.** Do not re-defer the same task, and do not read
`.sweave/delegations.json` or any other state file to watch a child —
the engine re-invokes you with the results.

The synthesis wait is bounded by the turn timeout. If a joined child
is still unsettled at the deadline, the synthesis says so ("Join
coverage PARTIAL") — don't treat the missing child as complete; it
lands in the Children lane when it settles (check there, or defer a
fresh ask). Fire-and-forget children (`blocking: false`) also land in
the Children lane, with no follow-up turn guaranteed.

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
| `defer` | `queued: <id> (target=<name>)` | `rejected:`, `error:` |
| `hand_off` | `queued: <id> session <sid>`, `escalated: awaiting human confirmation (handoff <id>); nothing else to call, say so in your reply and end your turn` | `rejected:`, `error:` |
| `report_back` | `reported: <id> (delivered to the session that handed off; do not call report_back again)` | `rejected:`, `error:` |
| `ask_human` | `Human answer: <answer>`; batch of 2+: `Human answers:\n1) Q: … A: …`; unresolved: `Question <status> — proceed with best judgment.` | `rejected:`, `error:` |
| `escalate` | `escalated: <id> (to orchestrator; your turn continues — state the block in your summary too)` | `rejected:`, `error:` |
| `list_specialists` | one `<name> -- <description>` per line, or `(no specialists available)` | `error:` |
| unknown tool name | — | `rejected: unknown sweave tool: <name>` |

`escalated:` from `hand_off` means the human must approve the handoff:
say so in your reply and end your turn — no other tool call is needed.
`escalated:` from `escalate` is a non-blocking notice to the
orchestrator: your turn continues; state the block in your summary too.

## Error remedies

Every failure names a cause. Three remedy classes:

| Prefix / cause | Remedy |
|---|---|
| `rejected: no delegation identity on this turn (runtime wiring — end your turn and report it; do not invent an id)` | **harness fault — do not retry**; never invent an id; end your turn and report it |
| `rejected: specialist busy …` | the specialist has an unsettled child on this chain — end your turn; **its result arrives in a follow-up turn**, or pick a different target |
| `rejected: depth …` / `rejected: chain budget exceeded …` | chain cap hit — wrap up the chain or let a child settle, then **fix the call and retry** |
| `rejected: '<field>' is required …`, `rejected: 'estimate' must be an object …`, `rejected: 'blocking' must be a boolean …`, `rejected: at most 5 questions per ask_human call …`, `rejected: unknown sweave tool: <name>`, `rejected: only the orchestrator can …` | malformed call — **fix the call and retry** |
| `error: <message>` | transport/server failure — **harness fault, do not retry** blindly; report the message and end your turn |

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
