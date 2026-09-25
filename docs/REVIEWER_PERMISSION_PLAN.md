# Reviewer permission asks — plan of record (2026-09-15)

Status: IMPLEMENTED 2026-09-15 (commit: this change; needs server
restart to activate — Python map render + sidecar gate are both
resident). Live-verified pre-commit: folder grants + fail-closed
exact grants + per-specialist isolation on the real sidecar
(`test_always_allow_grants_folder_per_run_per_specialist`); journal
scrub verified in-memory + on-disk via node. Extra find during
implementation: the raw "always allow" response never `===` "always",
so always-allow stored NOTHING for any permission — fixed by
comparing the mapped answer.

## Problem (observed 2026-09-15, trace `00d05484c6b9`)
Worktree-isolated reviewer asked `external_directory` for every
in-project read (8 asks in 7 min: project root, a doc, `.worktrees`,
`.git/refs/heads/sweave/*`), and "always allow" never generalized.

## Root causes (both confirmed code + trace)
1. Project root is not an allow-root. Engine map carries only
   `external_directory` (`sweave/runtime/specialist_runtime.py:896`);
   `read` defaults allow but outside-cwd paths hit the gate
   (`sweave-engine/src/tools.js:89-101`). `_root_globs`
   (`sweave/runtime/mcp_config.py:201-230`) allows only `~/.sweave` +
   `{project}/.worktrees/*` — never the project dir itself (bare
   `.worktrees` doesn't even match its own `base\*` rule).
2. "Always allow" stores the exact path (`loop.js:330-333`) while
   `approvalMatches` demands exact `===` (`loop.js:277-281`), so a
   path-keyed `external_directory` always-allow can never cover the
   next file. Session persistence itself is fine (durable session).

## Ruling (user-locked 2026-09-15, refined same day): A + narrowed B
- **A**: project subtree joins the silent allow-roots (an agent
  reading its own project's files never asks).
- **Narrowed B**: "always allow" on a path-keyed ask generalizes to
  the permission *within the project subtree* (not exact-path, not
  global `*`). Genuinely outside-project paths still ask every time.
- **Folder granularity (refinement)**: an always-grant covers the
  asked path's containing folder and everything under it
  (subfolders inherit — per-file grants are too trashy). Bounded by
  the project cap: in-project, the grant is the containing folder;
  outside the project subtree, always stays exact-path (fail closed).
  The ask card must state the folder scope honestly
  ("always allow <folder> and everything under it").
- **Scope of an always-grant (refinement)**: per-run AND
  per-specialist. It lives in sidecar memory only — a server restart
  wipes it (never written to `sessions.json`), and one specialist's
  grant never silences another's asks (keyed by engine session).

## Sketch (for the execution round)
- `mcp_config.py::_root_globs`: append resolved `project_dir`
  (renders `base\*` + `base\**` allow like the other roots).
- `loop.js::resolveAsk`: on "always", store the enclosing scope —
  the asked path's containing folder when under the project subtree
  (exact path when outside it); `approvalMatches` gains
  folder-prefix matching (target == folder or under it, separator-
  and case-correct per platform). Exact-match behavior unchanged
  for everything else. Grants live in a sidecar in-memory map keyed
  by engine session id (per-specialist isolation); the session
  save/load path must exclude them so a restart always wipes them
  (the sidecar is a server-child process, so restart clears memory
  anyway — the exclusion is the guarantee, not the process).
- Mirror for the opencode path if it shares the exact-path storage
  (permission bridge posts pinned replies; check before touching).
- Tests: scoped-render unit (project root silent, outside still ask),
  always-generalizes unit (second distinct in-project path silent,
  outside-project path still asks), folder-inheritance unit (sibling
  file + nested subfolder under a granted folder silent; parent and
  adjacent folder still ask), always-scope units (grant absent
  after session reload fixture; specialist B still asks after
  specialist A's grant), live sidecar scene optional.
- Note: with A in place, in-project asks go silent at the map, so
  folder grants will mostly smooth repeated outside-project approvals
  the user explicitly blesses — one folder at a time, never the drive.
- Gate: touched suites + `run.py --check`; needs server restart
  (render is Python per-turn, gate is sidecar-resident).

## Non-goals
- No permission-model redesign; no blanket `"*": "allow"`.
- No reviewer-prompt changes (the `../../` worktree-escape habit is
  noted, not fixed here — with A it stops hurting).

## Amendment 2 — "allow once" is folder-scoped too (user ruling)
"Allow once" bought exactly one call, so every sibling file re-asked —
the per-file interrogation the folder ruling was meant to kill. Now a
once-grant covers the same folder (same project-subtree bound, same
exact-path fail-closed outside it), but it EXPIRES: turn-scoped on the
engine (`turnApprovals`, cleared per `/run`), session-scoped memory-only
on the opencode bridge (`_ONCE_APPROVALS` — the ferry path has no turn
lifecycle; "always" stays opencode-stored, so the buttons still differ).
Ask text + card state both scopes (`scope_folder` + `scope_once`
metadata); denies/skips never record.
