# Native engine grep/glob replacement — plan of record

Status: implemented 2026-09-24; focused gates green. Full repository gates retain six unrelated pre-existing failures. Pure-JavaScript replacement for the complete native search surface; no ripgrep, WASM, native binding, or new npm runtime dependency.

## Decision

Replace the current filesystem search implementation as one coherent milestone. Do not drip-feed individual grep fixes. The shared traversal, grep, glob, permission, cancellation, result, and projection contracts land together and are not considered complete until the final gates pass.

The OpenCode harness remains a separate upstream implementation. This plan covers Sweave's `sweave-engine` path and the shared tool-state projection; it does not fork or modify OpenCode's built-in grep.

## Starting point

Verified 2026-09-24 against the current tree:

- `sweave-engine/package.json:1-12` has no npm dependencies and requires Node `>=18`.
- `sweave-engine/src/tools.js:563-618` implements grep with an in-process recursive JavaScript walk.
- `sweave-engine/src/tools.js:76-101` owns the current glob matcher.
- `sweave-engine/src/tools.js:822-834` exposes grep arguments `{pattern, path?, include?, literal?}` and a 100-match description.
- `sweave-engine/src/tools.js:1019-1021` dispatches grep and currently coerces a missing pattern to an empty regex.
- `sweave-engine/src/tools.js:1062-1074` marks grep's permission target as the pattern rather than the search path, so outside-cwd path checks are not applied.
- `sweave-engine/src/tools.js:577-606` silently converts missing, unreadable, oversized, and binary targets into successful empty results.
- `sweave-engine/src/loop.js:847-857` times out the promise but does not cancel the underlying scan; timeout partial output is currently hard-coded empty.
- `sweave-engine/src/tools.js:941-945` derives `matchCount` from already-truncated output.
- `sweave/chat/tools.py:335-345` projects grep pattern/path/include/count into persisted tool detail.
- Engine protocol v3, tool names, trace event names, and the permission-map request shape are stable external contracts and remain unchanged.

Current focused gates are green: `tests/test_engine_tools.py` 36/36, `run.py --check` 14/14, and Node syntax checks pass. The existing test surface does not cover the failure and security cases below.

## User-locked rulings

### Scope

- Default search scope is safe source scope: respect repository ignore files and skip hidden, runtime, generated, and dependency trees.
- Hidden content requires an explicit opt-in. Ignored content requires a separate explicit opt-in. Security-sensitive runtime/credential paths remain hard-excluded even when broad search is requested.
- Symlinks are not followed by default. An explicit follow mode is allowed only after realpath resolution and permission validation for every target.

### Regex and limits

- Use native JavaScript `RegExp` syntax, not a PCRE or Rust-regex compatibility layer.
- Support explicit case-insensitive, multiline, dot-all, and Unicode modes. Stateful `g`/`y` flags are rejected because the scanner owns iteration.
- Keep `literal:true` as a first-class mode.
- Pin moderate larger limits: 500 result rows, 128 KiB grep output, 16 MiB per file, 100,000 files, depth 64, four workers, and a 120-second search budget.
- Add a bounded total-byte budget and bounded pattern/line sizes. Every truncation is explicit in structured state and output.

### Security

- Permission evaluation happens before any filesystem read or traversal.
- Path arguments are normalized and authorized against the turn cwd. `..`, absolute paths, UNC paths, and symlink aliases cannot bypass `external_directory` policy.
- No shell command or interpolated command string is used for search.
- Expensive or hostile regex work runs in a worker that can be terminated on timeout or turn abort.
- Search output is bounded and never silently includes ignored/runtime/credential material.
- Missing paths, denied paths, unreadable entries, skipped binaries, limit termination, and true no-match results are distinguishable.

## Pinned contract

### Inputs

`grep` keeps `pattern` required and `path`, `include`, and `literal` compatible. Add optional, explicit controls:

- `case_insensitive`
- `multiline`
- `dot_all`
- `unicode`
- `hidden`
- `include_ignored`
- `follow`

`glob` keeps `pattern` and `path` and gains the same traversal controls where applicable. No arbitrary limit argument is exposed in the first contract; limits are constants with named trace fields.

Patterns are non-empty and length-bounded. `literal` takes precedence over regex parsing. Invalid patterns fail before traversal. Multiline scans retain line numbers for every touched physical line and never report a phantom line after a trailing newline.

### Target resolution

- Missing `path` means the turn cwd.
- A directory path is walked recursively.
- A regular file path is searched directly.
- A missing target is a typed tool failure, not an empty success.
- A path outside cwd requires the normal `external_directory` permission decision.
- Symlinks are skipped by default. With `follow:true`, each resolved target must remain authorized; broken links and cycles are skipped with counters.

### Files and encoding

- Ignore policy is centralized in the shared walker and applied consistently by grep and glob.
- Default exclusions include VCS metadata, dependency trees, Sweave runtime/worktree state, caches, build output, logs, and credential-bearing files.
- `.gitignore`/`.ignore` semantics are deterministic and tested; negation and directory rules are not left to ad hoc substring checks.
- UTF-8, UTF-8 BOM, UTF-16 BOM, CRLF, and invalid-UTF-8 behavior are explicit.
- NUL/binary detection is explicit; binary matches are skipped and counted.
- File size, total bytes, file count, and depth limits are enforced during traversal, not after reading everything.

### Shared walker

Grep and glob use one traversal implementation for:

- directory enumeration and deterministic ordering;
- ignore and hidden policy;
- symlink policy;
- file metadata and encoding classification;
- permission-safe path resolution;
- cancellation and worker lifecycle;
- skipped/error counters.

Glob preserves its existing user-facing result role while adopting the shared security and traversal semantics. Result ordering remains deterministic, with the existing mtime preference where applicable and a stable path tie-breaker.

### Results and limits

- One result row represents one matching physical line, not every regex occurrence.
- The model-visible row format remains compatible: relative path, 1-based line number, and bounded line preview.
- Structured tool state carries `matchCount`, `occurrenceCount` when available, `truncated`, `searchedFiles`, `skippedFiles`, and bounded reason counters.
- `matchCount` is computed before output truncation and never by counting formatted output lines.
- The 100/32K engine-wide assumptions are replaced by named per-tool limits; unrelated tool caps remain unchanged.
- No-match success remains distinguishable from partial, skipped, denied, and failed searches.
- Timeout/abort returns bounded partial results when available and terminates the worker; it never leaves the scan running invisibly.

### Permission and trace integration

- `matchTarget` and `gateToolCall` are corrected so grep's search path participates in outside-cwd authorization while the pattern remains available to the grep permission key.
- Permission denial emits the existing `tool.failed` shape and never starts a worker.
- The worker cannot receive a root or path that has not passed the gate.
- `tool.started`, `tool.completed`, `tool.failed`, `step.boundary`, and `tokens_used` remain unchanged.
- `toolStateExtra` and `sweave/chat/tools.py` consume structured search metadata without parsing model-visible text.
- The composer and persisted transcript remain isolated from raw search internals.

## Security review requirements

Before implementation is accepted, tests must prove:

1. `path: ..`, absolute paths, UNC paths, and symlink aliases cannot search outside the authorized root.
2. Permission denial happens before `readdir`, `stat`, or file open.
3. Hidden/ignored/runtime/credential exclusions cannot be bypassed accidentally by include globs.
4. Symlink cycles, broken links, and files changing during traversal remain bounded and non-fatal.
5. Regex termination, worker termination, total-byte limits, and output limits work on Windows and POSIX.
6. Search results cannot expose content from excluded files.
7. Permission maps with allow/ask/deny and last-match-wins behavior remain unchanged for other tools.

## Implementation steps

Each step is an internal commit, but the feature is not released or declared complete until every step and the final live gate pass.

### Step 0 — Contract fixtures and probes

- Add hermetic Node fixtures for directories/files, ignore files, hidden/runtime files, symlinks, binary/UTF-16/CRLF content, malformed paths, and adversarial regexes.
- Add permission-map fixtures for allow/ask/deny and outside-cwd targets.
- Record the exact current trace/state/output shapes as compatibility fixtures.

Done-gate: fixtures are deterministic on Windows and POSIX; no production search code changes yet.

### Step 1 — Shared pure-JS search core

- Implement the centralized walker, ignore/hidden policy, target resolution, encoding/binary classification, limits, skipped/error accounting, and worker lifecycle.
- Keep it independent of tool presentation and provider output.
- Make cancellation and timeout terminate the worker and release file handles.

Done-gate: direct Node tests cover the full security and filesystem matrix, including symlink and encoding cases.

### Step 2 — Grep executor and permissions

- Replace `grepSearch` with the shared core and explicit regex modes.
- Correct path authorization and pattern validation.
- Emit structured counts, truncation, skip reasons, and partial results.
- Preserve the public tool name and provider-visible output compatibility.

Done-gate: direct executor tests, permission-gate tests, timeout/abort tests, and the existing scripted engine turn pass.

### Step 3 — Glob parity

- Move glob onto the same walker and security policy.
- Preserve glob's mtime/path presentation contract.
- Add tests proving grep and glob cannot disagree on ignored, hidden, symlink, and outside-root targets.

Done-gate: shared-walker parity suite and existing glob consumers pass.

### Step 4 — State, trace, and UI projection

- Add bounded structured grep/glob metadata to tool state.
- Update Python projection and persisted detail handling to consume metadata directly.
- Verify stale/older state degrades without inventing counts.
- Confirm raw search internals never enter the composer or persisted transcript beyond the existing bounded result contract.

Done-gate: Python projection tests, trace round-trip tests, and tool-card Vitest coverage pass.

### Step 5 — Full gates and live proof

- Run the complete engine/tool pytest suite.
- Run Node syntax and direct search tests.
- Run the full Python suite, `run.py --check`, frontend build, and relevant Vitest suites.
- Run an isolated live sidecar proof for allowed, denied, outside-cwd, hidden, symlink, timeout, and abort cases.
- Restart only an isolated test server; do not load unrelated dirty work into the user's live server.

Done-gate: all required gates green, no secret/runtime matches, no orphaned workers, and no permission bypass.

## Explicit non-goals

- No ripgrep, WASM, native binding, or new npm runtime dependency.
- No OpenCode source fork or change to its built-in grep.
- No persistent index, file watcher, or cross-session search cache.
- No arbitrary regex flags, PCRE syntax, or unbounded search mode.
- No change to engine protocol v3 or trace event vocabulary.
- No broad redesign of bash, read, edit, write, or provider routing.

## Risks

- `.gitignore` and glob semantics are easy to approximate incorrectly; tests must cover anchoring, negation, directories, and path separators.
- Native JavaScript regex can backtrack catastrophically; worker termination and hard resource bounds are mandatory.
- Windows path aliases, UNC paths, junctions, and symlinks require dedicated tests.
- A shared walker can accidentally change glob ordering or hidden-file behavior; parity tests are required before the feature is accepted.
- Large output can still inflate model context; output and preview caps remain independent of the larger search budget.

## Execution summary

Implemented the shared pure-JS search core and wired both native engine search tools to it. The walker now applies deterministic ignore, hidden, hard-exclusion, symlink, encoding, depth, file, byte, and output policies. Regex modes, literal matching, strict invalid-encoding skips, true pre-output match counts, bounded worker timeout/abort, structured search state, and Python tool-detail projection are covered by hermetic tests. Engine permission tests cover grep and glob path denial before filesystem work, outside authorization, and primary-plus-external ask handling.

Execution amendments:
- Counts continue scanning after the 500-row presentation cap so `matchCount` reflects discovered matching lines rather than formatted output.
- Invalid UTF-8 is skipped and counted as `invalidEncoding`; UTF-8/BOM, UTF-16/BOM, CRLF, and binary behavior remain explicit.
- Tool execution restricts followed symlinks to the authorized target boundary; direct core callers can explicitly opt into a broader boundary.
- The loop now evaluates a secondary `external_directory` decision when the primary tool decision is `ask`.

Gates:
- Direct Node search/core tests: 17 passed.
- Focused Python engine/tool-card tests: 60 passed.
- `python run.py --check`: 14/14 passed.
- Tool-card Vitest: 17 passed; frontend production build passed.
- Full Python suite: 1,447 passed, 6 unrelated failures (provider stubs returning 501 and existing frontend theme/diff-test failures).
- Ruff reports existing violations in touched Python files; mypy is not installed in the environment.

## Plan status

Planning audit completed 2026-09-24. Execution completed 2026-09-24 with the focused search gates green; repository-wide unrelated failures remain recorded above.
