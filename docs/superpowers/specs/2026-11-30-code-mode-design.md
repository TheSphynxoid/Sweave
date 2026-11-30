# Code mode — design

**Status:** design, awaiting approval (2026-11-30). Nothing built.
**Part of:** the cost pass (batching line `ef48551`, history setting `b4623ab`).

## 1. Intent

A turn costs *steps × context per step*. Batching (`ef48551`) cuts steps when
calls are independent. It cannot help with **dependent chains**, where each
call needs the previous result: glob → read the hits → grep inside them → read
the matching region. Today every link is a full step that re-reads the whole
conversation, and every intermediate result stays in history.

Code mode gives the model one more engine tool, `script`. The model writes a
short JavaScript program that calls the engine's own tools as functions. The
engine runs it and returns **only what the script logs or returns**. A chain of
N dependent calls costs one step, and the intermediate outputs never enter
the context.

Why now: we want a dogfood run on the Claude API to be affordable, and steps
are the multiplier that remains.

## 2. Goals, non-goals, anti-goals

**Goals**
- Fewer steps, and less tool output in history, on dependent read/search chains.
- Every tool call a script makes is gated, guarded, traced and attributed
  exactly as if the model had made it directly.
- Small memory per running script (the user's stated reason for the runtime
  choice), measured, not assumed.
- No new runtime dependency for the engine beyond one vendored, pinned,
  checksummed `.wasm`.

**Non-goals (v1)**
- Orchestration tools inside scripts (`defer`, `list_specialists`,
  `ask_human`, `escalate`, `hand_off`, `report_back`, `todo`, verdicts). They
  stay native calls.
- TypeScript support. Signatures are *shown* as TypeScript declarations, but
  scripts are plain JavaScript.
- Other languages (MicroPython), tree-sitter tools, a nested-call tree in the
  UI. The C++ layer is meant to make those additions easy later; none ships now.
- The OpenCode harness. This is a native-engine feature.

**Anti-goals (a failure even if it works)**
- A script that can reach files, processes, the network or the engine except
  through the one tool-call bridge.
- A second permission path. If a script's call is decided by anything other
  than the code that decides a direct call, the design has failed (A3).
- Edits that the change log or attribution cannot see.
- On by default before a measured run shows it saves steps.
- Breaking the prompt cache: the tool's description must be stable across a
  session.

## 3. Constraints

- The engine stays zero-dependency Node (DESIGN §8). The `.wasm` is an adoption
  recorded in §8: source pin, license (quickjs-ng, MIT), build recipe, checksum.
- Windows-first: building the `.wasm` needs a toolchain, but **running the
  engine and its tests must not**. The built binary is committed.
- Protocol is v5. The changes here are additive (a body field, an event field),
  so there is no bump. Bumps are user-locked.
- A new surface adds rows to `docs/SECURITY_PLAN.md` in the same change, each ✅
  only with a pinned test.
- Policies ship as evidenced defaults with knobs (B2); the isolation properties
  are invariants, with no knobs.

## 4. Prior art and approaches

| Source | Borrowed | Not borrowed |
|---|---|---|
| Cloudflare Code Mode (MIT) | one tool; typed tool stubs; every call crosses to the host | search/describe (we have ~7 tools); stop-and-replay for approvals (their isolate can't wait; ours can) |
| Pydantic Code Mode / Monty (MIT) | capability model: the script reaches only the functions handed to it; limits that exclude tool wait time; nested-call cap; approval tools stay native | Python; a Rust binary |
| Anthropic, "Code execution with MCP" | only logs and return values reach the model | tools as a file tree to explore |
| UTCP code-mode (MPL-2.0) | nothing (read only; MPL code is not copied) | Node `vm` as a "sandbox" |

Approaches considered:

| Approach | Memory per script | Isolation | Verdict |
|---|---|---|---|
| A. Node child process | **38.3–38.5 MB** (measured 2026-11-30, Node 24, Windows) | none beyond Node's permission flags (a seatbelt, not a boundary) | rejected: memory, isolation |
| B. `quickjs-emscripten` npm package | **0.6–1.0 MB** plus ~6 MB once (measured, 10–20 live) | real (WebAssembly) | fallback only: generic handle-by-handle API, no control over contents or loader |
| C. **Own quickjs-ng → WebAssembly build, restricted C++ layer** | target below B (§6.3) | real; file/OS modules absent from the binary | **picked** (user, 2026-11-30) |
| D. Native helper in Rust/Go/C++ | ~3–8 MB (estimate) | only as good as the interpreter it embeds | rejected: per-OS binaries and toolchain, no memory win over C |
| E. Containers (Docker/WSL) | tens of MB+ | strong | rejected: heavy on Windows, unneeded once C exists |

User rulings (2026-11-30): runtime = C; the layer is **C++, restricted subset**;
whether the STL earns its place is **tested, not assumed** (§6.2). Memory
footprint, not speed, drove the choice.

## 5. Owners of the invariants this touches (A3)

| Invariant | Owner | Consumers |
|---|---|---|
| Is this tool call allowed (offered set, permission map, write scope, external dir, human ask)? | the engine loop's gate phase (`sweave-engine/src/loop.js`, the per-call block now inside the step loop, calling `gateToolCall` in `tools.js`) — **extracted into one function** | the step loop; the script bridge |
| Repeat guards (doom-repeat, the bash repeated-command ask) | turn state in `loop.js` | same extracted function, so nested calls count |
| Which calls may run side by side | `toolAccess` (`tools.js`) + `callsConflict` (`loop.js`) | step loop; script bridge for its in-flight nested calls |
| Running a tool | `executeTool` (`tools.js`) | unchanged |
| What history the provider sees | the session journal (`sessions.js`) | the script call and its final result only; nested calls are not journal entries |
| Which files a turn changed | Python reconciliation / change log (authority); `TurnAttributor` (belief) | nested `tool.*` events feed attribution unchanged |
| What a script can reach | the `.wasm` contents + `codemode.js` (one owner) | none |

## 6. Design

### 6.1 Runtime

- quickjs-ng at a pinned release tag, compiled with **wasi-sdk** (clang/LLVM,
  WASI target) into `script-runtime.wasm`.
- **Left out of the binary:** `quickjs-libc` (the std/os modules: files,
  processes, timers, workers), SharedArrayBuffer/Atomics, WeakRef and
  FinalizationRegistry. The WASI imports the binary needs are only clock and
  random (provided by the loader) and `fd_write` (wired to a no-op or the log
  buffer). Any other import is a build failure (a test asserts the import list).
- Built with `-Oz`, then `wasm-opt -Oz`, stripped.
- **One compiled `WebAssembly.Module` per engine process; one fresh instance
  per script, discarded when the script ends.** No pooling in v1 (a reused
  instance could carry state between scripts).
- Snapshot pre-initialisation (Wizer) is a measured option, not a commitment:
  adopt it only if it lowers per-script memory or start time (§6.3).

### 6.2 The C++ layer and the STL test

About 200 lines exporting a small interface:

- `rt_new(mem_limit_bytes, cpu_budget_ms) -> handle`
- `rt_run(handle, code_ptr, code_len) -> status` (starts the script)
- `rt_resolve(handle, call_id, ok, json_ptr, json_len)` (delivers one tool result)
- `rt_poll(handle) -> status` (runs pending jobs; reports done / waiting / error)
- `rt_result(handle) -> ptr,len` (JSON: return value, logs, error)
- import `host_call(call_id, name_ptr, name_len, args_json_ptr, args_len)`

JSON crosses the boundary instead of individual handles. Rules for the subset:
`-fno-exceptions -fno-rtti`, errors as return codes, and an RAII wrapper that
frees every `JSValue`. The leaked value is the bug class the user chose C++ to
remove.

**STL test (the first build task).** Build the same layer three ways:
(a) C++ with STL (`std::string`, `std::vector`, `std::unordered_map`),
(b) C++ without STL (own small buffer, vector and map, arena-backed),
(c) plain C as the reference.
For each: `.wasm` size after `wasm-opt`, memory at instance start, peak memory
on the benchmark script, instance start time.
**Rule:** keep (a) unless it costs >100 KB of binary or >0.2 MB per instance over
the best of (b)/(c); otherwise ship (b). (c) is a reference only. The thresholds
are a stated default; the numbers go in the build notes either way.

### 6.3 Memory targets

Evidence: approach B measured 0.6–1.0 MB per live script and ~6 MB once
(2026-11-30); A measured 38 MB per script.

- **Per-script target: ≤ 0.5 MB at start**, measured with the same benchmark
  script as the 2026-11-30 spike (5 reads, a filter, a summary).
- **Cap: 64 MB per script** by default (knob), enforced twice: the WebAssembly
  memory maximum and QuickJS's `JS_SetMemoryLimit` inside it. A script that hits
  the cap fails cleanly; the engine does not grow.
- **No leak:** 400 sequential scripts must level off (the spike's
  allocator-retention plateau is acceptable; steady growth is a failure).

### 6.4 The `script` tool (what the model sees)

- Arguments: `{ code: string }`, the body of an async function. `return` gives
  the result; `console.log` lines are captured.
- Description: a short "when to use" (dependent chains: search → read →
  narrow; skip it for one call or for independent calls, which belong in one
  step) followed by generated TypeScript-style declarations for the tools
  offered this turn that are on the script allowlist. Generated from
  `EXEC_TOOL_DEFS`, so the text is stable per role and the cache holds.
- Script allowlist v1: `read`, `glob`, `grep`, `git`, `edit`, `write`, `bash`, each
  only if the turn already offers it.
- Nested call semantics: `await read({filePath})` resolves to the output string;
  a failed or rejected call **throws** an error carrying the same text the model
  would have seen.
- Result to the model: return value (JSON) + logs, capped like any tool output.
  On error: the message, the script line, the logs so far, and **the nested
  calls that already completed** (names and targets), so the model knows which
  side effects happened.

### 6.5 The bridge (`sweave-engine/src/codemode.js`)

- Step 1 of the build: extract the gate phase's per-call body from the step loop
  into one function (gate + guards + ask → a runnable slot or an immediate
  error). The step loop is refactored to call it, with its tests unchanged.
  The bridge calls the same function. Nothing is reimplemented.
- **Gate in order, one at a time** (preserves "at most one human ask open").
  Runs proceed side by side unless `callsConflict` says otherwise against
  the script's other in-flight nested calls.
- Approvals: a nested call that needs a human ask simply waits; the script's
  promise resolves after the answer. No replay.
- The `script` slot's own access class is `writes` (it may edit), and it is
  exempt from the generic per-tool wall budget. Its limits are its own (§6.6).
  Nested calls are scheduled by the bridge, not by the step scheduler that
  holds the script's slot, so a script never waits on its own write slot.
  Each nested call keeps the normal per-tool budget. Abort cancels the script
  and in-flight nested calls.
- Events: every nested call emits the normal `tool.started/completed/failed`
  events with an added `parentCallID` (additive). Attribution, the trace and
  `scripts/watch_run.py` see nested edits as edits. Watch/stats count nested
  calls separately from steps, so "steps" stays honest.

### 6.6 Limits (policies: evidenced defaults + knobs)

| Limit | Default | Evidence / what would change it |
|---|---|---|
| CPU time per script, excluding waits on tools and asks | 30 s | Pydantic's default; scripts orchestrate, so CPU should be tiny. Lower it if runs show none come close. |
| Nested calls per script | 100 | Pydantic's default. Revisit with chain lengths from §8. |
| Memory per script | 64 MB | Well above the measured need; the cap exists to stop runaway scripts. |
| Output to the model | same cap as other tool output | consistency |

Enforcement: CPU via QuickJS's interrupt handler; the others in the layer and
bridge.

### 6.7 Switching it on

- Run body field `code_mode: bool` (additive, absent = off), following the path
  `repeat_command_threshold` already takes (config → message metadata → body →
  `protocol.py` validation).
- Project config field, default `false`. Settings UI: one toggle next to the
  history setting, but only if the field ships with a UI. (Builder's call
  whether v1 has the toggle or config only.)
- Off by default until a measured dogfood run (§8) shows fewer steps without
  hurting the review verdict.

### 6.8 Build and distribution

- `sweave-engine/codemode/`: the C++ layer, `build.py` (fetches the pinned
  quickjs-ng tarball, verifies its SHA-256, builds with a pinned wasi-sdk
  version, runs `wasm-opt`), `PINS` (tag, tarball hash, wasi-sdk version), the
  built `script-runtime.wasm` and its `SHA256`.
- A test fails if the committed `.wasm` does not match its recorded checksum.
  Rebuilding is only needed when the layer or the pins change.

## 7. Security (rows for `docs/SECURITY_PLAN.md`)

1. A script reaches the host only through `host_call` (test: the `.wasm` import
   list is exactly the allowed set).
2. Every nested call passes the same gate as a direct call (test: a denied path
   is denied from inside a script; an ask is raised and honoured).
3. Write scope and external-directory rules hold for nested calls (test).
4. Orchestration tools are not callable from a script (test: calling `defer`
   throws "unknown tool").
5. Memory and CPU caps stop a runaway script without harming the engine (tests:
   an allocation loop, an infinite loop).
6. Nested edits appear in tool events with `parentCallID` and in attribution
   (test).

## 8. Measurement and rollout

1. **Before building (cheap):** from existing dogfood traces, count dependent
   read/search chains of 2+ steps that a script could have merged, and the tool
   output they left in history. This gives the expected saving. If it is
   small, stop here and say so.
   **Result (2026-11-30), from the engine session journals** (the provider-visible
   history, which is better than traces for this; script kept in the session
   scratchpad, not the repo). Context per step = characters of earlier history ÷ 3,
   capped at the 400k-token budget; shares are what matters, not the absolute
   totals.

   | Corpus | Steps | Single-call steps | Search → act-on-result chains merged | Share of step input tokens | Intermediate outputs in history |
   |---|---|---|---|---|---|
   | Dogfood home (23 sessions, glm-5.3-flash) | 3,745 | 92% | −250 steps (7%) | ~4% | 10.7% of all tool output |
   | User's own home (373 sessions, mixed models) | 5,240 | 82% | −330 steps (6%) | ~5% | 12.8% of all tool output |

   - Chains are short: 180 + 263 of length 2, 24 + 26 of length 3, 11 longer.
   - A stricter test (the next step uses a token that first appeared in the
     previous output) finds 3–4% of steps. A looser read → read-of-a-named-file
     test adds 1%.
   - Merging every run of script-eligible steps would remove 89–95% of steps.
     That bound is meaningless: it assumes the model never needs to see a result
     before deciding.
   - **Reading:** the saving measurable from today's behaviour is modest, about
     6–7% of steps and 4–5% of step input tokens. If scripts return a small slice,
     history also shrinks by up to the 11–13% of tool output that chain
     intermediates take up. A rough combined ceiling is 5–15% of input tokens.
     What this cannot measure is whether a model, given the tool, restructures
     its exploration: about half of all calls are reads (read, grep, sed), mostly
     one per step. Only a run shows that.
2. After building: one glm-5.3-flash dogfood run with `code_mode` on, compared
   with the previous run on steps, tokens, cache share, time, bash share, human
   stops, plus script count, nested calls per script and script error rate
   (syntax errors from type annotations are the risk to watch).
3. Default stays off until that comparison is in the plan's measurement table.

## 9. Left to the builder

- Exact C++ file split, the hand-written containers for variant (b), JSON
  encoding inside the layer.
- Whether Wizer is used (decided by §6.3 numbers).
- Whether v1 ships the settings toggle.
- Exact wording of the tool description (subject to the cache-stability rule).

## 10. Risks

- **Models write TypeScript annotations** → syntax errors. Watch the error
  rate; a tiny annotation stripper is a possible follow-up, not v1.
- **Tool-event consumers assume every event is a model-visible call** (Python
  `harness/engine.py`, `cli/debug.py`, stats/watch, the UI). Each must be
  checked against `parentCallID` before the event change lands.
- **The gate extraction regresses the step loop.** The extraction is its own
  step with the existing loop tests as the gate.
- **The saving is small** (most chains are already one step after batching). §8
  step 1 exists to find that out before the build.
- **wasi-sdk on Windows**: if the toolchain is painful, build in CI or WSL; the
  committed binary means only builders need it.
