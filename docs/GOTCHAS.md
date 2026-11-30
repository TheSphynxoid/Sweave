# Gotchas — burned us once, don't relearn

Each group below is one branch of work. When a group's trigger fires (the trigger
table in `AGENTS.md` points here), read the whole group before you start. New
gotchas land here — grouped by branch, not appended as a numbered list.

## Session lifecycle and worktree snapshots

1. **Envelope metadata must never overwrite a journal message's reserved `role`** (2026-09-25). The v4 sidecar journal stores the agent role as `envelope_role`; writing it to `role` turns the user entry into an assistant/specialist entry, history sanitization drops it, and the provider receives an empty `messages` array (`400 Input required`).
2. **The snapshot ledger must exclude its own root from Git status and file inventory** (2026-09-25). Otherwise every capture adds the previous snapshot files to the next capture, fingerprints drift, and the external-change guard rejects valid restores. Keep the atomic-write import lazy as well: importing `sweave.runtime` from `sweave.workspace.snapshots` at module load creates an order-dependent cycle.
3. **Undo groups by conversation order, not one `turn_id`** (2026-09-25). Child delegations inherit the chat turn's `chain_root_id`, but a later Direct turn has its own id; the planner must aggregate all active Direct turn ids in the tail, keep the first `before` and last `after` per worktree, and use the `created` manifest flag to remove-and-branch-rewind worktrees created in the range.
4. **The undo guard compares against the last ledger `after` snapshot, never a fresh pre-undo capture** (2026-09-25). Recapturing the current tree first makes the comparison tautological and silently discards human edits. Missing worktrees are an explicit state (`allow_missing`), and live `queued`/`running` descendants reject the transaction instead of resetting a tree under an active writer.
5. **`Session.save_session` writes META only — a message-metadata change needs `save_messages`** (2026-09-25). The split is by design (bodies live in the jsonl; the meta json carries counts/ids/state), so `user_msg.metadata[...] = ...` followed by `save_session` silently persists nothing. The turn envelope's per-turn facts ride the message row: `save_messages` for those, `save_session` for `last_turn_envelope`.
6. **An undone tail leaked into the model's prompt reference** (2026-09-25, fixed). `_transcript_reference` filtered `superseded` but not `undo_hidden`, so a staged rollback's prompts and replies were still counted and quoted into the next turn's prompt — the engine journal was cut by `/revert`, but the Sweave-side reference is a separate projection. Any "hidden from the conversation" flag must be filtered in BOTH projections (`Session.to_dict` and `_transcript_reference`).
7. **The Delegation record has no free-form metadata field** (2026-09-25). `from_dict` drops unknown keys, so adding one costs a `SCHEMA_VERSION` bump + migration. Per-turn observability that does NOT need a record field goes to the `turn_envelope` trace event + the user-message metadata + `Session.last_turn_envelope` instead (ruling 17). Session meta is looser: new fields just need `data.get(name, default)` in `from_dict`.
8. **The trace vocabulary is free-form in one direction only** (2026-09-25). `TraceLog.append` accepts any event name; the ONLY enforced allowlist is the engine→orchestrator SSE set (`TRACE_EVENT_NAMES` in `sweave/engine/protocol.py`, which `parse_event_name` rejects outside). So a new orchestrator-side event like `turn_envelope` needs no registry change — and gets no free pass on naming, because traces are the audit record readers grep by hand.
9. **A history cut must never remove the LIVE prompt** (2026-09-25, P0 found live, fixed). `runTurn` appends the current prompt to the journal, THEN the loop maps history — so any slice computed against a `/revert` pointer can slice the live prompt away and hand the provider `messages: []`, a hard 400 on that turn and every later one (the pointer is never cleared). Sweave hits it whenever an undo's range starts at the session's FIRST turn: the commit reverts `before_message` = that first user message (exclusive). `historyForRun(session, liveMessageId)` now keeps the live prompt whatever the pointer says. Symptom to recognise: a 400 that reproduces on a session that "worked minutes ago", with a clean provider and a bare-minimum `/run` body — bisect by session id, not by request fields.
10. **The engine node suites run as `node --test "test/*.test.mjs"`** (2026-09-25). The bare `node --test test/` form reports "1 failed / test failed" in this Node build because the directory form matches nothing. 27 tests: 17 search, 7 revert/live-prompt, 3 tools-search. There is no `npm test` in `sweave-engine/package.json`.
11. **`abort_failed:sidecar_rejected` does NOT mean the sidecar refused** (2026-09-25, cost an hour). `SweaveEngineHarness.abort_turn` returns `False` for ANY non-200 from its single `POST /abort` (and for a client-side timeout), and `abort_live_turn` renders every `False` as `sidecar_rejected`. The sidecar's only non-200 abort response is 409 `no_live_turn` — "the turn already finished, nothing to stop" — and its abort handler always answers 200 once it has DELIVERED the stop (waiting up to 10s in a reap-wait whose length can exceed the client's own 10s timeout, losing the ack). Proof the stop worked, when you need it: the engine journal entry is `failed=true, err=user-abort`, and `user-abort` is emitted from exactly one line in the whole repo (`serve.js:784`). Read the outcome vocabulary before theorising about a stop; the string is a summariser, not a diagnosis.
12. **Re-testing a chat turn means a FRESH `operation_id`** (2026-09-25). Reusing one replays the recorded receipt — a completed turn returns its old assistant bubble verbatim, a failed one re-raises — so a "retry" can silently never execute. Symptom: the response looks like the old failure, no new trace file appears under `~/.sweave/traces/`, and the session revision does not move.
13. **A Stop must set its cancel flag before the FIRST kill, and `JobRunner.cancel_subtree` is that first kill** (2026-09-26, found live, fixed). `cancel_subtree` aborts the engine session of every record in the subtree — INCLUDING the root chat turn — and `_cancel_live_turn` awaits it ~20 lines before it used to set `_cancel_requested` (the 2026-09-17 fix only guarded the later `_kill_parent_turn`). The abort's ~20ms sidecar round trip is enough for the turn body to wake, return `provider_error: user-abort`, and reach its routing gate with the flag still unset, so all three gates miss and the error text is persisted as the reply. Two laundering effects make it look like a clean stop: the second abort then reports `abort_failed:sidecar_rejected` (see #11) because the turn is already dead, and `_already_settled_turn_bubble` hands the Stop back that error bubble while logging "settled before the cancel handshake". Diagnostic that settles it in one pass: compare the bubble's `timestamp` against the turn trace's `turn_killed` ts — the error bubble lands BEFORE `turn_killed` because `turn_killed` is the *second* abort. Absence of a `turn_cancelled` trace event proves `_cancel_finalise` never ran (it always traces it), which rules out "the flag was consumed by an earlier branch". To test this class, drive a real `cancel_turn` against a turn killed by the subtree abort and let the stub `cancel_subtree` await the turn task — a stub that returns instantly never yields the event loop and hides the race.
14. **`WorktreeSnapshotStore.capture` used to copy EVERY ignored file, with no cap** (2026-09-26, measured, then FIXED twice — kept because the shape of the trap matters). `ls-files --others --ignored --exclude-standard` + an unconditional `shutil.copy2` per file duplicated `node_modules`, `dist`, caches and build output into `.sweave/snapshots/snap_*/files/`: 57,665 files / 447 MB in this repo, written TWICE per Direct turn, with `_fingerprint` re-reading every byte on each guard check. The lesson that survived both fixes is about ORDER OF REASONING: fix the SCOPE first (gitignored is out of scope, wholesale — the project already wrote that rule), and only then the cost. A first attempt bounded the ignored set per-file and was wrong in a way that looked like a safety property: it half-admitted an ignored tree, so restore half-rebuilt a build directory AND the guard still watched churny small artifacts (npm rewrites `node_modules/.package-lock.json` on nearly every install). When a guard has to choose, ask what restore can WRITE — anything restore never writes cannot be discarded by it, and a guard can only refuse, never repair, so on those paths refusing is strictly worse. Also: `git status --porcelain=v2 --ignored` expands every ignored FILE into its own `!` line, so filtering the status blob needs the out-of-scope set as well as the file list, and the ledger's own root must be filtered as a path PREFIX (git lists the snapshot files, not the root). The companion trap is `git clean -fdx` in restore — it deletes every untracked+ignored file, which only round-trips if you captured all of them. Restore is now the inverse by ownership, and ownership is the union over BOTH snapshots (a file the turn deleted is missing from the later manifest; reading only that would aim the debris rule at our own history). Finally: do not set a budget tight enough to bite on ordinary work — the user's own OpenCode incident (4GB full-disk snapshots per session) was a SCOPE failure, not a budget failure, and a tight ceiling silently eats undo points.
15. **A retention walk that reads `list_sessions` sees NOTHING** (2026-09-26, fail-closed by design). `ProjectManager.__init__` does not load — `load()` is explicit — and `list_sessions` returns META shells whose `.messages` is empty until a transcript is faulted in with `get_session`. A reachability pass built on either mistake returns an empty reachable set, which reads as "nothing to protect" and GC-deletes live undo points. The same trap has a quieter twin: a session whose `message_count` is non-zero but whose transcript reads back empty. Both raise `RetentionUndecidable` in `sweave/workspace/retention.py`, and a project with session files on disk but none loaded raises too. General rule for anything that decides what is safe to delete: prove you can enumerate the protected set, and fail closed when you cannot.
16. **`records[-0:]` is the whole list** (2026-09-26, cost a confusing test). In the GC's `plan_gc`, `keep_newest=0` must protect NOTHING; written as `records[-keep:]` it protects everything and silently disables GC. Also: the budget test belongs BEFORE the current record is discounted, or the walk stops one record short of its own target.
17. **A multi-worktree rollback is a TRANSACTION, and the log must be written BEFORE the first mutation** (2026-09-27). `undo_turn` used to validate everything, mutate every worktree in a loop, and only then persist `Session.undo_state` — so a crash in the loop left trees half-rolled-back, no redo target, and no record that a rollback was in flight. The order that survives a crash at any point: validate all → persist the phase (`applying`) + the plan → apply ONE worktree and persist the cursor after each → hide the conversation tail in the BODY → flip to `staged` in the META. `undo_state` is a META field, so `save_session` is the entire durability story (the body flags need `save_messages` — gotcha 5). Two rules make replay safe: every step must be idempotent, and "already applied" must be answered from durable state (`at_target` / `matches`), never from a fresh capture. A session can also be mid-`committing`, because the engine cut is the one side effect that must not be lost: `/revert` only sets a pointer, so replaying it reaches the same history.
18. **Ask what the OPERATION did, not what its first visible effect looks like** (2026-09-27, caught by a test written before the fix). The cursor's replay check for a created-in-range worktree was `not path.exists()` — "the removal already happened". It had not: `WorktreeSnapshotStore.remove_worktree` deletes the checkout AND force-rewinds the branch to the recorded head, and a settled child worktree is usually ALREADY deleted (the settle step removes it), so the check was true before the undo did anything. The resume then skipped the rewind and kept the exact commits the rollback existed to discard. `at_target(snapshot_id, removed=True)` is the honest predicate. Generalisation: a "did this step already run?" guard written against one observable is a bug waiting for the case where the step has more than one effect.
19. **A receipt in flight is not a running turn** (2026-09-27). `begin_session_operation` writes the receipt BEFORE the work, so a receipt at `status="accepted"` with no live turn is the signature of a process that died in between. The old duplicate-op path answered that with a fabricated `TurnActiveError` snapshot — and since every retry of that id collects the same phantom, the client was stuck on a turn that did not exist (this is the mirror of gotcha 12: re-testing a turn needs a FRESH id, and the error has to say so). Now `StaleOperationError` → 409 `operation_stale`, raised only when `active_turn_snapshot` is None and the session is not in `_turn_inflight`. The same shape applies to a rollback interrupted mid-apply: the resume settles its receipt, so a retry replays the finished answer instead of colliding.
20. **A path read out of git as locale-decoded text silently corrupts itself** (2026-09-27, from the change-log Step 0 probe). git emits UTF-8 paths; this process's locale codec is cp1252 (`sys.getfilesystemencoding()` is `utf-8`, `locale.getpreferredencoding()` is `cp1252`). A text-mode read of `ls-tree`/`ls-files -z` mangles a non-ASCII filename, and the mangled string then compares unequal to the path you meant — so a correctly recorded `src/ümläut-中文.txt` reports as MISSING from the log. The shipped store already does this right (`_git_bytes` + `os.fsdecode`, `snapshots.py:831-833`); a new probe that shells git through a `text=True` helper does not. Read path-bearing git output as **bytes** and decode UTF-8 yourself, or pair `-z` with `os.fsdecode`. The same trap has a second form: `ls-tree` without `-z` and without `core.quotePath=false` returns `"src/\303\274ml..."`, which is quoting, not corruption.
21. **`shutil.rmtree(ignore_errors=True)` cannot delete a git object directory on Windows** (2026-09-27, and it nearly produced a green wrong answer). git writes loose objects READ-ONLY, and `ignore_errors=True` skips exactly those files — so a "cleaned" sidecar keeps every object it had. In the change-log probe this made "0 bytes written" trivially true for the wrong reason: the sidecar was deduping against its own leftovers instead of against the user's repo, which is the one thing the dedup claim was supposed to prove. Three consequences: clean with an `onexc` handler that clears `S_IWRITE` (and never `ignore_errors`); ASSERT the fresh store holds no objects before measuring a single byte; and measure the claim COLD, before any warmup, because after the first capture the store dedupes against its own new objects and the measurement stops meaning anything. Generalisation: a benchmark whose fixture is not verified clean is a benchmark of the fixture.
22. **Three test bugs impersonated three mechanism failures in one probe run** (2026-09-27). Renaming a file to a name my own `.gitignore` ignored, and comparing a `"<sha> <path>"` manifest against `ls-tree`'s `"<mode> <type> <sha>\t<path>"` with a raw set difference, each reported a total failure and each was correct git behaviour doing its job. The tell was the SHAPE of the disagreement: a real mechanism failure is asymmetric and specific (this path missing, that path wrong), whereas a format mismatch reports every entry as simultaneously missing and extra. When a comparison over two representations disagrees on *everything*, suspect the comparison before the mechanism.
23. **`core.autocrlf=true` DOES break a tree-based rollback unless the capture is raw** (2026-09-27; **corrected 2026-11-22**). The 2026-09-27 entry said a capture → restore round trip was byte-exact for a CRLF and an LF file. Re-measured for Step 3b in a scratch repo (`git add -A` into the shadow index, `read-tree` + `checkout-index` back): under `autocrlf=true` an **LF-only file comes back CRLF and a mixed CRLF/LF file comes back all-CRLF**; under `autocrlf=input` a CRLF file comes back LF. The cause is the capture, not the restore: the recorded blob is LF-normalized, so a CRLF file and an LF file with the same text get the SAME blob and no restore can tell them apart. Fix (change-log ruling 7): capture and restore with conversion off (`-c core.autocrlf=false -c core.eol=lf -c core.safecrlf=false -c core.attributesFile=<devnull> --attr-source=<empty tree>`), measured byte-exact for CRLF, LF, mixed and binary under every `autocrlf` value and a repo `.gitattributes`. `$GIT_COMMON_DIR/info/attributes` is still read under those flags, so a repo that has one records an incomplete boundary instead of a lossy one. The original lesson stands, sharpened: round-trip fidelity is a gate, and the gate must include a mixed-ending file, because the case that was measured was the one that happened to pass.
24. **`run_turn` SHIELDS the turn, so cancelling it does not cancel the turn** (2026-09-27, cost a round of a wrong test). `run_turn` awaits the loop-owned task through `asyncio.shield`, because a client refresh must cancel the POST and not the turn. A test that cancels the `run_turn` task and expects the turn to die watches it keep running — and if it also relies on `turn_timeout` to end the hang, the turn resolves by TIMEOUT and the test stops exercising the cancellation branch it was written for. To reach the non-Stop cancel branch (`except asyncio.CancelledError` with the cancel flag unset): cancel `chat._active_turns[session_id].task`, and raise `turn_timeout` well past the test. Note the cancel flag is set by `cancel_turn`, so going through it is the *user Stop* path, a different branch with different capture behaviour.
25. **An empty capture log read at the wrong moment looks exactly like a missing boundary** (2026-09-27). A change-log capture is ~430 ms cold and the turn has substantial setup in front of it, so a test that polls briefly and asserts "no rows yet" will happily assert a hole that is merely still being written — and one that polls for the row and then reads once more can catch the *after* row missing while the *before* row lands mid-poll. Timestamp the calls (`t=` on enter/exit) rather than inferring ordering from when a file appeared. Two rounds of guessing were spent here; one timestamped run settled it.
26. **A test parametrised over two backends passes on the wrong one when its fixture fills both** (2026-11-22, change-log 3b.3). The 15 undo-transaction tests were parametrised over the copy store and the change log, and the shared fixture writes every hand-captured boundary to both (`tests/undo_backends.py` `DualCapture`, mirroring the overlap). The first run went fully green on the `log` variant before the phase-switch dispatch even existed: the copy store was answering. The fix is a guard, not a better fixture: under `log`, `forbid_copy_store` makes selecting the copy store raise, which turned 9 variants red until the dispatch landed. Generalisation: when two implementations can both answer, a passing test proves *something* answered, not which; assert the selection, not just the outcome.
27. **`git worktree add` under `core.autocrlf=true` checks text out as CRLF, so a restore test that expects the committed LF bytes is wrong** (2026-11-22, change-log 3b.4). The byte-exact restore put back `base\r\n` and the test asserted `base\n` — the restore was right and the expectation was the bug. Read the bytes off disk before the turn and compare against those; never against the literal you committed.
28. **A git control file written with `write_text` on Windows ends in CRLF, and git reads the `\r` as part of the value** (2026-11-22, change-log 4.3). The sidecar's `objects/info/alternates` had been `...\objects\r\n` since Step 1, so git looked for a directory named `objects\r`. Nothing failed for months because every capture and restore passed `GIT_ALTERNATE_OBJECT_DIRECTORIES` in the environment; the first plain git command on the sidecar did. Write git's own files as bytes with `\n`, and compare as bytes -- a `.strip()` compare calls the broken file equal and never repairs it.
29. **A dry run that does not evaluate the gate hides exactly what the gate will refuse** (2026-11-22, change-log 4.4). `sweave changes` printed "0 to backfill" for every real project while `readiness` would have refused all of them (every chat-only session counted as uncovered). Only running the read-only dry run against real data, then asking "would --flip actually pass?", found it. A preview must run the same check the action runs.

## Opencode harness & wire protocol


1. **An engine `permission.asked` is answerable ONLY via the escalation JSON its round-trip keys to — and that JSON is invisible to every UI surface** (2026-09-18, fix child `42a848a03cf0`). Two transports exist and they are NOT symmetric:
   - opencode serves → in-band plugin ferries `permission.asked` to `POST /api/permission/hijack` → `resolve_hijack_request` creates the blocking escalation (kind=permission) and waits/polls on it;
   - the native engine sidecar → `loop.js` emits the SSE event and calls `callEnginePermission` (`sweave.js`) → `POST /api/engine/permission` (`wait:false`) + `GET /api/delegations/{id}/escalation` polling.
2. Symptom when the round-trip is missed: the SSE `permission.asked` rides the trace (looks handled), `waiting_with_progress` holds the turn open with `holds: 0` (supervisor sees quiet, no pending question anywhere), the delegation store has no escalation record under any project (the ask was keyed to the bare delegation id, not a project store), and `~/.sweave/escalations/{id}.json` is the ONLY place the live ask exists. The UI answer card never renders (the Children lane reads project stores), so the human sees a stuck turn with no button — and reads the run as discarded when it is WEDGED, not dead. The turn does NOT end: the engine-side approval cache holds it open indefinitely (no deadline per M1.11).
3. **Keying: engine asks key the escalation under the delegation id string only** (`resolve_engine_permission` takes `payload.delegation_id`), while the opencode bridge keys through `lookup_session` and resolves project + roots for scope. A bare-keyed record is invisible to surfaces that scan project stores for `kind=permission` pending asks.
4. **Verify by effect, never by trace presence**: a `permission.asked` trace event proves the ask was MADE, never that it is ANSWERABLE. Check `~/.sweave/escalations/{id}.json` (status `pending` + `response` null) + `GET /api/delegations/{id}/escalation` before assuming the ask is live for the human — and remember the GET is flat-keyed too: it finds the record, the UI's per-project scan does not.
5. **Recovery meanwhile (manual):** `POST /api/delegations/{id}/answer` (or `/skip` with confirmed) against the escalation the engine created; the child is still running underneath (engine-side approval map holds the turn open — nothing died) and proceeds on the answer. A deny/skip forces the tool call to fail, which is the honest path for an out-of-scope scratch write (`C:\tmp\...`): the fixer writes in its own worktree or fails, never escapes.
6. **Engine-side provider 400s cluster on `+variant` model pins** (2026-09-18/19, fix rounds r3/r4 — two pre-work delegation deaths, plus r2's mid-work `fetch failed` on a `+max` pin). The Go gateway intermittently rejects request shapes for variant-suffixed models on the responses flavor: `opencode-go/muse-spark-1.3-contributor+xhigh` and `opencode-go/deepseek-v4.1-flash+max` both 400'd `invalid_request_error` within seconds of dispatch, zero tool calls. The same base models ran full sessions BARE the same days (the 37-min reviewer ran bare `muse-spark-1.3-contributor` clean). The variant rides the structured ModelRef (`sweave/harness/base.py` `model_to_wire`) through the engine `/run` body to the gateway — the suffix is where the rejection lands. Symptom signature: 5–10 line trace — `worktree_created` → `model_used` → `wire_death_recorded` + `engine_failed_before_work` → `failed`, worktree WIP-committed + branch kept, nothing else. Never retry-blind into the same pin: re-dispatch on a specialist whose persisted `current_model` is bare, or have the human re-pin from the UI. Distinguish from r2's transient (`fetch failed` mid-work on a warm session): that one means stop-and-report the last good commit, not thrash.
7. **WIP-commit-on-failure keeps a death's work on the branch, and it is UNREVIEWED dead weight** (2026-09-19 observation across the review-feature fix rounds). Any delegation that fails mid-work gets `worktree_wip_committed` + `branch_kept` in its trace tail — e.g. `sweave/8e9c62de/backend-specialist` carries a WIP commit of a fix attempt that never finished. When resuming a stranded branch, check its tip for WIP commits (commit message + diff shape: large uncommitted-content dumps, no step name) and decide keep/revert BEFORE building on top; otherwise the fix round inherits unknown state. Related: a `review`-settled delegation (075008f7179c pattern) KEEPS its worktree — it is NOT cleaned up on failure and the tree keeps living at `.worktrees/{task_prefix}-{agent}` until promoted or explicitly retired; a "where did the work go" hunt should look there before assuming loss.

## Server ops — start/stop/restart, ports, config reload

1. `start_server.py`/`stop_server.py` resolve `web.pid` **relative to CWD** — run them
   from the repo root only, or they silently no-op while an old server keeps serving.
2. **A stale server blocks `start_server.py` silently** (M1.2 + M1.8 lessons). A previous
   `python start_server.py` that wasn't stopped leaves port 8100 bound. The new
   `start_server.py` still prints "Server started" and writes a PID, but fails to bind
   ("ERROR: [Errno 10048] only one usage of each socket address" in `web_err.log`); the
   chat runtime then hits a real opencode on `127.0.0.1:4096` instead of the mock,
   producing 500s and HTTPStatusError tracebacks. Always run `python stop_server.py`
   before `start_server.py`, verify `python` processes are actually gone (kill by PID
   if not) and that `Get-NetTCPConnection -LocalPort 8100` is empty. The mock behavior
   (`SWEAVE_MOCK_OPENCODE=1`) is gated on the **server's** environment, not the
   script's — a stale server without the env var will silently consume the test.
3. `ProjectManager` is **AppState-owned and loaded once at server startup** — editing
   `~/.sweave/config.json` while the server runs does nothing until restart.
4. Restart semantics: the SPA is served from disk (`sweave-web/dist`), so **Python
   changes need a server restart**; UI changes need `npm run build` + hard-reload
   (Ctrl+Shift+R).
5. **Stopping/restarting the server used to orphan every opencode serve**
   (2026-09-10: 13 stale serves, ~4.8GB, `serve --port 0` with cwd = project root).
   Three stacked causes: nothing ever called `sweep_idle` / `shutdown_all` /
   `sweep_orphan_serves` (all defined, zero callers); `stop_server.py` killed only
   the python PID (no `/T`); and `find_orphan_serves` requires `.worktrees` in
   cmdline/cwd, which project-root orchestrator serves never contain (plus psutil
   was never installed, so it no-op'd anyway). Fix: PID tracking in
   `~/.sweave/serves.json` + boot reclaim (dead-owner + port-probe verified) +
   lifespan `shutdown_all` + 5-min idle sweeper + `taskkill /F /T` in
   `stop_server.py`. Concurrent second servers are safe (live-owner entries are
   skipped). Your own `opencode` TUI / `:4123` serve are never touched (only
   tracked PIDs are ever killed).
6. **Ephemeral test servers: isolated home + never the user's port**
   (2026-09-13). A scratch server for live gates boots with an
   ISOLATED home (`$env:HOME`/`$env:USERPROFILE` = tmp dir — the
   child inherits process env; a hashtable built but never passed to
   `Start-Process` does nothing, and the server silently uses the
   REAL home, sweeping real state). Verify isolation by effect
   (token file appears under the tmp home), never by assumption.
   Never bind the user's live port; never `start_server.py` for a
   scratch instance (it shares `web.pid`/`web.log`); PID-scope every
   kill and confirm the user's server answers after.
7. **Backend fixes are invisible until THAT server restarts + never
   mutate live stores out-of-process** (2026-09-14, two live bites).
   (a) The user's server (PID 27388, booted 01:12) predates the
   working tree: `GET /api/harnesses` still listed only `opencode`
   and new endpoints 404d while the UI (vite dev, live source)
   already showed the new surfaces. Symptom pattern: UI offers what
   the API doesn't have. Fix is a restart (no turns were running;
   check `/api/delegations?status=running` first), never parallel
   editing. (b) A scratch create/delete probe via the API left
   `zz-debug-harness` in server MEMORY after the file was cleaned
   directly — the server re-lists it until restart; file edits lose
   to in-memory stores on the next upsert. Probe live state with
   no-op reads; when a write probe is unavoidable, do it through
   the API and delete through the API. (c) Mis-scoped records:
   `Sweave/.sweave/agents.json` holds full `scope="global"` copies
   (pre-2026-09-11 shape) — the list shows "global", but a
   scope-hinted global lookup skips the project file, falls to the
   seed view, and PUT 400s "seed view ... cannot be edited here".
    `SpecialistResolver.locate()` (project -> global -> seed by FILE
    LOCATION) is the single lookup for PUT/DELETE write-back; never
    trust the scope label for routing a write. (d) A "restart" is not
    a restart until the NEW process owns the port (2026-09-15: the
    stats page served the pre-1b payload shape after a restart —
    `undefined.toFixed` blank-screened the UI — because the old
    process was still serving while the new one died on the port;
    `web.log` even showed the new banner AND the old process's
    requests in one file). Verify by effect: process start time newer
    than the code commit + the response shape actually changed
    (`GET /api/stats/summary` keys, not just HTTP 200).
8. **Seed views vs raw overrides + cross-harness session ids**
   (2026-09-14). (a) The global store holds hollow `scope="seed"`
   override records (old ones with stale baked `harness` defaults):
   `list_resolved`/`resolve` must serve the MERGED `_seed_view`,
   never the raw record — and `harness_override=None` means "inherit
   the YAML", the only state that distinguishes "user chose" from
   "never chose". Both setters (`set_seed_model`/`set_seed_harness`)
   must carry the other dimension over, or they wipe it. (b) Engine
   sessions are `eng_*`, opencode `ses_*`: attaching a foreign id
   mints a charter-less fresh session under that string (silent
   amnesia) — `_engine_session_resume()` spawns instead. History
   never transfers across harnesses by design. (c) The opencode side
   needs the mirror: `_ensure_session` must ignore non-`ses_*`
   stored ids WITHOUT verifying (a foreign id can answer non-404
   and then die in `_send_message`'s guard — live 2026-09-14:
   `eng_*` via the engine→opencode fallback), and only HTTP 200
   reuses (404 + anything else recreates). Fixture note: mock ids
   must be `ses_*` with underscore — `ses-foo` (hyphen) is foreign
   by the same rule and silently takes the create path. (d) The
   automatic engine→opencode retry is REMOVED (2026-09-14, clarity
   over obscurity): an engine-selected turn that fails fails loud,
   full stop — a retry would start a history-less session, bill
   twice, and misattribute the error (all three observed live the
   same night).
9. **Stopping/restarting the server used to orphan the engine sidecar
    too** (2026-09-14: a pile of `node.exe` "Node.js" entries in Task
    Manager surviving server stops). Same shape as item 5 but a second
    leak with its own causes: the lifespan shutdown reaped opencode
    serves and never touched the sidecar, and `CREATE_NO_WINDOW`
    children aren't console-attached, so closing the terminal (or
    Ctrl+C, which runs lifespan WITHOUT a sidecar teardown) left the
    node process behind while every restart spawned a fresh one.
    Killing the strays by hand is safe (sessions persist in
    `~/.sweave/engine/sessions.json`; the next engine turn spawns a
    fresh sidecar lazily). Fix mirrors the serve reclaim:
    `~/.sweave/engine-sidecar.json` PID tracking (written on spawn)
    + boot sweep (adopt a live version-matching sidecar, else kill a
    stale pid ONLY when its command line is our `serve.js` — never
    kill on pid alone: recycled pids and other Node apps are left
    alone) + lifespan `shutdown_sidecar` (terminate, force on
    timeout; adopted/URL sidecars untouched). `stop_server.py`'s
    `taskkill /F /T` already covers the tree-kill path.

## Opencode harness & wire protocol

0. **M1.12 permission wire (2026-09-10, pinned + live-gated).** The ONLY pending-
   permission surface in 1.18.29 serve is the `/event` bus — every candidate list GET
   returns the SPA HTML catch-all with 200 (filter on `content-type`/`<` prefix, never
   trust 200). Reply is `POST /session/{sid}/permissions/{rid}` body
   `{"response": "once"|"always"|"reject"}` (key `response`, NOT `reply`; other key →
   400 `Missing key at ["response"]`) → 200 `true`. Root-rule patterns: last-match-wins
   (`findLast` in the binary), checked patterns are `path.join(dirname(file), "*")`
   with platform separators; render rules with `<root>{sep}*` (+ `**`), never
   forward-slash on Windows. After an allow reply the tool runs and its terminal
   content lands as a NEW assistant message — the old stream doesn't re-deliver
   terminal; wait for bus `session.idle`, then `GET /session/{sid}/message`. And
   opencode may deliver the WHOLE message stream as one newline-free JSON document —
   ALWAYS parse with brace-depth splitting (`_split_json_stream`), never `"\\n"`
   line splitting.    Free-model providers can hang entirely (zero stream bytes for
   minutes on ANY prompt) — don't diagnose that as a permission hang; permission
   hangs always come with a `permission.asked` event.

0b. **M1.12 amendment 1 — the ask→question bridge is IN-BAND now
   (2026-09-10)** (corrects 0/6's assumption that the out-of-band stall
   branch is reliable). Incident: session `Sweave-20260910-071906-787887`
   — two 900s turn deaths on a LIVE `permission.asked` with NO `stalled`
   trace and NO escalation record. Why the old net failed is still
   undetermined (byte-silence watchdog never tripped, or scheduled
   branch never resumed) — DON'T trust silence-based ask recovery.
   The primary path: plugin `sweave/runtime/permission_bridge_plugin.ts`
   → island `~/.sweave/opencode/plugins/` → injected ONLY into sweave
   serves via `OPENCODE_CONFIG_DIR` (`ServeRunner.start`). Standalone
   opencode NEVER executes it (user ruling: a plugin is code —
   project-dir `.opencode/plugins/` would auto-run in every session and
   could block standalone asks on a dead sweave server; agents/MCP
   config entries are inert clutter and may stay in the repo).
   Plugin contract: ferry only, never reply itself (`event` hook,
   fire-and-forget fetch to `POST /api/permission/hijack`, token via
   `process.env.SWEAVE_MCP_TOKEN`, sweave URL via
   `SWEAVE_HOST`/`SWEAVE_PORT`); the reply POST is sweave's job
   (it owns the serve URL from the session registry
   `permission_bridge.register_session` — added in
   `SpecialistRuntime` after `_ensure_session`).    Scope decision =
   project record (`Project.permission_roots`) evaluated in
   `resolve_hijack_request`; in-scope → auto `once`, out-of-scope →
   blocking human question (the runtime's stall branch stays as
   FALLBACK only). Gotchas if you touch it: the island is derived at
   call time from `Path.home()` (`_island_dir()`) — never cache it in a
   module constant (tests redirect home); a plugin copy failure
   degrades silently to the out-of-band path (logged, never raises).

0c. **Loading the bridge plugin on 1.18.29 (live-gated 2026-09-10).**
   Two pins that CONTRADICT current opencode docs:
   (1) `OPENCODE_CONFIG_DIR` custom directory does NOT load its
   `plugins/` subdir on 1.18.29 (config.plugin stayed empty); the
   seam that works is the `plugin` config ARRAY carrying the plugin's
   absolute path (`["<abs path .ts>"]`, POSIX slashes) delivered via
   the `OPENCODE_CONFIG` env var pointing at the island
   `~/.sweave/opencode/opencode.json`. both env vars are injected
   by `ServeRunner` per spawn (from `ensure_permission_bridge`).
   (2) plugin `console.*` output does NOT appear in the serve stdout
   or opencode's own log — the observable channel is the SDK
   `client.app.log({body:{service, level, message}})` (messages land
   in `~/.local/share/opencode/log/opencode.log` with
   `message="..."`). (3) any FastAPI route defined in a file with
   `from __future__ import annotations` MUST import its annotation
   types (e.g. `Request`) at MODULE level — a function-local import
   leaves the annotation string unresolved and FastAPI silently
   reinterprets the parameter as a required query field (422
   `missing query field "request"`). Live gate: `scripts/
   m1_12_bridge_gate.py` — 3 scenes GREEN (in-scope auto-allow via
   plugin; out-of-scope → escalation → `allow once` → content;
   deny → loud abort). The older `scripts/m1_12_live_gate.py` was
   committed BROKEN (line 318 concatenated `return` onto the
   `print`; compile check now part of the gate routine).

1. **Sessions persist in `~/.local/share/opencode/opencode.db` (SQLite)** (corrects the
   M1.3 step 0 probe — "0 new files" was misleading: a new row was inserted into the
   `session` and `message` tables). The `session_id` persisted on the `Specialist`
   record survives opencode process restarts. The 404-recreate path in
   `_ensure_session` covers a deleted session or changed worktree path. The worktree
   re-injection preamble is still required (cwd binds to the serve process; sessions
   are tied to the cwd at create time via `message.path.cwd`).
2. **Multi-provider config** (M1.3 K-revised): the v2 `POST /session/{id}/message` body
   requires `body["model"]` to be `null` or a structured `{providerID, modelID}`
   object — **bare model names are rejected with 400**. The harness always emits the
   structured pair when the `ModelRef` is complete; the v1 record's bare-string path
   falls back to the unqualified name (with a warning). After rotating providers, run
   `opencode models` to see canonical names.
3. **Mock + wire fixtures MUST emit `info.time.completed` + `info.finish` on every
   response** (M1.9 step 1). The old "parts + role==assistant" heuristic in
   `OpenCodeProcess.send` fired on a delta that happened to include a parts list
   before the assistant message was done — that was the bug. Terminal detection
   requires both flags. New tests that build a stream directly use the
   `_parts_model_stream` helper (sets the terminal flag by default). Any new mock of
   the opencode v2 wire must include the terminal flag from the start or it hits the
   "no terminal flag set" error path.
4. **`SpecialistRuntime._send_message` reads `info.error`, not just parts**
   (2026-09-10 rerun incident). The runtime bypasses `OpenCodeProcess.send` and
   parses the stream itself — it collected `text` parts only, so an upstream
   rejection on a 200 stream (401 CreditsError after a model switch, zero text
   parts) returned `""` as SUCCESS and the chat loop persisted an empty assistant
   message (turn "did nothing"; the error was visible only in opencode's sqlite
   `message.data.error`). `_send_message` now mirrors the harness: `info.error`
   (any turn) → `[chat error: <name>: <message>]`, no-text + no-terminal →
   incomplete-turn error. Ground truth for "what did the serve actually record"
   is `~/.local/share/opencode/opencode.db` (`message.data.error`, `part` rows).
5. **httpx `client.stream()` yields nothing under MockTransport with a manually
   assigned `ByteStream`** (found while testing #4). To unit-test
   `_send_message` parsing, fake the stream context manager directly (see
   `_send_message_proc` in `tests/test_specialist_runtime.py`), not the transport.
6. **Any permission resolving to `"ask"` hangs a headless serve forever**
   (2026-09-10 stream-probe: two 5-min ReadTimeouts, then a third turn that
   got nothing on the wedged session). The `bash` tool's
   `external_directory` check fires on outside-cwd paths and defaults to
   `ask`; with no UI to answer, the tool sits at `status=running` and
   NOTHING surfaces (no part, no error -- the DB just shows a `start`
   timestamp with no end). Fix is config, not timeouts: the rendered
   per-project `opencode.json` carries a managed top-level
   `{"external_directory": "allow"}` (`_ensure_top_level_permission`;
   user-owned blocks are never overwritten, at most warned about).
   Deliberately NOT `"*": "allow"` -- danger gates stay in the
   per-agent profiles (`runtime/agent_permission.py`). Other
   ask-defaults (`doom_loop`, ...) keep defaults until one proves it
   hangs; each gets its own entry, never a wildcard.
7. **TurnStatusBar hooks order**: every hook (and the pure message
   reads feeding the quiet tracker) must sit above the
   `if (!isRunning) return null` early return -- the bar mounts idle
   and starts later, so anything below the return is a Rules-of-Hooks
   violation that only explodes when a turn starts (caught by the
   ChatLab stream tests, not by idle renders).

## Provider stubs in engine tests: drain the body or the NEXT test 501s

*(2026-09-27 — this cost two phantom "provider 501" failures that were carried
as pre-existing for a week, and it is invisible from the failing test.)*

Every `tests/test_engine_*.py` provider stub is a `BaseHTTPRequestHandler` on a
`ThreadingHTTPServer`, and the REAL node sidecar talks to it. `protocol_version
= "HTTP/1.1"` means **keep-alive**, and Node's fetch pools the connection, so
one stub serves every request in the module.

**The trap**: a stub shaped like

```python
def do_POST(self):
    if self.path == "/chat/completions":
        body = self._read_json()      # body read ONLY on the happy path
        ...200 SSE...
        return
    self.send_response(404)          # unknown path: body never read
```

leaves the request body sitting in the socket buffer. The next request on that
connection is then parsed as

```
{"model":"minimax-m3",...,"stream":true}POST /chat/completions HTTP/1.1
```

so `BaseHTTPRequestHandler` answers `501 Unsupported method ('{...}POST')`. The
failing test is the one that ran *second*; the culprit is the one before it.

- **Rule**: read the body once at the top of `do_POST`, unconditionally
  (`req = self._read_json()`), and branch on `self.path` after. `tests/test_engine_tools.py`
  and `test_engine_history_hygiene.py` already had it right — copy those.
- **Symptom to recognise**: a provider test that passes alone, passes by node-id,
  and fails inside its own file, with a 501 whose body is Python's default
  `Error response` HTML page. The HTML means *your stub*, never the provider.
- **The method name is hidden**: `sweave-engine` slices the error message to 500
  chars and the Python error page is ~470, so `Unsupported method ('GET')` is
  cut off. To see it, log the method in the stub (override `send_error`, or
  implement `do_GET`/`do_PUT`/… and log) — do not guess from the status.
- **Cheap repro**: the bug lives in the engine-harness/stub pair, not pytest.
  Drive two turns through one sidecar by hand (a messages-flavor model, then a
  chat-flavor one) and it reproduces in ~6 s, versus 84 s for the failing suite.

## Reading checked-in text in tests on Windows (CRLF)

*(2026-09-27 — a Windows-only red that read as a product drift for weeks.)*

This repo has **no `.gitattributes`** and `core.autocrlf=true`, so every
text file checks out CRLF on Windows. A test that imports a checked-in file raw
(`import INDEX_HTML from "../../index.html?raw"`) and matches it with a regex
containing `\n` **fails on Windows only** — here, the no-FOUC theme inline pin
(`var PRESETS={...};\nvar DEFAULT_DARK`) went red while `tokens.ts` was perfectly
in sync.

- **Rule**: write `\r?\n` (or normalize the string) in any test regex that spans
  a line break in a repo file. A `toContain` on a single line is safe; a
  `\n`-anchored regex is not.
- The repo-wide alternative (add `.gitattributes` with `* text=auto eol=lf`) is
  **not** taken: it rewrites every file's line endings on the next commit. Not a
  decision to make inside a bug fix.
- Same trap applies to any "the generated file is in sync" pin.

## The same drain trap in TEST form: a stub helper that re-drains hangs instead of 501ing (2026-11-23)

*(Concurrent tools Step 3 — cost most of a debugging session before it was
seen; the symptom is the opposite of the keep-alive trap above.)*

`tests/test_engine_*.py`'s rule is "read the body once, unconditionally".
The test-file variant bites differently: a **stub HELPER** that drains the
body in a `createServer` wrapper and hands `(req, res)` to a per-test
handler, where the handler **attaches a second `data`/`end` pair** to the
same request "to read its own body". The second `'end'` never fires (the
stream is already consumed), so the response is never written and the
`fetch` inside the code under test hangs forever — the test file neither
passes nor fails; the suite dies at its timeout with `tests 1, fail 1` and
no error text.

- **Rule**: a per-test handler handed `(req, res)` from a draining wrapper
  answers the response directly; it must NOT re-read the request. If a
  handler needs the body, the wrapper parses it and hands it over (the
  wrapper's `seen` array) — or the test goes back to one flat handler that
  drains once (the `handoff-tools.test.mjs` shape).
- **Recognise it**: the whole file times out with every test's duration at
  the ceiling and zero assertions reported. Bisect with a `setTimeout(() =>
  process.exit(1), N)` guard inside `fn` — it converts the hang into a
  one-line print of exactly which call hung, and (via a stub-side log of
  what was SEEN) tells you whether the request even arrived.

## Vitest: a green suite that exits 1

*(2026-09-27 — `@pierre/diffs` + jsdom.)*

`@pierre/diffs`' diff web component does `new CSSStyleSheet();
sheet.replaceSync(css)` and `shadow.adoptedStyleSheets = [sheet]`. jsdom 24 has
`CSSStyleSheet` (CSSOM) but **no** `replaceSync`/`replace`, and no
`adoptedStyleSheets` anywhere. React surfaces the failure asynchronously, so it
lands *after* the test that rendered it finished: the report says
`504 passed`, one `Unhandled Error`, and **exit code 1**.

That exit code is what breaks the repo gate: three Python tests shell
`npm test` and assert `returncode == 0`, so one unhandled error fails three
unrelated Python tests. Fix the environment, not the gate — the shims live in
`sweave-web/src/test/setup.ts` next to the `ResizeObserver` one.


1. **Tests that drive `SpecialistRuntime.run` end-to-end MUST set
   `SWEAVE_MOCK_OPENCODE=1`** (the existing seam) via a module-scoped autouse fixture.
   Without it, `ServeRunner.start()` spawns a real `opencode serve` subprocess, which
   occasionally fails to bind (`RuntimeError: opencode serve exited early`) under
   full-suite load and turns the test order-dependent. The fixture is wired in
   `tests/test_m1_3_step3_job_runner_integration.py`,
   `tests/test_m1_4_5_step1_model_ref_contract.py`, and
   `tests/test_m1_4_5_step2_switch_semantics.py`; a regression test
   (`test_runtime_runner_is_mocked_no_real_subprocess`) pins the invariant. Copy the
   fixture from one of those three into any new runtime-path test file.

2. **Never assert against the real `~/.sweave` from tests — and never
   assume `Path.home` patches are enough** (2026-09-09: every
   `POST /api/projects` in the suite landed `p-*` / `proj-*` junk in
   the REAL `~/.sweave/projects`, 130+ dirs, and hijacked the
   `active_project` pointer). The HTTP stack runs on the import-time
   `project_manager` singleton (`sweave/projects.py:617`), early-bound
   by `sweave/api/projects.py` and `sweave/web/server.py` — an
   already-built object no home patch can redirect. Cover comes from
   the autouse `_isolate_project_manager_singleton` fixture in
   `tests/conftest.py` (tmp-backed singleton, all three bindings,
   per test). If you add a FOURTH early-bound `from sweave.projects
   import project_manager`, extend that fixture. Env-only home
   fixtures (`HOME`/`USERPROFILE` without a `Path.home` patch) are
   banned for home-reading tests — the autouse patch wins and the
   planted files diverge (see `test_m1_9_step4_visibility.py`
   `home_dir`).

3. **Stubs replacing ``SpecialistRuntime._send_message`` must accept
   every optional callback** (2026-09-09: adding ``on_reasoning``
   broke 23 tests across 10 files — every ``fake_send`` with the old
   ``(self, body, trace, on_chunk=None)`` signature). The runtime
   always passes both callbacks; a stub missing one turns every
   turn into ``[chat error: TypeError...]``. When adding a callback
   to ``_send_message``, update all ``fake_send*`` stubs in the
   same change (grep ``async def fake_send`` under ``tests/``).
    3b. **System-send doubles must invoke ``on_chunk``** (2026-09-13).
    ``_bounded_system_send`` waits for the first streamed byte
    (``PRE_MODEL_TIMEOUT_SECONDS``, prod 950s, conftest shrunk to
    1s) before letting the send run on — a double that never calls
    ``on_chunk`` (early ``test_prompt_template.spy_send`` returning a
    bare ``MagicMock``) trips the bound and reads as a stall. The
    real harness invokes ``on_chunk`` on text parts; doubles should
    too (call it once then return).
    3c. **``run()`` doubles must accept the step-4 kwargs + every
    ``run()`` caller resolves the harness FIRST** (2026-09-13).
    ``run(harness=, project_dir=, permission_roots=)`` broke the
    narrow ``_StubSpecialistRuntime.run`` double in
    ``test_job_runner.py`` (same rule as 3: update doubles in the
    same change). And files driving ``run()`` without the item-1
    mock (e.g. ``test_specialist_runtime.py``) silently routed at
    the REAL sidecar after the default flip — green-but-slow via
    fallback, except the timing-sensitive parallel test which went
    red. Symptom: unexpected `harness_selected`/`fallback_used`
    warnings in captured logs + suite slowdown.

4. **Test answerers for escalation flows must be gated, never
   fire-once** (2026-09-11: a fire-once answerer answered the
   pre-created hold in ~10ms — before the 50ms stall even engaged —
   routing the test into supersede-create instead of the reuse path,
   and hanging the suite when the new card had no answerer left).
   Gate on the trace marker that proves the path under test ran
   (``permission_reused`` / ``permission_hold_wait`` /
   ``turn_soft_limit_asked``), then answer. A pure-creation path
   (late-answer) needs no answerer at all. Symptom of getting this
   wrong: the suite hangs with zero output (faulthandler shows an
   idle loop — coroutine frames are invisible).

4. **A fake httpx client that stubs only `.stream` still makes REAL
   requests** (2026-09-27, found as a coin-flip full-suite failure).
   `SpecialistRuntime._send_message` audits user-message ids with
   `_list_opencode_user_ids(client, ...)` — a real
   `client.get("/session/{id}/message")` — once before the stream and
   once after it. With `process._client.stream` faked and
   `base_url="http://x"`, those two calls went to the wire; the
   reader's `except Exception: return []` swallowed the failure, so
   nothing looked wrong except TIME: `test_runtime_reader_unknown_part_
   degrades_too` measured 5.5s or 10.2s run to run (a DNS/connect
   timeout) against its own 10s `asyncio.wait_for` budget, and failed
   whenever the resolver was cold — 1-in-6, on a suite that had
   reported 6 pre-existing failures for a week. Fixed by stubbing
   `.get` too: 0.42s, deterministic, 32 tests in 1.26s. Two lessons:
   stub the WHOLE client surface the code under test touches (grep the
   reader for `client.`), and treat a hermetic test that is slow and
   bimodal as a real network call, not as machine load — check
   `--durations` and the test's own trace timestamps (the reader's own
   trace showed 2.7s of a 10.4s call, which is what pointed at the
   untraced part).

## MCP surface

1. **The auth token is the only seam between the sweave MCP server and the API**
   (M1.6). Both the stdio server (`sweave/mcp/`) and the API router
   (`/api/mcp/specialists`) read the shared token at `~/.sweave/mcp_token`
   (auto-generated on first call, mode 0o600 best-effort). It is **localhost-only** —
   the only thing standing between the MCP surface and the endpoint. End-to-end tests
   on the MCP path MUST set `Path.home` to a temp dir (the token path derives from
   `Path.home()`; don't overwrite the real user's token). The TestClient fixtures in
   `tests/test_m1_6_step1_mcp_server.py` and `tests/test_m1_6_step3_orchestrator_wiring.py`
   already do this. The token is also passed via `SWEAVE_MCP_TOKEN` env var (set by the
   per-project opencode.json `environment` block) so opencode-spawned subprocesses read
   it without touching the home file.
2. **Per-project opencode.json plumbing is idempotent** (M1.6). `ensure_mcp_config(project_dir)`
   writes/refreshes the project's `opencode.json` so the orchestrator's serve session in
   that cwd sees the sweave MCP server. The `_sweave_managed` marker inside the
   `mcp.sweave` entry is the contract: presence = sweave wrote it, absence = user wrote
   it (leave it alone). New fields for the sweave MCP entry go in `_sweave_mcp_entry`
   in `runtime/mcp_config.py` — the single source of truth. `M1.6_DISABLE_MCP_PLUMBING=1`
   is the test/CI kill switch.
3. **MCP handlers register the *params* models, never the request models**
   (2026-09-09: every `tools/call` failed with -32602 "Invalid request
   parameters", so `defer` / `list_specialists` / `ask_human` NEVER worked
   over the wire). The lowlevel runner validates the incoming `params`
   member against the registered type: `CallToolRequest` has a required
   `params` field, so `{"name": ...}` never validates. Register
   `PaginatedRequestParams` for `tools/list` and `CallToolRequestParams`
   for `tools/call`; the dispatcher reads `params.name` /
   `params.arguments`. `tools/list` only worked by accident (all-default
   fields). The stdio round-trip test (`test_mcp_server_stdio_round_trip`)
   pins `tools/call` over the wire — never sidestep it again (the old
   "SDK requestState mismatch" comment was this same bug misdiagnosed).
4. **The lifespan exports `SWEAVE_MCP_TOKEN` into the server env**
   (2026-09-09). The per-project opencode.json sets
   `environment.SWEAVE_MCP_TOKEN = "{env:SWEAVE_MCP_TOKEN}"` (opencode
   expands `{env:...}` in file config); the expansion source is the
   serve's inherited env, so the server must export the canonical token
   or the expansion is empty/stale and every tool 401s. The MCP server
   itself prefers the env var and falls back to `~/.sweave/mcp_token`.
   Tests that boot the lifespan must expect the export (it is restored
   on shutdown); the stdio round-trip test passes the tmp token to the
   child explicitly.
5. **Tool gating lives on opencode-native agents, not in the MCP
   block** (2026-09-09 full cutover). The managed `agent` map
   (`sweave-orchestrator` / `sweave-specialist`) is rendered from
   `sweave/agents/*/config.yaml` + `runtime/agent_permission.py` on
   every project activation; `SpecialistRuntime` pins each turn via
   `body["agent"]`. The orchestrator prompt's single source of truth
   is the YAML (the legacy one-off system send is skipped for the
   orchestrator; specialists keep it for role flavor). Serve-side
   config discovery walks UP the directory tree (the `mcp list` CLI
   does not), so worktree serves see the project file -- agent
   permissions, not file placement, are the isolation boundary.
6. **M1.11: blocking questions replace the native `question` tool;
   specialists escalate via `escalate`, not `ask_human`** (2026-09-10).
   Both managed agents deny `question` (the headless serve cannot
   answer it and Sweave never intercepts it). Specialists deny
   `sweave_defer` / `sweave_list_specialists` / `sweave_ask_human`
   EXPLICITLY (never restore the `sweave_*` wildcard — it would
   re-deny `sweave_escalate`, the only sweave tool specialists may
   call). Questions have NO deadline (`deadline_at=None`); the
   ChatLoop hold-open (`_wait_for_escalation`, unbounded poll) is
   what keeps the turn running — NOT an MCP long-poll (the 30s MCP
   timeout is irrelevant by design). Skip is `POST …/skip
   {confirmed: true}` (409 when unconfirmed); the UI's
   `window.confirm` is the system-issued guard, never LLM text.
7. **Unprovisioned MCP servers list zero tools** (2026-09-12:
   standalone opencode discovers the same per-project opencode.json
   via upward resolution and paid full tool-schema context for tools
   that cannot work without the Sweave API). `_managed_session()`
   (`SWEAVE_MCP_TOKEN` env present-nonempty) gates `tools/list`
   (empty, silent — no MCP-error spam) + `tools/call` (clean
   rejection). Managed spawns always carry the env (lifespan export
   -> opencode.json `environment` block); `{env:...}` expanding to
   empty still gates correctly via `bool()`. Tests asserting the
   managed surface must `monkeypatch.setenv` (never bare
   `os.environ` — leaks mask the unprovisioned pins).

## Windows console flashes + locale I/O

1. **Every subprocess spawn goes through `sweave/platform.py`**
   (2026-09-09: each chat turn flashed 2-3 CMD windows — the transcript
   snapshotter's `git` calls). Console-subsystem children (`git.exe`,
   `python.exe`, `opencode.exe`, `gh`, `docker`) flash a window unless
   spawned with `CREATE_NO_WINDOW`. Use `run_no_window` /
   `check_output_no_window` (sync) and `creationflags_no_window()` for
   `asyncio.create_subprocess_exec`. Children opencode spawns itself
   (the MCP server) can't take our flags: the opencode.json command
   uses `pythonw_executable()` (`pythonw.exe`, windowless; stdio pipes
   work identically).
2. **JSON reads must be `encoding="utf-8"` wherever writes are**
   (2026-09-09: a live assistant reply containing an emoji crashed
   every lifespan `load()` on cp1252-locale systems with an uncaught
   `UnicodeDecodeError` — the next server restart would not boot).
   `atomic_write_json_sync` writes utf-8; `ProjectManager.load` read
   with the locale default. Fixed + pinned by
   `test_load_reads_utf8_session_content`; the load's except clauses
   also catch `UnicodeDecodeError` so one bad file still can't poison
   the boot.

## Delegation & Session schema

0. **"Settled" has exactly one owner, and it includes `review`** (2026-09-30).
   `is_join_settled` / `JOIN_SETTLED_STATUSES` in `runtime/delegation_store.py` is
   the single predicate for "this delegation owes the chain nothing": `done`,
   `failed`, **and `review`**. Use it; never write a status set inline. The chain
   guard did (`{done, failed}`) and the cost was a lie told to the model: a
   *successful* delegation lands in `review`, so success never released its
   reservation, the orchestrator could only defer to a specialist **once per
   turn**, and the second attempt returned `409 rejected` while the specialist sat
   in review. Failure released fine — so the leak looked like it was on the error
   path when it was on the *success* path, and only reproduced when one turn
   needed the same specialist twice (which is why the review backstop is where it
   surfaced). Same class: `rebuild_chain_state` treated `{queued, running, review}`
   as *active*, i.e. the third definition of the same word in the same process.
   When a rule needs "is this finished?", grep for `is_join_settled` first.

   Companion, and the reason a reservation must never be taken before the record
   exists: **check, then commit.** `validate()` is a pure check;
   `DelegationManager.commit(record)` is the only writer of the per-chain
   reservations, and callers invoke it *after* the delegation record is created.
   Reserving inside `validate` meant anything raising in the gap (an unknown
   harness override → 400, a store failure) stranded a target that no delegation
   ever backed. Reservations are counted per agent, not boolean, because two
   concurrent defers to one agent can both pass the check before either commits.
    A chat turn is its own chain root (`chain_root_id` is None on the turn, so
    children carry the turn's delegation id), and three ChatLoop paths settle the
    turn by writing the store directly — the crash cleanup, the Stop backstop
    (both of which run after the turn body is gone), and `_finalise_turn` (the
    normal path — 2026-10-06 audit: it was the one path that never released, so
    every ordinarily-completed turn leaked a chain entry for the life of the
    process) — so they call `ChatLoop._release_chat_chain` instead of
    `JobRunner._transition`. Miss those
    and every crashed/cancelled turn leaks a chain entry for the life of the
    process. Still true after the fix: the guard is per-process, so a restart
    empties it and `rebuild_chain_state` is a hand-run repair tool with no
    production caller.

0b. **The chain rule is "one unsettled delegation per specialist per chain", not
   a cycle check** (2026-09-30 rename, user-ruled). It was `LoopDetectedError` /
   `loop_detected` / "your target is already in the active chain"; it is now
   `AgentBusyError` / `specialist_busy` / "already has an unsettled delegation on
   this chain". The check is a flat per-chain set of engaged agent names, not
   `target in ancestor_path(parent)`, so the usual refusal is a **busy
   specialist** — and the old wording taught the orchestrator to "pick another
   target" for a specialist that was merely working. Ancestor cycles (A→B→A) are
   still caught, but only as a corollary (an ancestor is unsettled by definition
   while you run under it). Two facts worth keeping in your head: at the shipped
   `max_depth=2` the depth cap makes a 3-cycle unreachable *before* this rule can
   see it (verified: `depth_exceeded` at 2, `specialist_busy` only from 3), so
   this rule was in practice a concurrency limit; and it forbids **parallel
   fan-out to one specialist**, which is *not* a cycle. Do not "fix" that by
   walking ancestors without reading this: a specialist's durable conversation is
   one per `(Session, specialist)` (`Session.specialist_sessions`, keyed by name
   alone), so two concurrent same-agent delegations resolve to the SAME engine
   session and the second dies with `engine_failed_before_work: turn_active`
   (seen live). Parallel fan-out needs per-run conversations first — the
   ephemeral-run ruling in `docs/SUBAGENT_TEMPLATES_PLAN.md`, still unlocked —
   and that plan's ruling 2 explicitly refused a spawn path forking "past the
   DelegationManager gates", so loosening the gate ahead of it reopens a hole on
   purpose. Also beware the word collision: the *engine's* doom-loop guard and
   R6's "learned loop guard" are unrelated features — do not rename those.

1. **Schema-version field gate** (M1.7 + M1.9). `test_v3_field_set_includes_all_m1_1_plus_m1_6_fields`
   in `tests/test_delegation_store.py` pins the public Delegation field set — any new
   field requires bumping `SCHEMA_VERSION` in `runtime/delegation_store.py` AND adding
   a migration helper (`_migrate_vN_to_vN+1`) that defaults the new field for older
   records. (M1.7 step 2's "no schema bump" reasoning was wrong — the gate is real;
   bumping 3 → 4 + `_migrate_v3_to_v4` was the fix, and 4 → 5 + `_migrate_v4_to_v5`
   for `needs_attention`.) Session schema is looser: new fields get
   `data.get("...", default)` in `Session.from_dict` so legacy files load without a
   helper. Check both before adding a field.

1b. **A dataclass field whose `None` is MEANINGFUL cannot default to `None` when
   `__post_init__` fills it** (build stamp, schema 19, 2026-11-30). `Delegation.build_stamp`
   means `{backend, commit, dirty}` on a mint, but `None` means "written before the
   stamp existed" — and the naive default-plus-`__post_init__` pattern
   (`if self.build_stamp is None: self.build_stamp = get_build_stamp()`) re-stamps
   EVERY loaded old record on boot, because `from_dict` constructs through the same
   `__init__` and cannot tell a load from a mint once both arrive as `None`. The fix
   is a private module sentinel as the field DEFAULT (`_BUILD_STAMP_MINT = object()`):
   absent = mint (post_init stamps once), explicit `None` = pre-stamp record (kept),
   explicit dict = loaded stamp (kept verbatim). Same trap awaits any future field
   where "absent" and "present-but-none" must stay distinct — the migration
   `setdefault`s the REAL value, not the sentinel.

2. **M1.13 archive sub-state (2026-09-11 ruling, ARCHIVE-not-delete).** Delegation
   records carry an additive `archived: bool` + `archived_at` timestamp (schema v6,
   `_migrate_v5_to_v6` defaults False/None; v4 records pass through BOTH v4->v5 and
   v5->v6 migration steps — the chain is per-version, not just `if < SCHEMA_VERSION`).
   The boot sweep (`sweave/runtime/delegation_archive.py::sweep_archive_delegations`,
   wired in the lifespan right after `_recover_interrupted_delegations`) archive-flags
   every record whose `project_name` is unregistered or whose workdir is gone;
   records with `project_name=None` (the fallback store's own rows) are NEVER swept.
   The project/session delete endpoints cascade the same flags
   (`archive_project_scope` / `archive_session_scope`) — hooks run BEFORE the
   registry entry is removed so the workdir is still resolvable. Per-project
   aggregates persist at `~/.sweave/archived/{slug}.json`; `source` is derived at
   READ time ("store" rows win over "index" rows), never written into the index.
    GET /api/delegations: `?archived=false|true|all` (default false = archived
    hidden) + `?include_archived=true` adds the `archived_projects` aggregate rows.
    Idempotency gotcha: a second server process (e.g. `run.py --check`) sweeps and
    archives, but the LIVE server still holds its own in-memory copy of the same
    `delegations.json` and rewrites the un-archived records on its next persist —
    the flags re-apply on the next real server restart. Don't "fix" this by
    restarting the live server mid-flight.

3. **Session writes are split-brain by design (2026-09-20 lazy-load).**
   `save_session` persists META only — an in-memory `add_message` followed
   by `save_session` silently drops the row (no error; the meta just
   heals its count from the resident list). New rows go through
   `ProjectManager.append_message` (one jsonl line + meta bump); edits to
   already-persisted rows (rerun supersede flags) go through
   `save_messages` (explicit log rewrite). Tests that build rows in
   memory must call `save_messages`, not `save_session`. Readers that
   only need name/status/children/context must use `get_session_meta`
   (never fault a transcript to check a name — the titling pre-check
   did exactly that on every turn).

4. **Direct-mode workspace and delegation store are different roots (2026-09-24).**
   A Direct session executes in its per-session worktree, but its delegation
   records and bind-time engine-session updates still live in the project store.
   Use the project path for store reads/writes and the session workspace only for
   runtime cwd, abort, and history rewrite; mixing them makes Stop or synthesis
   miss the live record even though the turn appears active.
5. **Direct permission scope has two roots (2026-09-25).** The engine turn's
   `cwd` is the session worktree, but its `project_dir` is the project root so
   the rendered external-directory map includes the real `.worktrees` base.
   Passing the worktree as `project_dir` drops that root and asks permission for
   the agent's own workspace. Direct `edit`/`write` also carries an explicit
   `write_scope`; widening the read scope must not widen writes to the main checkout.
6. **A deferred child's project comes from its PARENT, never from the active
   project** (incident 2026-10-03, session `Sweave-20260927-160116-a03dec`).
   The MCP `defer` tool posts `{task, agent, parent_task_id}` and **no**
   `project_name`, and `POST /api/v2/tasks` used to fall back to
   `state.active_project_name()` — a property of whichever project the
   BROWSER had focused. A chat turn in Sweave deferred to
   `backend-specialist` and the child was filed under EspritMarket
   (`project_name="EspritMarket"`, `parent_task_id=chat-3c798a4aa246`), so with
   `worktree_policy: none` — where the project root *is* the working directory —
   the specialist spent an entire turn `cd`-ing around an unrelated repo looking
   for `sweave-engine/`. Precedence is now: explicit request → parent's project
   → active project (the last only for a genuinely top-level submit). This
   violated a ruling already written down in `job_runner.py`: *"the factory MUST
   resolve against the delegation's own project, never the UI-focused active
   project (task scope, not focus scope)"* — check that comment before adding
   another `active_project_name()` fallback. The in-process child submit
   (`ChatLoop._backstop_uncovered_reviews`) already inherited from its target, so
   the HTTP route was the lone outlier. Same family as the 2026-09-27
   specialist-session leak: a runtime fact landing on the wrong owner.
   Pinned by `tests/test_defer_project_inheritance.py` (4 tests, incl. the two
   controls that keep the active-project fallback for top-level submits and an
   explicit pin winning).

7. **`manifest` is the specialist's report; the delegator's reason is
   `reason` (v17, 2026-11-29).** Until v17 every defer path wrote
   `manifest = {intent: <defer reason>, source: ...}`, while the type
   said "specialist self-report". The review request then copied
   `manifest.intent` as `manifest_summary`, and the reviewer brief and
   the UI showed the delegator's reason as the task's summary. Dogfood
   run 2's reviewer had to dump `delegations.json` to find the real
   task. Write a delegator's text to `reason` (submit `reason=`, route
   body `reason`, engine and MCP send `reason`); never to `manifest`.
   The migration recognises old delegator manifests by
   `DELEGATOR_MANIFEST_SOURCES`.

   Companion: **an in-place delegation's review needs `base_commit`.**
   Without it the in-tree bundle diffs against HEAD, so work the
   specialist committed shows as no diff at all. `base_commit` has one
   writer, `JobRunner._record_base_commit`, at tree resolution, and it
   is kept across retries.

## Lifecycle & engine contracts


1. **Chat-loop auto-done is the chat path's job, not JobRunner's** (M1.7 step 3).
   `JobRunner._run` sets `final_status = "review"` on success for implementation
   delegations (M1.4+M1.5 ruling). ChatLoop overrides the chat delegation to `"done"`
   after the final reply — the chat path is the only place that knows it should be
   `done`. Implementation children of a chat turn still stop at `review`
   independently. Any new orchestrator surface (e.g. a `/investigate` API) keeps the
   same split: the surface that owns the lifecycle owns the auto-done.
2. **The runtime transcript composer is the runtime's view, not the engine's**
   (M1.7 step 4). The composed prompt is what the LLM sees from the runtime; the
   engine (opencode today) carries its own session memory on top. The sweave-internal
   engine (side-project, future) is where the runtime fully owns the transcript.
   When adding a new engine, decide: external (composed + engine view) or internal
   (composed only).
3. **Three timers bound a turn — know which one you are changing**
   (incident 2026-09-11: a 17-min silent turn died on httpx's 1000s
   client timeout with a bare ReadTimeout; neither Sweave timer
   fired). Fuse (`_bounded_turn` deadline, 4h default since
   supervisor P3 — pulses govern, the fuse bounds uncertain
   silence); stall watchdog (`_send_message`,
   300s) bounds wire silence incl. header wait; httpx (1000s) bounds
   the socket. Invariant to preserve: a *silent* turn must die on
   the stall bound with a truthful message, never ride out to
   httpx. After changing any of the three values, re-check the
   ordering (stall < httpx < total keeps each failure attributed
   to the right layer).
4. **Escalation records are single-slot per delegation — concurrent
   creators must claim atomically** (incident 2026-09-11: the
   in-band bridge and the stall branch both called `create()`
   unconditionally, and `create()` overwrites — the second finder
   destroyed the first's live record or its recorded answer).
   Same-ask races go through `EscalationStore.create_or_reuse` with
   the ask's request id; exactly one finder owns the reply POST
   (the other waits + recovers). Never add a third `create()`
   caller on the permission path without the reuse key.
5. **Two waits, one rule — never let the settled-sets drift again**
   (M2.1, the `job_runner.py:898` mismatch: `ChatLoop.
   _wait_for_children` settled on done/failed/review while
   `JobRunner._wait_for_children` settled only on done/failed, so a
   child sitting in `review` wedged its parent until
   `turn_timeout`). Both waits now share `JOIN_SETTLED_STATUSES` +
   `in_join_set` / `is_join_settled` (`runtime/delegation_store.
   py`) — the wait-set flag (`blocking`) scopes the JOIN set and
   `review` is join-terminal in both. Any future change to what
   counts as "settled" goes in the shared helpers, never in one
   call site.
6. **`git diff <base>` never shows untracked files — a review built
   on it alone reads as "nothing to review" for exactly the
   delegations that created new files** (review Phase 1: the
   truncation probe caught an empty bundle on a new-file-only
   change). The bundle builder appends `??` entries as marked
   `/dev/null`-vs-file sections (binary → one-line note, never
   content; per-file 32KB cap, global 256KB cap). Staged-but-
   uncommitted tracked content DOES show (worktree vs base) —
   only fully untracked paths are invisible. Any future diff
   surface must cover the untracked set, not just the diff.
7. **Store-boundary side effects bypass router guards — the
   endpoint tests can't see it** (review Phase 1: `EscalationStore.
   answer/skip/force_timeout` clear `needs_attention` through the
   injected flagger, and the production flagger cleared blindly —
   wiping the flag on a review-owed delegation before the
   router's review-aware loop ran, which breaks early without
   restoring it; the endpoint tests pass because their store
   wires no flagger). The production rule is now one function
   (`make_attention_flagger` + `_review_owes_promotion` in
   `web/routers/delegations.py`) shared by the flagger and the
   router loops, pinned by `tests/test_review_trigger.py` (real
   factory + real `answer/skip/force_timeout`). When adding a new
   clear site, route it through the same rule — and wire the
   flagger in the test state, or the test proves nothing.
8. **Native git inspection is argv-exec with a verb allowlist,
   never a shell string** (2026-09-15, `docs/GIT_READ_TOOL_PLAN.md`).
   `runGit` spawns `git [verb, ...args]` — no shell means `git log;
   rm -rf` can't ride the call. Verbs are allowlisted (log/show/
   status/diff/branch/ls-files/rev-parse) and args go through a
   structural flag gate: bare `-` args are DENIED unless they ride
   `GIT_FLAG_ALLOW` (`--stat/--oneline/-n/--name-only/--porcelain`)
   or the fused `(-n<N>|--<flag>=<value>)` shape; `--upload-pack/
   --exec/-c/--config` are denied even fused. Both rejections happen
   BEFORE spawn (`rejected: ...` typed errors — doom-guard pattern,
   the model self-corrects; never a permission ask). `log` pages
   `-n 20 --oneline` by default, explicit args win (read→2000
   doctrine). Adding a verb is a user ruling, never a model ask
   (plan §0.3).

9. **The engine `bash` tool names its shell per-boot — models
   cannot guess it** (incident b8544168fa59: 12 min of Unix pipes
   on Windows CMD, 24 failures, then a streak trip — the model was
   never told). `detectUnixShell` prefers explicit Git locations
   (PATH order grabs WSL/Store stubs — verified) with a
   `SWEAVE_BASH_PATH` override; the dynamic `bashDescription()`
   is the model's only shell contract (charters stay static).
   When the shell changes, update the description builder, never
   per-call prompts — and re-run the slow-burst pin
   (`test_slow_streak_survives_burst_rule`, ~122s by construction).

10. **The specialist transcript is a JOIN of two sources — never
    one** (2026-09-16, view step 2a). The engine sidecar journal
    (`~/.sweave/engine/sessions/<id>.json` — sharded per session
    since the 2026-09-20 surgery, single-file `sessions.json`
    before that) holds prompt + text + tool
   calls, but NOT reasoning or tokens; the delegation trace holds
   reasoning chunks (`reasoning`, per turn delimited by
   `engine_user_message`) + `tokens_used`. Both degrade
   independently: a trace-less block still projects (empty
   reasoning/tokens), a journal-less delegation projects NO key
   content (opencode turns, pre-change records). Adding a new
   block field means deciding which source owns it — never a
   second write of the same data (sizes bound growth: prompt/
   text/result 20K, reasoning 8K, preview 200).
11. **Trace prompt capture is sizes + bounded preview, never full
   text** (2026-09-16, view step 2b). Long-turn prompts re-
   represented verbatim in the trace would re-bill every
   remaining iteration sized like the exec-tool bloat class
   (the 32K cap lesson). `wire_prompt` carries sizes (preamble/
   task/total/render) + a 200-char preview; the FULL task text
   already rides `prompt_sent` (the record-side capture
   predating this), so there is exactly one full copy per turn.
12. **An unknown wire part is a ROW, never a crash** (2026-09-16,
   view step 2c). Both stream readers' type switches must end
   in an else that traces `unknown_part {type, raw}` once per
   type per turn — a version bump that renames parts degrades
   to unknown rows and the turn still completes. A silently-
   ignored fall-through is the drift failure mode: nothing in
   the trace, nothing in the UI, code assumes nothing changed.

13. **Never hold one socket open for a human-timescale wait**
    (incident 2026-09-16: the engine permission wait held
    `POST /api/engine/permission` open; Node's ~300s fetch idle
    timeout killed it at ~307s as `provider_error: fetch failed`
    while the server kept waiting — the user's later answer
    landed nowhere). Waits resolve by create-and-poll: the POST
    creates (or reuses) the escalation and returns it at once
    (`{"wait": false}`), the answer arrives via `GET`
    polling — the same shape as `ask_human`'s `waitEscalation`.
    Any new blocking wait goes through the poll shape; a
    held-open socket is a 5-minute time bomb with a misleading
    error label (the failure reads as provider trouble, never
    as what it is: an unanswered question outliving the socket).

14. **Cancel reads the STORE mid-run — settle-time writes come
    too late** (incident 2026-09-17: `engine_session_id` rode
    only the settle write, so Stop found `None`, the abort never
    fired, and the specialist committed 3 min after the user
    stopped it). Anything cancel needs (session ids, abort
    handles) persists at BIND time via the `on_session_bound`
    hook — both harnesses plus the chat path; the settle write
    stays as fallback/forensics. Pin the mid-run record in
    tests, not just the settled one (`test_stop_session_bind.py`:
    the hooked id must be on the store row while the turn runs).

15. **A turn that dies mid-tool-loop poisons its session for every
    later turn — sanitize at read time** (incident 2026-09-19:
    two fix-round delegations failed loud with
    `engine_failed_before_work: provider_error: provider 400` on
    BOTH flavors; the 200-char trace cut read as a model outage
    ("[inval..."), while the journal held the truth: responses
    "No tool output found for function call ...", chat
    "assistant message with 'tool_calls' must be followed by tool
    messages..."). The assistant entry is appended BEFORE tools
    execute, so an abort/timeout/crash between the two leaves an
    unanswered call in the journal — and sessions resume across
    delegations, so every later turn replays the poison and 400s
    before any work (live scan: 17/358 journals, zero orphans).
    `sanitizeHistory()` (`sweave-engine/src/sessions.js`) keeps
    only calls with a matching tool output, applied in BOTH
    history mappers (loop.js chat + responses.js) — the single
    choke point covering loop and single-shot paths. Write-time
    repair is deliberately absent: crash poison can never be
    fixed at write time (the process is gone). Pinned by
    `tests/test_engine_history_hygiene.py` (pre-seeded poisoned
    journal, real sidecar, both flavors serve + answered pairs
    preserved; fails on the pre-fix mappers). Companion fix the
    same night: the `engine_failed_before_work` cut is 200→500
    chars so the upstream reason survives into traces.

16. **A wrong path is a tool error, never a turn kill**
    (incident 2026-09-19 follow-up: using a directory as a file
    killed the whole turn instead of failing the call). fs throws
    past the narrow pre-checks (`writeFile` EISDIR on a directory,
    TOCTOU deletes, EACCES) escaped `executeTool` as rejections,
    and loop.js treats a rejected tool as turn-fatal — which ALSO
    minted the item-15 poison (unanswered assistant call in the
    journal). `fsFail()` (`sweave-engine/src/tools.js`) maps errno
    to typed failures (EISDIR/EACCES/EPERM/ENOENT/ENOSPC/
    ENAMETOOLONG + raw first line) at every fallible fs site, and
    `executeTool` has a totality guard: nothing escapes as a
    rejection except abort control signals (the turn-stop race
    owns them). Pinned by `tests/test_engine_tool_failure.py`
    (failing call + text follow-up per test: write/edit on a
    directory, read-missing, bash non-zero — turn succeeds past
    each; write/edit fail pre-fix).

17. **Hygiene sweep 2026-09-20 (user asked for an issue-prediction
    pass; three audit tracks, "fix them all" ruling — 8 commits).**
    Turn-fatal throws: permission-create failure now fails closed
    as a typed deny (`loop.js` resolveAsk), sweave-tool catches
    rethrow abort (turn-would-not-stop), `executeTool` totality
    extends to non-array `tool_calls`/`cwd` validation/runGit
    60s+no-stdin/no-prompt/1MB-cap/todo-persist/duplicate-id
    rewrite; retry splits 400s (transient-text retries,
    deterministic fails fast) + 408. Harness truthfulness:
    opencode streams carry turn_timeout+30 (the 1000s default beat
    the 4h fuse), 400/409/after-work cuts all 500, SSE non-dict
    skipped, protocol drift logs distinctly. Escalation slot: one
    record per delegation — bridge refuses occupied slots and never
    POSTs changed-hands ones, wait retries store errors ~60s then
    fails closed as store_error, filers return False on any pending
    record, late answers carry resolved flags. History: 400-msg /
    500K-char pre-flight ceiling (prompt-inclusive, both flavors
    wire identically), atomic journal writes, corrupt-entry drop at
    load, `session_fresh` on done → `session_recreated_after_
    journal_loss` trace. Consumers: transcript joins by
    user_message_id (positional only for id-less traces) +
    result_missing flag, native cost 0→null (was certified-Free),
    frozen tool rows read aborted on terminal delegations,
    child_wait_timeout trace + PARTIAL synthesis section,
    round-0 partials persist before error bubbles, parent gate
    honors delegation budget, escalation reads retry boundedly
    with store-unreadable attribution, all four bind sites trace
    session_bind_failed, opencode splitter resyncs + carry
    feedback + EOF counting. Tests: hygiene/history/slot/retry/
    opencode-splitter/b6 suites (every behavior fail-first pinned
    except the opencode-timeout thread-through, which mirrors the
    proven engine pattern). Deliberately NOT changed: model
    `variant` stays ignored-but-visible (in model_used), full
    fail-open holds on broken stores (bounded fuse wins, loudly
    attributed instead), multi-slot escalations (schema change —
    guards fail fast instead).

18. **Retrospective review 2026-09-20 (two-reader pass over the
    hygiene sweep, "fix them all" follow-up — commit `bb62f8d`).**
    Caught 11 real flaws the sweep itself introduced: the ceiling
    severed validated pairs (order MUST be cap-then-sanitize, plus
    an orphan-tool second pass — verified live with a straddling
    repro); the todo-saveSession wire was cut inside executeTool
    (false commit claim); missing call ids diverged assistant vs
    tool records; the 400 retry over-matched bare digits; an
    uncoded abort hid in waitEscalation; round-0 partials duplicated
    onto the error bubble (clear buffers like the children path);
    the slot guard wedged on ID-less legacy occupants (now
    kind-scoped: non-permission kinds always refuse, ID-less
    permission corpses are reclaimable); the bridge wait is
    elapsed-bounded (5s, flapping can't reset it); transcript joins
    per-turn with unconditional marker anchoring; opencode counts
    corrupt pieces immediately (balanced pieces never complete).
    Review discipline that paid: fail-first repros for every fix,
    and reading the diff against the commit claims (one claim was
    false).

19. **Agent parity 2026-09-19 (sweave-engine up to par with
    traditional agents — 5 commits).** Unknown-tool rejections name
    the offered set; grep gains `literal:true`; doom_loop names the
    stuck call with concrete outs; handoffs carry `lastError`
    (500ch); the ceiling note counts turns. The first message
    (charter+task anchor) is pinned outside the cap — dropping
    oldest resumes at index 1. Bash heredocs (`<<EOF` shapes) are
    rejected with a write-tool pointer (herestrings/shifts pass;
    pure predicate, node-level matrix test). Thinking persists on
    journal assistant entries (8K cap, counted by the ceiling) and
    replays as native Responses `reasoning` items; rejecting
    gateways get one strip-and-retry fallback, chat flavor persists
    without replay (no standard field — strict gateways 400 unknown
    keys). Deliberately deferred: reasoning-effort `variant`
    (provider semantics need a ruling).

20. **Reasoning effort that was silently dropped now rides
    (2026-09-19 night, user ruling: fix it, don't visibility-coat
    it).** `reasoningEffortFor` maps `none` (drops the request) and
    every other value verbatim (provider-owned vocabulary); chat
    sends `reasoning_effort`, responses sends `reasoning.effort`;
    any 400 naming reasoning/effort triggers one strip-and-retry
    fallback PER TRANSPORT (loop chat, loop responses, single-shot
    chat — the single-shot branch duplicates the shape deliberately,
    per its no-restructure rule); `validateRun` rejects non-string
    variants. Caution that survived review: never normalize the
    value (gateways are case-sensitive to their own presets).

21. **Engine sessions hygiene 2026-09-20 (journal surgery +
    tool-truth charters — user asked for a sessions sanity pass,
    "run the whole thing" ruling).** Audit base: live journal, 358
    sessions / 5,182 tool calls (bash 48%, read 28%, glob 2%).
    (a) Charters advertised tools the engine never offers
    (route_task/worktree/memory/hindsight on the orchestrator,
    hindsight_* on specialists) — the orchestrator prompt now
    carries a rendered per-turn `{{tools}}` truth line (engine
    renders per new session in SpecialistRuntime, opencode renders
    at agent-map build in mcp_config; opencode-only tools labeled
    as such, never removed — the seed is shared). The
    `caller_delegation_id` charter paragraph + all three sweave.js
    error strings now say identity is injected (the old text
    ordered the model to do the impossible); ask_human schema no
    longer demands a dummy `question` for batch calls. The MCP
    server is deliberately untouched (its tests pin
    caller_delegation_id as required — correctly, that path has
    no metadata channel). (b) Read lines are N:-numbered (16%
    edit-miss rate; numbers are reference-only, the edit
    description says so); git rejections name the allowed
    verbs/flags and an omitted verb defaults to status; glob
    always recurses (`src/*.ts` matched nothing before), gains
    `literal`, and teaches scoping in its description; cmd.exe
    Unix-ism failures get a read/grep pointer (89 hits, all
    09-14/09-15 — the grounding worked, zero since); write
    rejects missing content instead of creating empty files.
    (c) Journal surgery: one file per session
    (`sessions/<id>.json`), lazy boot index, 250ms debounced
    appends, immediate ensure, sync flush on every turn end
    (catches reordered append-then-finish). `save()` keeps the
    FULL-checkpoint contract: direct mutations (todoWrite's
    `s.todos =`, the revert pointer) bypass append's dirty mark,
    so dirty-only would silently drop them. Legacy single-file
    imports once (state-carrying only — 116 zero-msg dead entries
    stayed behind) and renames to `.migrated`; boot GC drops
    state-less empties (todos/revert survive); serve.js ensures
    AFTER validation so failed turns mint nothing.
    transcript_view.py reads shard-first, legacy second. Flake
    record: go/zen provider files fail in-group on clean HEAD too
    (stub 501s — group interference, each passes solo);
    test_tool_lifecycle_2c flakes under parallel-test CPU load
    (passes repeated file-runs); both pre-existing, neither mine.

22. **Versions identify, contracts gate — never hand-type a version
    twice** (versioning ruling 2026-09-20). The three part files
    (`pyproject.toml`, both `package.json`) are written ONLY by
    `scripts/bump_versions.py` and read ONLY by `sweave/version.py`
    (single reader behind the endpoint + CLI). Adding a fourth
    versioned thing means adding it to the matrix fn + a pin test,
    never a second writer. Level judgment stays human (patch =
    fixes, minor = milestone/format/behavior, major = 1.0
    reserved) — the script automates mechanics (compute, write,
    tag), never the level call. Protocol/schema bumps stay
    user-locked outside the script entirely (it has no code path
    for them). Tag shape `<part>-vX.Y.Z` is pinned by a tmp-repo
    test, not by convention-doc.

23. **A missing local binary is a skipped layer, never a dead sync**
    (2026-09-20: the Models sync button 500'd — opencode gone from
    the box, `sync_registry` raised before any work, and the UI
    showed axios's bare status text). models.dev is the canonical
    source (the serve overlay only appends local-only rows), so an
    absent binary skips the overlay with `source` naming the shape
    + `overlay_skipped: true`; both layers missing still fails loud
    via the non-empty guard (never an empty write). UI catch blocks
    prefer the server `detail` over `(err as Error).message`
    (axios names only the status). Pinned by
    `tests/test_models_sync_overlay.py` + `ModelsSync.test.tsx`.

    **Listed is not available** (2026-11-06: 97 deprecated and 23 non-chat
    rows stayed listed while the sync toast said `−0`). `exclusion_reason`
    keeps them out of `models.yaml`. Anything that adds rows must respect it:
    the serve overlay appends whatever upstream did not list, so a filter on
    the base alone lets excluded rows straight back in
    (`_serve_rows_allowed`). The sidecar keeps them so past turns stay priced.
    Pinned by `tests/test_models_sync_exclusions.py`.

    **An outage is not a removal.** When models.dev is unreachable, sync keeps
    every existing row and the serve only adds (`merge_serve_fallback`). Serve
    entries carry no `type`, so a model the old sidecar knows but the registry
    doesn't list was left out on purpose and stays out. The old sidecar wins
    over serve metadata because it holds upstream's rates. With no serve either,
    sync still refuses to report success.
24. **Search path authorization is separate from tool authorization** (2026-09-24). `grep`/`glob` evaluate the tool key against the pattern, then the resolved `path` against `external_directory`; a primary `ask` can be followed by a second external ask. The worker receives only the resulting outside authorization and restricts followed symlinks to the authorized target boundary. Do not pass a blanket `allowOutside` through a new caller without that boundary, or a symlink can escape an approved directory. Hard exclusions are checked against the resolved real path, not only the display alias. Match counts continue past the 500-row presentation cap; never derive them from formatted output.
25. **A specialist's durable context belongs to the chat Session, not to
    the Specialist record** (incident 2026-09-27, delegation
    `79031df02e7b`). The name `software-engineer` resolved to the
    `scope="global"` record in `~/.sweave/agents.yaml`, which carried
    `session_id: eng_be1457465ace` — an engine session minted on
    2026-09-14 for the **Sweave** project. A task in project **TP**
    resumed it, so the worker ran with 1040 messages of this repo's
    transcript AND that session's 2026-09-14 charter ("isolated git
    worktree: `C:\Users\user\sweave`") while `worktree_path` pointed at
    an unrelated Node course project. Two shapes, both wrong, and which
    one you got was an accident of whether a record had been
    persisted: a persisted record = ONE conversation reused across
    every project forever; a seed view = a brand-new conversation per
    delegation (no memory at all — 10 `reviewer-specialist` delegations
    produced 10 sessions). `fresh=True` was the designed clean slate
    and **no caller ever passed it**, so nothing chose a unit.
    Fixed: the binding is `Session.specialist_sessions[name]`, the same
    owner and seam as `Session.orchestrator_session_id`, resolved from
    the deferral chain's ROOT (`chain_root_id`, pinned at every depth —
    at depth 2 it differs from `parent_task_id`, so "the parent task"
    is the wrong anchor). `Specialist.session_id` is deleted;
    `Specialist.scope` answers only "which config wins". **No owner ⇒
    no resume** — a fresh conversation is always safe, a wrong resume
    is not. Pinned by `tests/test_specialist_session_binding.py`.
    Corollary for `update()`: it routes on `rec.scope`, never on the
    caller's `project_dir` — a `scope="global"` record written back
    during a project dispatch used to materialise a shadow copy in that
    project's `agents.json`, so the project read a duplicate of the
    global config while every other project read the original (this is
    how the stale id reached `sweave/.sweave/agents.json` at all).
26. **Reading a stored session id never re-binds its owner.** The
    2026-09-27 fix made resume safe by construction, but the
    charter rule is what makes it *correct*: `resume ⇒ no charter
    re-send` (`specialist_runtime.py`), because a rendered charter bakes
    in `{{worktree_path}}` and a per-turn `{{tools}}` line. That is only
    sound while a resumed id cannot name a different project. If anyone
    reintroduces a cross-project id source, that rule silently becomes
    amnesia-with-a-wrong-worktree — restore the charter on resume, or
    invalidate the id, not just the resume check.

- **A store a test injects may be unwired in production (2026-11-23).** The
  runner's soft holds read `JobRunner._soft_store()` =
  `specialist_runtime.escalation_store`. Every unit test set it on its double, but
  `server.lifespan` handed the escalation store to the chat loop only, so from M1.12
  until `HARNESS_HARDENING_PLAN` A3 the ceiling keep/stop, pulsed re-run, soft limit
  and stall/permission bridge all took their "no store" bypass live (a specialist
  died at 300 steps with no question). When a feature reads an optional collaborator
  through `getattr(..., None)` and degrades silently, pin the production wiring with
  a real-lifespan test (`tests/test_soft_store_wiring.py`), not only the behaviour
  with a double.
- **Engine session saves are per-session and async (2026-11-22).** `SessionStore`
  (`sweave-engine/src/sessions.js`) is the one writer of shards; a caller names the
  session it changed: `flush(id)` at turn end, `save(id)` after a direct mutation
  (todos, the revert pointer). Never call `save()` with no id on a per-turn path: it
  is the old full synchronous checkpoint, writes every loaded session, and froze all
  50 sessions for 4.5 s in `sweave-engine/bench/load.mjs`. A shard can land a few ms
  after the turn's `done` event; readers that need it on disk (tests) `await
  store.idle()`. Re-run the bench (`node bench/load.mjs --scenario a`) after touching
  the store or the turn loop.
- **Engine SSE merges token deltas; provider calls use `providerFetch` (2026-11-22).**
  `sweave-engine/src/sse.js` merges consecutive `token` (or `reasoning`) deltas arriving
  within 30 ms into one frame, so a stub that sends deltas back to back yields ONE event:
  a test about incremental streaming spaces its chunks wider than 30 ms
  (`STUB["chunk_gap"]` in `tests/test_engine_chat.py`). Provider HTTP goes through
  `src/http-client.js` (node:http), not `fetch`; it keeps fetch's error shapes
  ("fetch failed" / "terminated" / abort reason) that `retry.js` matches on. With a proxy
  variable set it falls back to `fetch` - that is also how the bench A/B's the two.
- **Two Claude routes, two body spellings (2026-11-29).** `opencode/claude-*` goes
  through the Zen gateway and `anthropic/claude-*` straight to `api.anthropic.com`.
  `thinkingFor` (messages.js) decides thinking once; `apiThinking` respells it for
  the direct API only (`output_config.effort`, `budget_tokens`), keyed on the
  provider's `anthropicApi` flag, which is not the same as `anthropicAuth` (tinker
  shares the headers, not the body). The transport DROPS thinking blocks from
  replayed history (no stored signatures). Live 2026-11-29 (Opus 5.5 `+high`, a
  thinking block before a tool call): step 2 without it was accepted and answered
  correctly. Anthropic's docs still warn that stripping them "can trigger
  ordering/signature 400s", so if a long loop 400s or degrades, persist the blocks
  with their signatures in the journal and replay them unchanged.
- **Anthropic prompt caching is opt-in, and its counts are exclusive (2026-11-29).**
  The direct API caches only when the request says so: `anthropicApi` requests carry
  top-level `cache_control: {type: "ephemeral"}` (automatic caching; the agent
  prompt rides the first user message, so the whole prefix qualifies once past the
  model's minimum). Anthropic's `input_tokens` EXCLUDES cached spans
  (`cache_read_input_tokens`, `cache_creation_input_tokens`); messages.js folds them
  into `prompt_tokens` (chat semantics) and reports them as
  `prompt_tokens_details.cached_tokens` / `cache_write_tokens`. Reading
  `input_tokens` alone undercounts the context by ~99% on a cached step (live: 2
  of 11,583).


## Paths & config

1. The M1.prep-era `agents.yaml` was **CWD-relative** (`Path("agents.yaml")`) — M1.2
   anchored it to **`Path.home() / ".sweave" / "agents.yaml"`** (via
   `AppState._anchored_agents_path`). Code that wants the file reads
    `state.dynamic_agents_path` (which carries the anchored path), never a fresh
    `Path("agents.yaml")` from CWD.

2. **`routing.turn_timeout_s` (2026-09-10) is read at THREE sites — keep them in
   sync**: `JobRunner.turn_timeout` (set in `web/server.py` lifespan from
   `get_routing().turn_timeout_s`), the `ChatLoop.turn_timeout` (constructed from
   `state.job_runner.turn_timeout`), and the ConfigManager reload callback
   `_apply_turn_timeout` (pushes new values into BOTH at runtime). After adding
   a new turn-bounded surface, register it in the reload callback or it keeps
   the boot-time value forever. The reload callback only fires on
   **config.yaml** edits (the `ConfigReloader` watches `config_path.name`);
   a rules.yaml-only edit does NOT trigger reload — restart (or touch
   config.yaml) after editing rules.yaml. The default lives in two places
    intentionally: `RoutingConfig.turn_timeout_s` (14400.0, authoritative,
    validated 0 < v <= 14400) and `JobRunner.DEFAULT_TURN_TIMEOUT` (4*3600,
    the un-configured fallback — test
    `test_turn_timeout_config_field_default_and_bounds` pins both). Since
    supervisor P3 the value is a runaway fuse (pulses govern); tune
    per-project via the routing overlay for patient work, not the
    global default.
   failure string stays `turn_timeout_exceeded_{timeout}s` so the UI
   failure-taxonomy can parse the `turn_timeout_exceeded_<N>s` substring with
   whatever value is configured.

3. **Generated artifact + user state in one file = three-writer
   clobber** (fast-track 2026-09-11: models.yaml carried the
   hand-set `default` AND the generated providers, written by
   `set_default_model`, `sync_registry`, and any stale reader —
   the stray `default: opencode/muse-spark-...` was the live
   exhibit). Rule: generators write providers-only; user
   selections live in config.yaml (`models.default`,
   config > customs > legacy precedence). If you add a new
   generated file, decide on day one which writer owns every key.
   Related: `SweaveConfig.to_yaml` dumps the MERGED config
   (providers + routing included) — never use it to persist one
   key or the registry pollutes config.yaml; the surgical
   `_set_models_default_line` + `atomic_write_text_sync` path is
   the precedent for single-key config writes.

4. **Never splice `yaml.safe_dump(scalar)` into a larger document**
   (2026-09-11: broke config.yaml mid-suite). PyYAML appends a
   `...` document-end marker to a bare scalar
   (`"<v>\n...\n"`) that `.strip()` does NOT remove — the splice
   inserted a stray `...` line and every load 500'd with
   `ParserError: expected '<document start>'`. Allowlist-match
   plain-safe values and emit them verbatim; dump-and-take-
   first-line only as a fallback.

5. **config.yaml / models.yaml / models.meta.json are LIVE user
   state — untracked, never stash, checkout, or restore them**
   (user ruling: working artifacts, not repo work —
   `config.example.yaml` is the tracked template; the registry is
   regenerated via `sweave models sync`). History: 2026-09-13, a
   `git stash` + `pop` round-trip collided with live edits and a
   `checkout -- config.yaml` destroyed the live default; recovery
   was byte-compare against a TEMP backup. Untracking removes the
   git half of the hazard; the test half is closed separately —
   no test may load the repo CWD (bare `ConfigManager()` rewrote
   the live file via load-time legacy adoption; use the
   `repo_config_pair` helper in `tests/conftest.py`, which copies
   or plants a synthetic seed). Rules: treat these files as
   read-only; verify with byte hashes, never `git status` alone;
   conflicting content always resolves in favor of the live file,
   never HEAD.

6. **Task worktrees: base, git dir, and lifecycle.** The effective
   base is the project override when absolute, anchored at the
   project dir when relative, else `{project}/.worktrees` — always
   resolved absolute. The git dir is ALWAYS the project dir
   (`WorktreeManager(base, git_dir=project)`), because
   `create_worktree` inherits the process CWD otherwise and a
   multi-project server would plant trees in the wrong repo.
    Creation failure fails the delegation loud (non-git projects
    must init — no silent in-tree fallback). Removal centralizes in
    `JobRunner._transition` on done/failed (normal, timeout, cancel)
    plus the promote endpoint; settle commits stray WIP first
    (`commit_wip`, step 4 2026-09-15 — plain `remove` refuses dirty
    trees, the `a5884977` leak; the kept branch preserves the work;
    never force-remove uncommitted work); crash-recovery
    (`recover_interrupted`, boot sweep) does NOT remove — trees
    orphaned by a crash need manual `git worktree prune` + dir
    removal (a sweep is future work). Tests driving `_run` inject
    the conftest fake lifecycle (`fake_worktree_manager_factory`,
    now with `async_commit_wip`); the real-git proofs (clean +
    dirty settle) live in `test_task_worktrees.py`.

7. **Agent scratch goes to the OS temp dir, never repo root**
    (2026-09-15: `test_out*.txt`, `test_full.txt`, `theme_fail.txt`
    vitest logs in repo root — several written from INSIDE a
    worktree, so the habit travels with the agent, not the cwd).
    Cause: engine `bash` head-truncation taught models to redirect
    output to files (fixed by tail-cut + paged `read`, step 2).
    Rule: throwaway runner output + ad-hoc scripts belong in the OS
    temp dir; the observed shapes are gitignored (see the Agent
    scratch block in `.gitignore`); seeds carry the discipline line
    and the reviewer audits strays as a non-blocking finding.

8. **A seed YAML that doesn't parse is silently skipped — live
    charters fossilize** (2026-09-15: `orchestrator/config.yaml`
    had col-0 list items inside the prompt block scalar, breaking
    the mapping; the loader logged a warning and skipped the file,
    so no auto-seed was possible and live orchestrator charters
    were fossilized/empty while the file *looked* fine). Rule: any
    seed edit must re-run the loader (`test_seed_agents.py` — the
    4-role test is the tripwire; it was red on HEAD the whole
    time, proving the break). Suspect this first when a charter
    change has no effect.

## sweave-web UI

1. **React StrictMode + WS connections in dev** (R4 step 1). The WSProvider
   (`sweave-web/src/context/WSProvider.tsx`) holds the WebSocket in a ref + opens it
   from a `useEffect` that returns a cleanup. StrictMode double-invokes the effect in
   dev; the cleanup re-runs, the connect re-runs, the new socket replaces the old.
   The provider is idempotent: a single ref holds the connection; the cleanup only
   closes when the provider actually unmounts. Any new global-side-effect provider
   (EventSource, long-poll) follows the same pattern: ref + idempotent connect +
    cleanup that closes on real unmount, not on StrictMode's double-invoke.

2. **Pulling agent-elements via shadcn CLI hits the npm 12 `--allow-scripts` gate**
   (R4.2/R4.3, 2026-09-08). `npx shadcn@latest add https://agent-elements.21st.dev/r/<name>.json`
   runs `npm install <deps>` and **fails with `EALLOWSCRIPTS`** because the CLI passes
   `--allow-scripts`, which npm 12 forbids for project installs ("add the entries to the
   `allowScripts` field in package.json, or to .npmrc, instead"). The global `~/.npmrc`
   `allow-scripts=opencode-ai` is also in force. Working recipe:
   - Add an `"allowScripts"` **array** to `sweave-web/package.json` listing the pulled
     deps' runtime deps that run install scripts (e.g. `ai`, `@tabler/icons-react`,
     `@pierre/diffs`, `shiki`, `@shikijs/*`, `diff`, `esbuild`, `hast-util-to-html`,
     `@pierre/theme`, `@pierre/theming`, `lru_map`). `esbuild`'s postinstall is the one
     that actually fires.
   - Use **`npx shadcn@4.20.0`** (not `@latest`): 4.20.0 doesn't pass `--allow-scripts`,
     so it relies on the package.json `allowScripts` field and succeeds. `@latest` hard-fails.
   - Known-good slugs: `bash-tool`, `text-shimmer`, `input-bar`, `edit-tool`. `tool-card`,
     `tool-ui`, `agent-thought` return 404 (not valid registry names).
   - The CLI's `.npmrc allow-scripts=*` is ignored for project installs in npm 12; only
     the package.json field works. Don't waste time on a project `.npmrc`.
    - After the pull, check `src/components/agent-elements/agent-ui.css`:
      pre-2026-09-09 it needed a `[data-theme="dark"]` selector next to
      `.dark` (the CLI re-import drops it). Post-2026-09-09 the file no
      longer carries per-theme color blocks at all — its `--an-*`
      variables bridge to the theme tokens (`var(--color-*)`), and the
      runtime toggles `.dark` for every dark-mode preset — so there is
      nothing to re-apply; just don't reintroduce hardcoded per-theme
      blocks. `edit-tool` already ships its own `[data-theme="dark"]`
      rules, so only the BashTool token block needs the patch.

3. **The global `*:focus-visible` outline beats Tailwind's
   `focus:outline-none` on text fields** (2026-09-09). The rule in
   `src/styles/animations.css` is unlayered, and unlayered author CSS
   beats Tailwind v4's layered utilities regardless of specificity —
   so the chat textarea rendered a 2px outline *inside* the composer
   box despite `focus:outline-none`. Text-entry elements
   (`textarea/input/select/[contenteditable]`) are now explicitly
   opted out in the same file and carry their own affordance (the
   composer box glows via `focus-within:`). Same trap as the deleted
   universal margin/padding reset — keep global element rules out of
   unlayered CSS unless they are meant to beat every utility.

4. **`needs_attention` means "answer OR promote" — gate Answer buttons
    on a pending escalation** (2026-09-12). Review entry sets the flag
    with NO escalation record, so `AnswerInline` (`LiveTree.tsx`) used
    to render a dead Answer button next to Mark done on every review
    row (click → `POST …/answer` → 404). The button now GETs the
    escalation first and renders only for `status === "pending"`
    (resolved-but-unpromoted also hides: the remaining action is
    promotion), refetching on `specialist.escalated/resolved` for
    late-arriving permission asks. Rule: any new attention affordance
   must verify its backing record exists; never render from the flag
   alone.

5. **No-FOUC inline theme script: regenerate after touching tokens.ts /
   fontScale.ts, and NEVER put a literal closing script tag inside it**
   (2026-09-13). `sweave-web/index.html` embeds a generated pre-paint
   script (preset table + font-scale map) between the
   `SWEAVE-THEME-INLINE` markers — source of truth stays in
   `src/lib/theme/tokens.ts` / `fontScale.ts`. After any change there,
   run `cd sweave-web && node scripts/gen-theme-inline.mjs` (uses the
   repo's own tsc; needs `npm install` done once). `inline.test.ts`
   pins the embedded table against the live modules, so drift fails
   the gate. Trap seen live: the generator's own code comment
   contained the literal sequence that closes a script element — the
   parser ended the element early and dumped the remaining JS as
   visible page text starting mid-comment. The generator now fails
    loudly if the body contains that sequence, and the pin test asserts
    the same; write "closing script tag", never the literal, in or near
    the template.

6. **Radix Tabs activate on focus — `fireEvent.click` alone never
    switches tabs in jsdom** (2026-09-14). The Radix trigger activates
    on focus (automatic mode) and `fireEvent.click` dispatches mouse
    events without focusing, so the panel never mounts and the test
    fails on a missing testid — looking exactly like the component
    didn't render. Recipe (see `SettingsAppearance.test.tsx`
    `activateTab`): `el.focus(); fireEvent.click(el);` then assert.
    The unfocused-click failure also emits `act(...)` warnings from
    Tabs/RovingFocus, which are noise, not the bug.

7. **Optimistic updates must mirror the server record model**
    (incident 2026-09-17: edit swapped the new text onto the
    ORIGINAL row while the server appends a revision row — the
    edited text rendered twice once `message.added` arrived; a
    reload healed it, which is why it hid). Shape rule: the
    target keeps its content + `superseded` flag, the new text
    rides an optimistic `local-` revision with `fork_from`
    linkage, and the existing id-swap reconcile converges the
    two — never a shape the server would never emit. Pinned by
    the edit-reconcile test in `runtime.test.ts` (duplicate text
    fails the gate).

8. **A naive ISO stamp is read as the browser's local time**
   (2026-11-27). The server writes record times as naive
   server-local ISO (`2026-11-26T01:23:35`); `Date.parse` treats a
   string without an offset as the *browser's* zone. With the box
   on UTC and a laptop one hour east, the stats page said
   "computed 59m ago" for a fresh summary. Fixed 2026-11-28:
   `sweave/timestamps.py` owns what a stamp means. Writers use
   `stamp(dt)` (adds the server's UTC offset); readers use
   `parse_stamp(s)` (back to naive server-local, so in-memory
   comparisons with `datetime.now()` are unchanged; old naive
   strings still parse). New stamp on disk or on the wire: use
   `stamp()`, never `.isoformat()` on a naive datetime. Internal
   state that is hashed or never shown (change-log keys, undo
   state, snapshots) keeps `.isoformat()` on purpose.

## Opencode harness & wire protocol

1. **The mock must match the real v2 wire** (R4.0, 2026-09-05). The
   `SWEAVE_MOCK_OPENCODE=1` mock in `sweave/harness/opencode.py::_spawn_mock`
   must faithfully emulate the real opencode v2 HTTP API:
   - `POST /session` returns `{id: "ses_..."}` (the v2 wire format).
   - `POST /session/{id}/message` returns 200 only when `id` starts
     with `ses_` AND equals the id `POST /session` issued; otherwise
     404 (matches the real serve's unknown-session behaviour).
   - `GET /session/{id}` returns 200 for the issued id; 404 otherwise.
   - Mock id format: `ses_mock_{name}` (underscore; v2-faithful), not
     `ses-mock-{name}` (hyphen; pre-R4.0). The runtime's `_send_message`
     asserts `process._session_id.startswith("ses_")` before posting —
     any mock that emits a non-`ses_` id silently masks bugs.
   - `_StubStreamResponse` must expose `.text` (the harness reads it in
     the `HTTPStatusError` catch path: `e.response.text`).
2. **Two sources of truth for one id is a bug** (R4.0). The runtime
   owns TWO ids for the same opencode session: the external binding
   (`Session.orchestrator_session_id` or `Specialist.session_id`) and
   `process._session_id`. Both must be the same value at the moment
   `_send_message` runs, or the wire gets a placeholder
   (`chat-{hex}` / empty string / stale value) and the real serve
   returns 500. `_ensure_session` writes both in all three paths
   (create / 404-recreate / reuse); `_send_message` refuses to post
   when they disagree. Pin this in tests — see
   `tests/test_r4_0_wire_shape.py`.
3. **`SWEAVE_MOCK_OPENCODE=1` test fixtures must use the `ses_`
   prefix**. Pre-R4.0 fixtures used `sid-*`, `chat-*`, or other
   arbitrary ids; the runtime's `ses_` assertion now rejects those.
   When porting a test to the mock, change the fixture id to
   `ses_whatever` and the wire-shape mock will pass.

## Playwright e2e (R4.1, 2026-09-06)

1. **Chromium build is version-pinned per Playwright release**.
   `sweave-web/e2e/` runs via `npx playwright test`; the test driver
   needs the exact chromium build that ships with the locked
   `@playwright/test` version. `npx playwright install chromium` is
   required when the Playwright version is bumped, OR when the
   test environment doesn't have a matching build. The wave-1 +
   R4.1 suites both pin a chromium build; local environments
   without internet access (or with older browsers cached at a
   different revision) will see the tests fail with
   ``Executable doesn't exist at .../chromium_headless_shell-NNNN/...``.
   The local gates (pytest + run.py --check + vitest + npm run
   build) are the source of truth; the e2e suite is CI-time.
   When the chromium version mismatches, the wave-1 e2e is the
   simplest reproduction.

 2. **The e2e dev server is bound to ``127.0.0.1``**. The
    ``playwright.config.ts`` webServer URL is ``http://127.0.0.1:3000``;
    Vite by default binds to ``localhost`` (IPv6). When starting
    the dev server manually (not via the webServer config), pass
    ``--host 127.0.0.1`` so the URL check succeeds.

    **2026-11-22:** the webServer's own ``npm run dev`` still times out
    here for the same reason (the config does not pass ``--host``), and
    since the 2026-10-02 auth pass every ``/api`` call from a spec's
    ``request`` fixture needs ``X-Sweave-MCP-Token`` (the Vite proxy adds
    it for the page; the fixture goes straight to :8100). The working
    recipe, used by ``conversation-popout.spec.ts``: start a backend whose
    ``USERPROFILE``/``HOME`` is a temp dir (keeps ``~/.sweave`` untouched),
    start ``npx vite --host 127.0.0.1 --port 3000`` under the same home,
    then run the spec with ``SWEAVE_E2E_HOME=<that dir>`` (the spec reads
    the token from there) and ``PW_CHANNEL=msedge``. Do NOT override
    ``USERPROFILE`` for Playwright itself: Edge refuses to launch
    ("DevTools remote debugging requires a non-default data directory").
    The older specs (``foundation-nav``) send no token and 401 until they
    get the same header.

 3. **Bounded scroll regions need ``min-h-0`` on the whole flex chain**
   (R4.2, 2026-09-08). A flex child's default ``min-height: auto``
   refuses to shrink below its content, so a sidebar section wrapping a
   ``max-h-[40vh]`` list pushed the nav + status rows BELOW the
   viewport (content "overflowing underneath the limit"; the active
   session's tick/delete affordances sat under the fold). The fix is
   structural: make the scroll-owning section ``flex-1 min-h-0`` inside
   an ``overflow-hidden`` column, let the radix ``ScrollArea`` flex
   (drop fixed ``max-h-*`` caps), and pin everything else
   (``shrink-0``). Verify with the geometry probe: ``sidebarBottom ==
   innerHeight`` and the active row's rect inside the tree rect
   (pattern in the ui-chat-probe family).

 4. **Any render of the real ``Thread`` needs a QueryClientProvider**
   (2026-09-25). The Composer reads the ``["session", id]`` query
   (staged-undo banner, mode-toggle workspace), so the dev ChatLab and
   every test that mounts ``<Thread />`` without a provider dies with
   "No QueryClient set" — the whole tree, not one component, and only
   in the paths that reach the composer. ``ChatLab`` now wraps itself;
   a new test must do the same (``useExternalStoreRuntime`` is a hook,
   so the runtime lives in a small component, not a render helper).

 5. **A command the server REJECTED leaves an optimistic copy that
   nothing will ever reconcile** (2026-09-25, stale-revision recovery).
   ``mergeHistory`` deliberately keeps an optimistic user entry whose
   text is absent from the server history — correct for a turn that is
   merely in flight, wrong for a send the server refused as
   out-of-order (409 ``revision_conflict``). Use ``dropOptimistic`` for
   that path, and remember ``applySubmit`` already flipped the turn to
   ``queued``: dropping the entry without recomputing the turn leaves
   the composer disabled for a turn that never started. Never auto-retry
   a rejected send/undo/redo; a retried undo destroys a branch. A
   rejected *Stop* is the one bounded auto-retry (same operation id, no
   revision), because stopping work destroys no conversation state.

## React Query invalidation map (R4.1, 2026-09-06)

1. **The five WS events invalidate the smallest scope of
   query keys**. The mapping lives in
   ``sweave-web/src/context/wsInvalidations.ts`` (a pure
   function; 9 vitest pin the contract). The AppProvider
   subscribes once per event and iterates the returned key
   list. Adding a new WS event is a 3-line change (one event
   name in the switch, one entry in the AppProvider subscribe
   loop, one vitest). The invalidation map must never
   cross-invalidate: a session event for project p1 must not
   touch project p2's session list. (Tests cover this in
   ``wsInvalidations.test.ts``.)
2. **``active_session.changed`` has a side effect beyond
   query invalidation**: the AppProvider refetches
   ``/sessions/active`` and patches its own state (the
   topbar statusline + sidebar active-pill read it). The
   invalidation map returns an empty list for this event;
   the AppProvider's subscribe loop handles the refetch
   directly (not through the map) so the side effect stays
   in one place.

## Tailwind v4 token format (R4.1 step 1c, 2026-09-06)

1. **Each ``--color-*`` variable in the ``@theme`` block carries
   a full ``rgb()`` value**, not a bare ``<r> <g> <b>`` tuple.
   Tailwind v4 generates ``bg-<name>`` utilities that resolve to
   ``var(--color-<name>)``; a bare tuple is not a valid CSS color
   value. The runtime theme writer (``tokensToCssVariables`` in
   ``src/lib/theme/tokens.ts``) wraps each preset tuple in
   ``rgb()`` on write. Consumers reference the variable directly
   (no ``rgb()`` wrapper): ``background-color: var(--color-background)``.
2. **The runtime override path is RGB tuples** (the same shape
   the preset tokens use). The custom-color editor writes via
   ``hexToRgbTuple(hex)`` so the merged map is consistently
   RGB-tuple. Pre-R4.1 step 1c the override was a hex string
   (``#rrggbb``); post-migration the override is ``<r> <g> <b>``.
   The localStorage round-trip tests reflect the new contract.
3. **``dark:`` / ``.dark`` follow the preset mode, not the preset
   name** (2026-09-09). ``applyThemeToDocument`` toggles the
   ``dark`` class + ``color-scheme`` from ``preset.mode``, and
   ``@custom-variant dark`` keys off ``.dark`` — so every dark
   preset (dracula, nord, ...) gets dark styling. Never gate
   dark-only CSS on ``[data-theme="dark"]`` (matches one preset).
   The 18 extended tokens (status/chrome/chat/code/link/selection)
   are mode-aware per preset; new presets go through
   ``definePreset`` in ``tokens.ts`` (core 19 required, extended
   fall back to card/muted derivations + mode generics), and new
   ``--color-*`` utilities need a matching ``@theme`` default in
   ``globals.css`` or Tailwind won't generate the class.

## Opencode serve CMD window stays open after a turn crash (R4.2, 2026-09-07)

1. **Symptom**: When the opencode serve dies mid-stream (e.g. the
   connection is reset or the process crashes), the user sees a
   black CMD window that stays open indefinitely. The chat turn
   appears "frozen" -- the assistant bubble never finalizes.

2. **Root causes** (two independent bugs):

   a. **Error-prefix mismatch** (fixed in R4.2 step 0 hotfix):
      The runtime's error sentinel was ` [error: ...] ` but the
      chat loop checked for ` [chat error: ` (see
      `sweave/chat/loop.py` lines 492, 549). The first-turn error
      didn't match, so the chat loop fell through to a wasteful
      synthesis turn (another full orchestrator call) that also
      failed. The user waited ~30-60s for the turn to finish.
      **Fixed**: the runtime now returns ` [chat error: ...] `.

   b. **Periodic `sweep_idle` never runs** (still open):
      The opencode serve process is never reaped because the
      `ServeRunnerRegistry.sweep_idle()` method exists but is
      never called. The M1.3 design intended a periodic task to
      shut down idle serves; the periodic task was never wired.
      The CMD window (the opencode serve process) lives on.

3. **Workarounds** (until the sweep is wired):
   - Manual cleanup: `python stop_server.py` (calls
     `ServeRunnerRegistry.shutdown_all`).
   - Or `taskkill /IM opencode.exe /F` in an admin shell.

4. **Tracking**: The periodic sweep is tracked as a follow-up
   (not in the R4.2 scope per the "no backend change" non-goal,
   but the root cause of the stray CMD windows). When the sweep
   lands, the idle TTL (default 5 min) will clean up stray
   serves automatically.

## Opencode model provider config (R4.2, 2026-09-08)

1. **Symptom**: Chat API returns 500 with `HTTPStatusError: Server error '500 Internal Server Error' for url 'http://127.0.0.1:XXXX/session/ses_.../message'`. The opencode serve log shows the request received but the model provider is unknown.

2. **Root cause**: `models.yaml` used provider names (`tokengo`, `subconscious`, `nano-gpt`, `qiniu-ai`, etc.) that opencode doesn't recognize. The model resolution chain falls back to these unqualified names, and the opencode serve rejects the structured model with an unknown provider.

3. **Fix**: Use the **opencode** provider (built-in to opencode) with models that opencode actually serves:
   ```yaml
   models:
     orchestrator:
       default: opencode/nemotron-3-ultra-free
       aliases:
       - opencode/deepseek-v4-flash
       - opencode/gemini-3.5-flash
       - nvidia/nemotron-3-ultra-550b-a55b
       provider: opencode
   ```
   Run `opencode models --provider opencode` and `opencode models --provider nvidia` to see available models.

4. **Testing**: After updating models.yaml, restart the server (`python stop_server.py && python start_server.py 8100 127.0.0.1`) and test the chat endpoint.

## React rendering error with assistant-ui ThreadMessageLike (R4.2, 2026-09-08) — SUPERSEDED

The `extractText()` workaround below this note described the step-1
Thread, which rendered `message.content` directly. R4.2 step 2-pre
(2026-09-08) rebuilt the Thread on `MessagePrimitive.Parts` slots, so
the failure mode is gone — see the "assistant-ui 0.15 primitives"
group below for the traps that REPLACE this one.

1. **Symptom**: Uncaught Error: `Objects are not valid as a React child (found: object with keys {type, text})`. The UI flashes and disappears when sending a message.

2. **Root cause**: `ThreadMessageLike` from `@assistant-ui/react` expects `content` to be `Part[]` (array of `{type: "text", text: string}`) for ALL messages (both user and assistant). The adapter's `projectEntry` correctly wraps all messages in this format, but the `UserMessage` component rendered `message.content` directly — when `content` is an array, React tries to render each part object as a child.

3. **Fix**: Add an `extractText()` helper in the `UserMessage` component to handle both string and `Part[]` content formats:
   ```typescript
   function extractText(content: string | { type: string; text: string }[]): string {
     if (typeof content === "string") return content;
     return content.filter((p) => p.type === "text").map((p) => p.text).join("");
   }
   ```
   Use `extractText(message.content)` for rendering and for the copy-to-clipboard action.

4. **Note**: The `AssistantMessage` component already handles `Part[]` correctly via `AssistantTextPart` which extracts text from parts.

## assistant-ui 0.15 primitives (R4.2 step 2-pre, 2026-09-08)

1. **`ThreadPrimitive.Messages` with a children render function renders
   the function PER MESSAGE**. The canonical anatomy is
   `{({ message }) => <UserOrAssistant />}` — one call per message,
   each ambient-scoped to that message. The step-1 Thread rendered the
   ENTIRE message list inside the function: N messages rendered the
   list N times (3 API messages → 9 DOM roots, 4 visible user rows,
   4 empty phantom rows). If row counts don't match the API, check
   this first; the probe (`sweave-web/scripts/ui-chat-probe.mjs`)
   dumps `[data-message-id]` per row to catch it.
2. **ThreadMessageLike normalization is strict on the no-convertMessage
   path**: assistant entries need a top-level `status` (terminal =
   `{ type: "complete", reason: "stop" }`; running = `{ type:
   "running" }`) or part-state computation crashes with
   `Cannot read properties of undefined (reading 'type')` in
   `normalizePartStatus`. Text parts carry their own `status`
   (`{ type: "complete" }` — no `reason` on PART status; the reason
   lives on message status only). `useExternalStoreRuntime` requires
   `convertMessage` for the ThreadMessageLike[] flavor (identity
   `(m) => m` is what our hook uses).
3. **`ActionBarPrimitive.Root` with `hideWhenRunning` +
   `autohide="not-last"` UNMOUNTS on non-last messages and while
   running** — it renders `null`, no data attribute is emitted. Do
   NOT add hover-reveal CSS on top (`opacity-0 group-hover:...`);
   that hides the bar that the primitive intentionally shows on the
   last message.
4. **`ThreadPrimitive.Viewport` owns auto-scroll**: pass `autoScroll`,
   `turnAnchor="bottom"`, `scrollToBottomOnRunStart/Initialize/
   ThreadSwitch` as PROPS. The `useThreadViewportAutoScroll` hook is
   for custom scroll containers, not for the primitive's viewport.
5. **jsdom lacks `ResizeObserver`** — the viewport needs it; the vitest
   setup (`src/test/setup.ts`) stubs it. Any new test that mounts the
   Thread depends on that stub.
6. **Our `ui/tooltip` has NO implicit provider** — a bare `<Tooltip>`
   outside `<TooltipProvider>` throws at render. `TooltipIconButton`
   self-wraps; hand-rolled tooltips (e.g. the composer stop button)
   must wrap themselves.
7. **Tailwind v4: unlayered CSS beats `@layer utilities` regardless of
   specificity.** An unlayered `* { padding: 0; margin: 0 }` reset in
   globals.css silently disabled EVERY `p-*`/`px-*`/`m-*` utility
   app-wide (topbar clipped at the window edge, composer flush,
   bubbles cramped) while everything still built and tests passed.
   Tailwind's preflight already resets margins in `@layer base` —
   never add an unlayered universal reset. (Also: never write `p-*/`
   inside a CSS comment — the `*/` terminates it.)
 8. **PowerShell round-trips destroy UTF-8 source files**: a
    `Get-Content` + `Set-Content -Encoding UTF8` pass on a UTF-8 (no
    BOM) file reads it as cp1252 and writes back double-encoded
    (`—` → `â€"`) plus a BOM. This bit a bulk string-replace in this
    round (em-dashes in .tsx docstrings became mojibake). For any
    byte-level edit of source files use `python -c` in binary mode;
    the repair is `raw.decode('utf-8').encode('cp1252').decode('utf-8')`
    after stripping a leading `\xef\xbb\xbf`.
9. **A bare Radix popover hangs jsdom in this dependency tree**
   (R4.2 picker polish, 2026-09-08): rendering `Popover` +
   `PopoverTrigger` + `PopoverContent` and clicking the trigger under
   `@testing-library/react` puts the vitest worker into a sync loop
   (no testTimeout fires, the whole process hangs, zero output). Real
   browsers are fine. Consequence: any test that needs a popover-
   mounted surface must mount the panel component DIRECTLY — keep
   popover-bodied widgets split into a testable panel export (see
   `PathPickerBrowser`) and verify the popover shell via the
   screenshot probes (`scripts/ui-picker-probe.mjs`). Never commit
   hang-probe scratch tests — a leftover one silently hangs the whole
   suite (files are listed by name in the failure output; anything
   with `__min`/scratch naming is suspect).
 10. **Tall popovers must respect ``--radix-popper-available-height``**
     (note the name: it is the POPPER var; there is no
     ``--radix-popover-content-*`` var in this radix version). Without
     ``max-h-[var(--radix-popper-available-height)]`` + ``overflow-hidden``
     + internal flex, a popover anchored near the viewport edge overflows
     the screen (the picker's breadcrumbs rendered off-screen). The
     scrolling region must carry ``min-h-0 flex-1 overflow-y-auto`` —
     the same ``min-height: auto`` flex trap as the sidebar; without
     ``min-h-0`` the list refuses to shrink and never scrolls. Footer
     rows inside the popover take ``shrink-0``.

## Chat turn lifecycle — refresh + restart (2026-09-10 recovery contract)

1. **Chat turns are DETACHED from the HTTP handler** (see
   `ChatLoop.run_turn` → `_turn_owner_runner`): the request coroutine
   only spawns + `asyncio.shield`-awaits the turn task, so a client
   refresh/disconnect cancels the POST but NOT the turn — the reply
   is still persisted + emitted when it finishes. Never re-bind the
   turn body to the request's task tree: the pre-hardening code let
   uvicorn's disconnect cancellation kill mid-flight turns, leaving
   the delegation phantom-`running` forever.
2. **The M1.7 lock-as-queue semantics are GONE — don't restore
   them.** A second POST while a turn is active raises
   `TurnActiveError` (→ HTTP 409 carrying the active-turn snapshot).
   The old code queued the second message behind the per-session
   lock, silently hanging the client's HTTP request for up to
   `turn_timeout`. New tests that send two turns on one session must
   await the first turn's completion (or expect the 409).
3. **Boot recovery ordering is load-bearing**: the lifespan calls
   `_recover_interrupted_delegations` immediately after building
   `PerProjectDelegationStores` because at that instant no task can
   be running — anything non-terminal on disk is by definition from
   a dead process. Don't move the recovery after the runners /
   sweeper start, don't call `recover_interrupted` while the server
   is live (it would fail live turns).
4. `chat.stream_persist_interval` (default 2.0s) is how often the
   partial reply is persisted onto the delegation `output`; the
   final `_finalise_turn` write is always authoritative and
   OVERWRITES it (error turns end with `output=""` — the partial
   tail survives only on interrupted/crashed records + in the trace
   log). Registry snapshots (`GET /api/sessions/{id}/turn`) are
   in-memory only: they cover refreshes of the SAME process, never
   express them as durable state.

## Rerun / edit-and-resend: record vs context (2026-09-27)

1. **A rerun is a REDO in the engine's history, whatever the text did.**
   `rerun_turn` cuts the provider view at the target's own prompt and
   everything after it, then sends the (possibly edited) content. The
   cut used to be gated on `edited` and anchored on the superseded
   TAIL, so a **retry** never cut at all — it re-posted the same prompt
   into a session still holding the original prompt, the original
   answer and the rest of the thread, and continued from the state it
   was supposed to replace. Two reruns in session
   `TP-20260927-214744-66d0b7` both logged
   `history_rewrite: "not_edited"`, `edited: false`,
   `user_chars: 101` (identical to the original). The edit flavour was
   wrong too, less visibly: the target's prompt survived, so the
   replacement landed directly after the superseded ask.
2. **`metadata["superseded"]` is a RECORD annotation; it changes nothing
   the model reads.** Context is conversational (DESIGN §2.1), so
   flagging rows in `messages.jsonl` cannot substitute for cutting the
   provider session. The two concerns are separate and were conflated:
   the record keeps every superseded row (that is what the pager flips
   between, 2026-09-14), the engine cut is what makes it a redo. When
   changing rerun behaviour, decide which of the two you are changing
   and assert it separately.
3. **The target's prompt id belongs to the turn that CONSUMED it**, and
   the store records that turn on the *assistant* row after the target
   — a user row carries no `delegation_id`. So the cut anchor is
   `dep_ids[0]` (first turn at or after the target), whose trace holds
   exactly the target's prompt because its answer is an assistant
   message and traces no prompt id. Reaching for the target row's own
   metadata finds nothing and silently yields `no_mapping`.
4. **No honest cut point ⇒ preamble fallback, never a tail cut.** If
   `dep_ids[0]` has no prompt-id mapping, `_rewrite_superseded_history`
   returns `preamble_fallback:no_mapping` and the rewrite preamble is
   composed into the sent prompt (input-side, loud). Degrading to
   "cut at the tail instead" is the exact defect above. The fallback is
   not optional and not edit-only: before the fix a retry got neither a
   cut nor a preamble, so with no mapping it was silently wrong.
5. `rewrite_history_before` drops the **earliest** id in `before_ids`
   and everything after it, so the list must be oldest-first with the
   cut anchor first. Pinned by `tests/test_chat_loop.py`
   (`test_retry_also_cuts_engine_history`,
   `test_redo_cuts_at_the_target_prompt_not_the_tail`,
   `test_retry_preamble_fallback_reaches_the_prompt`); the two
   pre-existing `history_rewrite == "not_edited"` assertions pinned the
   defect and were inverted, not deleted.


## Security pass (2026-10-02)

Triggers: touching identifier-to-path flows, the API auth model, trace
writes, or subprocess env in the engine.

1. **Identifiers are validated before they become paths** - owner:
   `sweave/security.py` (`require_safe_identifier` = lenient, blocks
   traversal/`..`/separators/`:`/leading `-`/reserved names;
   `require_strict_identifier` = slug charset for machine ids).
   Starlette path params pass `%5C` (backslash) and absolute paths
   through untouched - forward-slash traversal 404s, backslash
   traversal used to READ arbitrary `*.jsonl` via
   `/api/delegations/{id}/detail` (live-confirmed, now 400). The trace
   path shape has ONE writer: `TraceLog.path_for`; `detail_view` and
   `read_trace` are projections of it. New identifier-to-path sites
   call the validators - never interpolate a caller string into a
   path first.
 2. **`/api/*` and `/ws` require the MCP token** (owner:
    `sweave/web/auth.py`, pure-ASGI - covers websocket scopes too).
    Header `X-Sweave-MCP-Token` (CLI, engine sidecar, run.py) or the
    `sweave_auth` cookie (SPA; minted only for loopback-shaped Hosts -
    a DNS-rebound Host must never receive Set-Cookie). `/api/version`
    is the single public smoke probe. The pytest suite disables the
    gate via ONE autouse fixture (`tests/conftest.py
    _api_auth_disabled`); `tests/test_api_auth.py` pins the enabled
    behaviour. Scripts that hit the API directly must send the header
    (see run.py / `sweave log` for the pattern). There is no config
    switch for auth - by design (a config-controlled auth is a rule
    violated on purpose).
    **Dev mode** (2026-10-02 incident, "stays reconnecting"): Vite
    serves the page, so the backend never serves `/` and never mints
    the cookie - every proxied call 401'd and the WS badge looped.
    Fix: the Vite dev proxy authenticates like every other internal
    client - `vite.config.ts` reads `~/.sweave/mcp_token` at boot and
    injects the header on `proxyReq` + `proxyReqWs` (restart Vite
    after rotating the token). SECOND TRAP found while fixing it:
    Vite resolves `vite.config.js` BEFORE `vite.config.ts` - a stale
    compiled `vite.config.js` (debris from a one-off 2026-09-10
    compile, since deleted) was silently shadowing every edit to the
    `.ts`; config changes "not applying" under Vite/vitest = check for
    a shadowing sibling first.
3. **Trace writes are secret-redacted** (`redact_secrets`, moved to
   `sweave/security.py` from review_bundle - ONE primitive, two
   consumers). The `json_kv` pattern catches `"api_key": "value"`
   inside serialized lines; `tokens_used`/`tokens` keys must NOT match
   (regression-pinned in `tests/test_security_secrets.py`). If a trace
   assertion needs a literal secret-shaped string, expect
   `[REDACTED:...]`. This is the *destructive* Phase-1 boundary
   (right for traces: forensic persistence, no round-trip value).
   R4.4 step 5 (secret tag-and-vault for MEMORY) is the
   *non-destructive* sibling - vault + `[SECRET:...]` tag, value
   resolvable locally - and MUST extend this same pattern table in
   `sweave/security.py` (regex layer) rather than hand-rolling a
   second detector. Entropy + the LLM classifier layer + the vault +
   pin-local enforcement are R4.4's to build; nothing of the vault
   shipped in the 2026-10-02 pass.
4. **`GET /api/config` redacts values** (`redact_secret_values`) -
   keys survive, values become `[REDACTED]`. The UI never read them
   (Settings reads /api/models, /api/rules, /api/harnesses).
5. **Engine bash/git children get a scrubbed env** (`scrubEnv` in
   `sweave-engine/src/tools.js`): keys matching
   `^SWEAVE_|_API_KEY$|_TOKEN$|_SECRET$|_PASSWORD$` are stripped so
   `env` output cannot carry the MCP token/provider keys into the
   transcript. The engine process itself keeps them (its own fetches
   read `process.env` in-process). If a test/engine flow needs a key
   inside a bash child, that is a design smell - route it through a
   tool instead.
6. **Docs are off by default** (`SWEAVE_EXPOSE_DOCS=1` opts in);
   unmatched non-API paths fall into the SPA catch-all, so `/docs`
   serves the shell, and `/openapi.json` is a real 404.
7. `permission_watch.py`'s `httpx timeout=None` is INTENTIONAL
   (user ruling 2026-10-02): the permission wait has no deadline by
   design. Same for the `ask_human` no-timeout poll. Do not "fix"
   these into timeouts.

## Running the gates in this environment (2026-10-09)

1. **Run the suite in parallel** (2026-11-22): `python -m pytest tests -n auto
   -q` takes ~80s (serial was 11-15 minutes, long enough that a direct run
   used to get killed by the shell harness mid-run). Tiers and commands are
   in AGENTS.md "Running & testing".
2. **The `.sweave` snapshot store contains full repo copies**
   (`snap_*/files/...`) and prunes nothing by name: a repo-wide
   scan/grep that only prunes `.git`/`.worktrees`/`node_modules`
   will walk it, double every count, and read stale copies as if
   they were source. Prune `.sweave` in any repo-wide scan. A
   scan timeout on this repo is the snapshot store until proven
   otherwise (C1: it was, twice, in the de-slop session).

3. **Parallel workers turn timing assumptions into flakes** (2026-11-22).
   Three tests failed under `-n auto` and never alone, each for a real reason
   rather than "the machine" (C1):
   - a wall-clock bound (`elapsed < 0.18s` for two 0.1s sleeps) missed under
     CPU load. Prove concurrency with a barrier both sides must reach (see
     `test_different_keys_run_in_parallel`), never with a time margin. One
     such bound (`< 0.5s`) was also too loose to catch the serial case it
     guarded.
   - "specialist busy" tests raced the real background `JobRunner._run`, which
     fails fast in a temp home (no git repo) and releases the reservation.
     Park it with `tests.jobs.park_background_jobs` so the test owns when the
     delegation settles.
   - a time-window rule tested by waiting out the window (the engine burst
     rule: 120s of real bash timeout). The loop takes `loopCtx.now`; drive the
     window with a fake clock (`sweave-engine/test/burst-rule.test.mjs`).
   Test fakes must also behave like the real thing: a fake process whose
   `wait()` kept hanging after `kill()` cost a test 30s per run.

## Session handoff (2026-11-05)

1. **A handoff record is a link, not a process.** `recover_interrupted` must
   keep skipping `kind="handoff"`: a server restart must not fail a running
   handoff (the target session is still there). Any new "fail what was running"
   sweep needs the same exemption.
2. **"Seen" means rendered into a turn that succeeded.** `ChatLoop` remembers
   the report ids each running turn actually composed
   (`ComposedPrompt.handoff_report_ids`) and marks only those, only at the final
   round of a successful turn. A report landing mid-turn stays unseen. A
   what's-new section cut by the total context budget renders no report, so it
   marks none. Do not mark from `unseen_reports` directly.
3. **Check-then-write is a race on the store.** `DelegationStore.update` applies
   fields with no precondition, and waiting for its lock is a suspension point.
   Anything that must happen once (report, abandon, approve) goes through
   `update_if`, whose predicate runs under the lock.
4. **`report_back` differs by runtime on purpose.** The engine offers it only
   when the run carries `handoff_id`. MCP's tool list cannot vary per session, so
   on opencode it is always listed and the server answers
   `rejected: not a handed-off session`.
5. **`handoff_of` is a delegation id, `handoff_origin` a session id.** Nesting
   and navigation use the origin; the report path uses the record.
6. **A `parent_task_id` scan must decide about handoffs.** A handoff record's
   `parent_task_id` names the chat turn that started it, so raw scans find it.
   It is not that turn's work: the turn's child scan, the skip note, the Stop walk
   (`cancel_subtree`) and the undo guard all filter `kind == "handoff"` out, while
   `TurnDelegations` deliberately keeps it (that surfaces the confirm question).
   A new scan needs the same decision.
7. **Closing a handoff closes its question.** `abandon` skips a pending
   confirm escalation with the reason as its response, so a cancelled request
   can't keep live approve and decline buttons. The answer and skip routes
   resolve the escalation first, so their `abandon` finds nothing to do.
8. **"handoff" no longer means the resume note.** The max-steps note is
   `read_resume_note`, the synthesis note `fire_and_forget_skip_note`. The
   on-disk trace event `handoff_note` and the engine's `handoffPayload` keep
   their names because they are persisted / wire data.
9. **The owed-report note must match what `report` accepts.** A handed-off
   session's prompt says it owes a report on every turn, so the model can't lose
   it to compaction. `owed_report_origin` applies the same conditions as `report`
   (running, unreported, origin exists); change them together, or the prompt asks
   for a report that gets rejected. The note sits outside the context budget.
10. **A turn must not wait on its own notice.** `_wait_for_escalation` waits with
    no deadline on any pending record keyed to the turn, and only a person can end
    it. An orchestrator's `escalate` has no reader, so the engine doesn't offer it
    and the chat loop marks one seen before that wait (opencode still lists the
    tool). Live gate 2026-11-06: the turn stayed `running`, its answer was never
    saved and the origin never read the report.
11. **A report's cost is recounted when the turn ends.** `report_back` runs inside
    a turn whose tokens are recorded only as it ends, so `refresh_report_cost` runs
    after each final round in the target session. Later turns there count too. The
    count only goes up, because a failed rollup reads as zero.

## Linux and the remote box (2026-11-25)

**The box `ns564357` stops after 2026-11-29.** The facts below still
hold for any Linux host. Nothing should plan on that machine.

The first non-Windows run (Ubuntu 26.04, `ns564357` over Tailscale, user
`sweave`, home `/data/sweave`) failed 156 tests that pass on the laptop.
None were Linux bugs in the product's logic; all were things Windows hid.

1. **Anything that starts an OS watcher must stop it.** The server lifespan
   started the config hot-reload watcher and never stopped it. Linux gives
   each user 128 inotify instances; every `TestClient` lifespan leaked one.
   Fixed in the lifespan's `finally`. Any new watcher, thread or handle
   started in the lifespan needs its stop in the same `finally`.
2. **A test subprocess must never see the real home.** `Path.home` patches
   do not reach a Node child. The engine falls back to
   `~/.sweave/credentials.json` and opencode's `auth.json`, so sidecars that
   inherited the real `HOME`/`USERPROFILE` passed on the laptop by reading
   the user's real OpenRouter key. `tests/sidecars.py` (`hermetic_env`) and
   the conftest `tmp_home` fixture now give every sidecar a temp home and a
   stub key. A clean machine is the only proof a test is hermetic.
3. **A fast machine exposes races a slow one hides.** The suite runs in
   ~36 s on the box against ~280 s on the laptop. Tests that read a real
   job's live status must park it (`tests/jobs.py`), and seeding "while the
   turn runs" must happen inside the stubbed send, not after a poll.
4. **Path assumptions:** build separators with `path.sep` / `os.sep`;
   `detectUnixShell()` means "a Git-Bash on Windows" (null elsewhere); an
   absolute POSIX id splits into URL segments and 404s on the route.
5. **Nothing may depend on the operator's generated files or home.**
   `models.yaml` / `models.meta.json` are gitignored and generated: tests
   get them from `repo_config_pair` (a synthetic registry, with a default
   inside it, on a fresh clone) or stub the lookup. `run.py --check` runs
   its server in a throwaway home with its own token and project. Before
   both fixes four checks failed on every fresh machine.
6. **Box setup facts:** Ubuntu's Python has no `ensurepip` (create the venv
   `--without-pip`, then `get-pip.py`, or install `python3.14-venv`); Node
   v24 lives in `~/.local/opt/node`; npm 11 skips install scripts by default
   (the UI build is fine without esbuild's); ruff is unpinned (`>=0.5`) and
   the box got 0.17.6 (93 UP045 + 1 UP031 findings) against the laptop's
   0.6.8. The repo reaches the box as a bare repo over SSH
   (`sweave@ns564357:sweave.git`), not GitHub.

## Spend limits (2026-11-29)

1. **A server-route test that writes config writes the REAL config.yaml.**
   The server's `ConfigManager()` reads a *cwd-relative* `config.yaml`;
   patching `Path.home` does not move it. A TestClient test that calls
   `PUT /api/spend/config` (or any config-writing route) from the repo
   root rewrote the repo's own gitignored `config.yaml` on 2026-11-29.
   Such a test must `monkeypatch.chdir(tmp_path)` before starting the
   app and assert `config_manager.config_path` resolves under `tmp_path`
   (`tests/test_spend_api.py` fixture).
2. **Trace `input` has two bases.** Engine traces count cache tokens
   inside `input` ("inclusive"); opencode traces do not ("exclusive").
   The adapters now stamp `input_basis` on `step.boundary`/`tokens_used`;
   `sweave/stats/pricing.py` prices the uncached part at the input rate
   and each cache leg at its own rate. A trace without the stamp falls
   back to the legacy rule — do not drop the stamp from a new adapter.
3. **Engine `cost: 0` is a placeholder, not "free".** The engine's
   per-step `cost` is 0 when the provider reports none; the meter prices
   those steps from rates. Only a model with no rates and no provider
   cost is "unpriced" — and an armed limit refuses to start on one
   (`spend_unpriced`).
4. **The per-run question lives on the run's ROOT delegation slot**
   (`kind="spend"`), not on the child that crossed the limit: every
   delegation of the run waits on that one question. A pending human
   ask already on the root slot is never overwritten — the gate waits
   for it instead. The JobRunner's turn hold reads the same slot
   (`spend_pending`).
5. **The manual period counts from `reset_at`.** Switching to "until I
   reset" before ever pressing Reset counts everything the meter seeded
   (since the month start), so a low limit halts at once. Press Reset.
6. **A bare Radix popover hangs jsdom** (the picker item above applies):
   the spend meter's controls are `SpendControls`, mounted directly in
   tests; the popover shell is checked in the browser.


## Engine provider wire (2026-11-30)

1. **Replay reasoning only in the field it arrived in.** A chat
   provider that never streams reasoning (OpenAI's own API) may reject
   an unknown field, and another provider's reasoning means nothing to
   this one. The assistant entry records `reasoningField`; the mapping
   strips it for entries from another provider. Do not "normalise"
   reasoning into one field, and do not replay `reasoning_details`
   (structured; only its text is kept, and that dialect must go back
   unmodified).
2. **Sweave tool names are derived, not listed.** `SWEAVE_TOOL_NAMES`
   (`sweave.js`) is built from the tool definitions. A hand-kept copy in
   `loop.js` missed `verdict`, so the reviewer's verdict was refused at
   the offered-set gate (run 3). Add a Sweave tool by adding its
   definition; never by editing a name list.
3. **opencode-go needs a session header.** A request without
   `x-opencode-session` gets `400 MissingSessionID`. A replay or probe
   script must send `ENGINE_USER_AGENT` and `SESSION_HEADER` from
   `providers.js`, like the engine does.
4. **A variant is a name the resolver expands — never a value passed
   through.** `src/variants.js` says which names a model offers and
   what each sends; a name no rule offers is refused before any
   provider call. To support a new provider option, add or edit a rule
   (and its request-body test); do not forward the name as an effort
   word. Check the wire field against the provider's own API or
   opencode's `transform.ts`, then live: glm's first rule sent
   DashScope's `enable_thinking`, which *silenced* glm's reasoning
   through opencode-go (0 reasoning tokens vs 21 with no variant);
   Zhipu's field is `thinking: {type: "enabled", clear_thinking: false}`.
   A one-prompt comparison can mislead — an easy prompt reasons 0
   tokens with or without a variant; use one that needs thought.
5. **The offered list needs a running sidecar.** `GET /api/models`
   lists the engine's names only once its sidecar is up (a settings
   read never starts it). Before the first engine turn, saves are
   accepted unchecked and the engine's run-time refusal is the guard.
