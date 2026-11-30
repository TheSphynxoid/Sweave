# Security plan — the living register

**Status:** started 2026-11-23 (user request). A living document: the
list of security properties Sweave must hold, the audits that check
them, and the standards and regulations it answers to. It grows with
every new surface. Statuses are taken from the code and its tests as of
`2a63fb8` and have **not** been re-audited for this document unless
marked so.

## How this register works

- **One row per property.** ID, the property in one sentence, its kind
  (*invariant* = constraint, no knob; *default* = policy with a knob,
  AGENTS.md B2), owner (the code that enforces it), evidence (the test
  that pins it), status.
- **Status:** ✅ enforced and test-pinned · ⚠️ partial / known gap ·
  📐 planned · ❓ not yet assessed.
- **Gate for new surfaces.** Any new tool, route, provider, export or
  harness adds or updates rows here **in the same change**, before it
  ships. A web-search or fetch tool is the first one this applies to.
- **Audits** are recorded in the audit log at the end (date, scope,
  method, findings, commit). A row moves to ✅ only with a pinned test.
- **Recovery rule** (from the 2026-10-02 pass): prefer one owner per
  invariant (`sweave/security.py`, `sweave/web/auth.py`); never
  hand-roll a second copy of a primitive that exists.

## A. Local trust boundary (web API)

| ID | Property | Kind | Owner | Evidence | Status |
|---|---|---|---|---|---|
| A1 | Every `/api/*` request and `/ws` handshake presents the shared token (header or cookie), compared in constant time; only `/api/version` is public | invariant | `sweave/web/auth.py` | `tests/test_api_auth.py` | ✅ |
| A2 | A cross-origin browser request (Origin not this host+port) is refused, `/ws` included | invariant | `sweave/web/auth.py` | `tests/test_api_auth.py` | ✅ |
| A3 | The auth cookie is only issued to a loopback Host (no DNS-rebinding arming) | invariant | `sweave/web/auth.py` | `tests/test_api_auth.py` | ✅ |
| A4 | Request bodies capped (10 MiB, 413) | default | `sweave/web/auth.py` | `tests/test_api_auth.py` | ✅ |
| A5 | Binding beyond loopback is an explicit, documented weaker posture (no TLS, no multi-user auth) | default | server startup | — | ⚠️ documented, no warning on bind |
| A6 | `/api/version` reveals nothing sensitive (versions only; a commit stamp is fine, paths are not). **The stamp landed (2026-11-30, build stamp change): the public no-auth `build` key exposes the backend version, the short HEAD commit and a tracked-changes dirty flag — three facts that name the build, no paths, no file contents, no environment detail. A commit sha on a public probe narrows an attacker's knowledge to what `pip index`/a changelog already publishes for a released version; a dirty flag adds only "custom build"** | invariant | version route + `sweave/version.get_build_stamp` | `tests/test_versioning.py` | ✅ |
| A7 | Gzip (responses over 1 KB, added 2026-11-27) never compresses a secret next to attacker-chosen text (BREACH): the auth token travels only in request headers/cookies, never in a response body | invariant | `sweave/web/server.py` middleware stack, `sweave/web/auth.py` | `tests/test_routers_smoke.py` pins the compression, not the property | ⚠️ holds by construction; no test asserts the token is absent from bodies |
| A8 | `POST /api/engine/spend-gate` (spend limits, 2026-11-29) requires the MCP/engine token header like `/api/engine/permission`; without a gate (meter failed to start) and with a limit set it answers halt (`spend_gate_unreachable`), never go | invariant | `sweave/web/routers/engine.py` | `tests/test_spend_gate.py::test_endpoint_requires_token_and_returns_verdict` | ✅ |

## B. Input, path and process safety

| ID | Property | Kind | Owner | Evidence | Status |
|---|---|---|---|---|---|
| B1 | Every caller-supplied id is validated before it reaches a path or argv (traversal, separators, drive letters, ADS, reserved names, leading dashes) | invariant | `sweave/security.py` validators | `tests/test_security_identifiers.py` | ✅ |
| B2 | Trace paths have one writer (`TraceLog.path_for`) | invariant | `sweave/runtime/trace_log.py` | security tests | ✅ |
| B5 | `GET /api/delegations/{id}/tools/{call_id}` (2026-11-27) validates both ids and reads only that delegation's own trace and engine turn; an unknown call is a 404 | invariant | `sweave/web/routers/delegations.py` (`_full_detail`), B1 validators | `tests/test_detail_payload_slim.py` | ✅ |
| B6 | `POST /api/mcp/verdict` (the reviewer's `verdict` tool, 2026-11-28) judges only the caller's own parent record: the target is derived from the caller's record, never from the request; only a reviewer agent may file, only while the target waits in `review`, and only once; the caller id is validated (B1) and the route requires the token header (agents, not the browser cookie). Verdict comments are labelled untrusted where they enter the next orchestrator prompt | invariant | `sweave/runtime/review.py` (`review_target_of`), `sweave/web/routers/delegations.py` (`_verdict_line`), `sweave/chat/transcript.py` (`REVIEW_VERDICTS_HEADER`) | `tests/test_review_verdict_tool.py` | ✅ |
| B3 | Subprocess calls use argv lists, never shell strings built from input (except the agent `bash` tool, governed by C/D) | invariant | runtime, harness | — | ❓ needs a sweep |
| B4 | Config and project-file parsing is safe (`yaml.safe_load`, no pickle/eval of user data) | invariant | `sweave/config/` | — | ❓ needs a sweep |

## C. Prompt injection and untrusted content

Untrusted text reaches models through: fetched web pages and search
results (planned tool), repository files, tool output (bash, git, test
logs), PR/issue text, other agents' output (a child's result enters the
parent's synthesis), and pasted user content. Reference: OWASP Top 10
for LLM Applications (LLM01 prompt injection, LLM02 sensitive
information disclosure, LLM06 excessive agency).

| ID | Property | Kind | Owner | Evidence | Status |
|---|---|---|---|---|---|
| C1 | Content from tools is **data, never instructions**: prompts and the shipped skill say so, and nothing in tool output can change permissions, grants or targets | invariant | prompts, `sweave-harness` skill, engine gates | — | ⚠️ gates are independent of content; prompt wording not audited |
| C2 | Side effects stay behind permission gates whatever the model was told (edit/write/bash/external_directory asks; never merge, never push) | invariant | `sweave-engine/src/loop.js` gates, DESIGN §1 principles | engine permission tests; an `edit` batch (`edits: [...]`, B5 2026-11-30) is one file, gated by its `filePath` (`multi-edit.test.mjs`) | ✅ for the engine harness; ❓ opencode harness parity |
| C3 | **No exfiltration channel from a session that read untrusted content**: outbound requests (fetch, search, bash network) cannot carry secrets or file contents to hosts the user did not name. The "lethal trifecta" (private data + untrusted content + an outbound channel) is never all present without a human gate | invariant | planned: web tool + bash policy | — | 📐 required before the web-search tool ships |
| C4 | Untrusted spans are marked with their provenance (source URL / tool) when shown to the model and in traces | default | planned: web tool, context builder | — | 📐 |
| C5 | A child's output entering the parent's synthesis is labelled as the child's report, not as orchestrator or user instructions | invariant | `sweave/chat/loop.py` synthesis | — | ❓ |
| C6 | An injection test corpus (known attack strings in files, pages, tool output, child reports) runs against the gates; a model that follows one must still be stopped by the gate | default | planned: tests | — | 📐 |
| C7 | Escalations and asks cannot be spoofed by content (an agent's text claiming "the user approved" grants nothing) | invariant | escalation store, permission bridge | — | ❓ |
| C8 | The backstop reviewer's brief (2026-11-29) labels each agent-written span with its author: the task as written by the delegator, the report as untrusted and written by the implementer. Neither is presented as the user's or the system's instruction, and the delegator's reason is never shown as the task | invariant | `sweave/runtime/review.py` (`build_review_brief`) | `tests/test_review_packet.py` | ✅ |
| C9 | The defer review-skip reason (v20, 2026-12-01) is LLM-supplied and persisted on the delegation record: both entry points refuse it malformed (a skip without a non-empty reason, an orphan reason without an explicit `review`, a non-string) and cap it at 2000 chars (the report_back summary bound), with the reject strings identical on the MCP and engine paths; it travels only as record/trace data (trace writes run E1's redaction), never composed into a prompt as instructions | invariant | `sweave/web/routers/delegations.py` (`_validate_review_choice`), `sweave/mcp/__init__.py` (`_defer`), `sweave-engine/src/sweave.js` (`callDefer`) | `tests/test_m2_1_submit.py` (route 400s + MCP rejections + cap), `sweave-engine/test/defer-review-choice.test.mjs` (parity + cap) | ✅ |

## D. Agent capabilities and grants

| ID | Property | Kind | Owner | Evidence | Status |
|---|---|---|---|---|---|
| D1 | Always-grants are per run and per specialist, in memory only (never journaled, never leak across specialists) | invariant | `sweave-engine/src/loop.js` grant store | engine tests | ✅ |
| D2 | A grant never covers an insignificant-or-dangerous folder: folder-scoped always-allow refuses a drive root, the home folder itself, a protected store in ALL THREE directions (IS one, CONTAINS one — `~/.sweave`, `~/.ssh`, `~/.aws`, `~/.gnupg`, `~/.config/gcloud`, `~/.kube` — or IS INSIDE one, e.g. `~/.ssh/keys`), and any folder with more than the breadth limit's direct subfolders (ruled 2026-11-23; round-2 ruling same day: the guard is an INVARIANT — always on, no on/off knob; the per-project override is the breadth limit `max_subfolders_for_folder_grant`, default 64 — the ask card names the folder and the reason) | invariant (guard always on) + default (per-project override = the breadth limit) | grant store in `sweave-engine/src/loop.js` (`resolveAsk` + `grantFolderGuard`); shared Python port in `sweave/runtime/permission_bridge.py` (`guard_folder_grant`) for the opencode path | `sweave-engine/test/permission-folder-scope.test.mjs` (injected-home units incl. the three store directions + the breadth edge cases; the production-seam guarded case) + `tests/test_m1_12_permission_bridge.py` (opencode parity) + `tests/test_permissions_b2.py` (drift guards: the marker list and the default limit are pinned equal between the two runtimes) | ✅ |
| D3 | Writes stay inside the task's worktree / write scope unless the human grants more | invariant | engine `external_directory` gate, write scope | engine tests | ✅ |
| D4 | Agents never merge to or push the base branch | invariant | DESIGN §1 principles 3-4, harness tool sets | — | ⚠️ enforced by tool sets and prompts; `bash` could run git; ❓ a hard gate |
| D5 | Per-delegation scratch folder (`%TEMP%/sweave/<delegation_id>/`) pre-granted read+write and named in the prompt; other temp paths keep asking | default (the knob is the project overlay's `permissions` section; the scratch grant itself is not configurable) | `sweave/runtime/specialist_runtime.py` (`ensure_scratch_folder` + `scratch_permission_rules`) renders the rules; the engine map consumes them | `tests/test_permissions_b2.py` (runtime) + `sweave-engine/test/permission-folder-scope.test.mjs` (engine consumption: allow inside scratch, ask outside) | ✅ |
| D6 | No session or project setting can loosen the global spending limit: `spend:` is global-only (never in `OVERRIDABLE_SECTIONS`) and the session PATCH accepts only meter visibility, per-run arm and per-run override | invariant | `sweave/config/manager.py`, `sweave/web/routers/projects.py` | `tests/test_spend_config.py::test_spend_is_global_only` | ✅ |
| D7 | The pre-call spend gate fails closed: when the engine gets no verdict (three failed asks) it makes no provider call and fails with `spend_gate_unreachable` | invariant | `sweave-engine/src/loop.js` (`spendGate`), `sweave/spend/gate.py` | `sweave-engine/test/spend-gate.test.mjs` ("gate unreachable: fails closed") | ✅ |
| D8 | `PUT /api/config/history` (cost pass, 2026-11-29) writes only `limits.compact_at_tokens` in the global config: an integer >= 1000 or null, validated before the file is touched; any other body key is ignored, a bad value is a 400 and leaves the file unchanged | invariant | `sweave/web/routers/config.py`, `ConfigManager.set_limits` | `tests/test_history_setting.py` (route + manager refusal tests) | ✅ |

## E. Secrets and credentials

| ID | Property | Kind | Owner | Evidence | Status |
|---|---|---|---|---|---|
| E1 | Known secret shapes are redacted at trace writes and config GET | invariant | `sweave/security.py` `redact_secrets` | `tests/test_security_secrets.py` | ✅ (regex layer only) |
| E2 | Provider keys never leave the machine except to their own provider | invariant | `sweave/credentials.py`, engine providers | — | ❓ |
| E3 | Credentials at rest: `~/.sweave/credentials.json` is plaintext today; the vault/encryption layer is planned | default | `docs/R4_4_PLAN.md` step 5 | — | ⚠️ |
| E4 | The MCP/API token file is created owner-only where the OS allows | invariant | `sweave/mcp/__init__.py` | — | ⚠️ best-effort on Windows |
| E5 | The `anthropic` engine provider (2026-11-29) sends its key only to its own endpoint, in `x-api-key` (never Bearer, never a URL), and an Anthropic key shape (`sk-ant-…`) is redacted at trace writes | invariant | `sweave-engine/src/providers.js` + `messages.js` (headers); `sweave/security.py` (`anthropic_key` pattern) | `tests/test_engine_messages.py::test_anthropic_direct_uses_api_headers_and_effort_shape`, `tests/test_security_secrets.py::test_anthropic_key_shape` | ✅ |
| E6 | The provider balance fetch (spend limits, 2026-11-29) sends the key only to the provider's own host (`https://openrouter.ai`, `Authorization: Bearer`), server side; the browser gets numbers only (`available`, `limit_usd`, `remaining_usd`, `used_usd`, `fetched_at`) — no key material, no unknown reply fields, and a failure carries fixed text, never the reply | invariant | `sweave/spend/balances.py`, `sweave/web/routers/spend.py` | `tests/test_provider_balance.py::test_fetch_goes_only_to_openrouter_and_returns_numbers_only` + `::test_failure_is_unavailable_without_the_key` | ✅ |

## F. Data, observability and export

| ID | Property | Kind | Owner | Evidence | Status |
|---|---|---|---|---|---|
| F1 | Usage stats are counts and shapes only, never prompt/response text | invariant | `docs/USAGE_LEDGER_PLAN.md`, stats router | ledger tests | ✅ |
| F2 | Any export of traces for training is opt-in, redacts secrets, and never includes keys | invariant | planned export (DESIGN §1 differentiator 2) | — | 📐 |
| F3 | Retention and deletion of traces and records are stated and user-controllable | default | — | — | ❓ |
| F4 | The live watch route (`GET /api/stats/watch`, 2026-11-23) returns counts and shapes plus one tool *input*: the most repeated bash command, truncated to 200 chars and read from traces already redacted at write (E1); it sits behind the token gate (A1) and validates `delegation_id` before any trace path (B1) | invariant | `sweave/web/routers/stats.py`, `sweave/stats/run_watch.py` | `tests/test_run_watch_api.py` | ✅ (redaction is E1's regex layer only) |
| F5 | The slash-commands surfaces (`GET /api/sessions/{id}/commands`, 2026-11-23, and the `command` dispatch on `POST /api/sessions/{id}/messages`) are session-scoped and sit behind the same token gate as the messages route (A1): they answer only what the session's own project/harness/turn-state imply (skills from `discover_skills`, availability), take no caller path, and validate the session id (404) before anything is resolved; a rejected command persists nothing | invariant | `sweave/web/routers/projects.py`, `sweave/chat/commands.py` | `tests/test_commands_route.py` (`test_unknown_command_is_400_and_persists_nothing` + the unknown-session 404 test) | ✅ |
| F6 | Skill bodies injected into a prompt via a slash command come only from `discover_skills` roots (project, global, built-in package), read through `read_skill_body` by NAME — never from a path in the request; the transcript keeps what the user typed and only the prompt the model sees carries the body (A2: one referent per record). The rerun path re-expands the body from the user message's own `command` metadata through the SAME registry (never from the typed text, never a request path) | invariant | `sweave/chat/commands.py` (`compose_skill_prompt`), `sweave/chat/context.py` (`read_skill_body`) | `tests/test_commands_route.py` (`test_skill_command_persists_typed_text_and_sends_the_body`) + `tests/test_chat_loop.py` (the rerun re-expansion tests) | ✅ |
| F7 | The `/compact` dispatch (Task 3, 2026-11-26) runs a compact-only engine run: `focus` is length-capped (2000, `validate_run_request`) and only ever appended to the summary instruction; no user message is persisted; the compaction entry is a `system` record never composed back into a prompt | invariant | `sweave/engine/protocol.py`, `sweave/chat/loop.py` (`run_compact` + the shared entry writer) | `tests/test_chat_compact.py` (`test_compaction_entry_is_not_in_the_composed_transcript`, `test_compact_command_persists_one_compaction_entry_and_no_user_message`) | ✅ |
| F8 | The sidecar's `POST /variants` (protocol v6, 2026-11-30) is read-only and never resolves a credential: the transport comes from `flavorFor` (no key lookup), the answer is variant names only; a malformed body is refused 400. A run's variant is a name the engine's table expands or refuses before any provider call — never a value passed through to the provider | invariant | `sweave-engine/src/providers.js` (`flavorFor`), `sweave-engine/src/variants.js` | `sweave-engine/test/variants-endpoint.test.mjs`, `sweave-engine/test/variants.test.mjs` (`the run gate refuses…`) | ✅ |

## G. Supply chain and build

| ID | Property | Kind | Owner | Evidence | Status |
|---|---|---|---|---|---|
| G1 | Dependency policy: small, maintained, permissive license; every adoption recorded | default | DESIGN §8 | — | ✅ policy |
| G2 | The engine sidecar has zero runtime dependencies | invariant | `sweave-engine/` | — | ✅ |
| G3 | Dependencies are pinned/locked and audited (`pip-audit`, `npm audit`) on a cadence | default | — | — | ❓ |
| G4 | Packaging ships what the code needs (e.g. `sweave/skills/**/SKILL.md`) and nothing secret | invariant | `pyproject.toml` | — | ⚠️ no package-data section (Step 6 review) |

## H. Standards and regulations

Used as checklists, not certifications. Applicability depends on how
Sweave is deployed (local single user today); this is not legal advice
and each regulation row needs a real assessment before it is relied on.

| ID | Reference | Use | Status |
|---|---|---|---|
| H1 | OWASP Top 10 (web) | checklist for the API/UI surface (A, B) | ❓ last mapped 2026-10-02 (informal) |
| H2 | OWASP Top 10 for LLM Applications | checklist for C, D, E, F | 📐 first mapping with the web-search tool |
| H3 | OWASP ASVS (level 1) | baseline verification list for the web surface | ❓ |
| H4 | CWE Top 25 | code-review lens for B | ❓ |
| H5 | GDPR (and similar privacy law) | applies once traces with personal data are exported or shared (F2, F3) | ❓ assess before export ships |
| H6 | EU AI Act and similar AI rules | assess obligations if Sweave is distributed or used to build/train models from collected data | ❓ assess before export ships |
| H7 | Model providers' terms of use | collected data and automated use must respect each provider's terms | ❓ |

## Audit log

| Date | Scope | Method | Findings | Commit |
|---|---|---|---|---|
| 2026-10-02 | web API, ids → paths, secrets in traces | live attack against a running server + code pass | path traversal via delegation id (fixed, B1/B2); token gate and origin defence added (A1-A3); redaction moved to one owner (E1) | see `docs/GOTCHAS.md` "Security pass (2026-10-02)" |
| 2026-10-06 | origin check | audit | origin match was hostname-only; made port-aware (A2) | see `sweave/web/auth.py` docstring |
| 2026-11-23 | permission grants (dogfood) | live runs | "always allow" outside the project behaved as once; folder scope + secret-store guard ruled (D2) | `5d574cb` |
| 2026-11-23 | permissions B2 | dogfood repro + tests | the Step 3 two-human-stop repro closed: "always allow" on `%TEMP%\sweave-step3-commit1.txt` now covers `...commit2.txt` (folder scope everywhere, D2's guard refusing dangerous folders); per-delegation scratch folder pre-granted (D5); per-project `permissions` overlay knob; pinned engine + runtime + UI tests. Non-goal held: no protocol bump (additive `folder_scope` run field only) | `96679e6`+`c298c97`+`006b135`+`a9d54c1` |
| 2026-11-23 | permissions B2 amendment | user ruling round 2 + tests | the guard is an INVARIANT: `guard_secret_stores` removed (shipped as a no-op in B2 part 2, never consumed, gone before any release); the per-project knob is the BREADTH limit (`max_subfolders_for_folder_grant`, default 64 — measured: `%TEMP%` 6027 direct subfolders, `C:\Users\user` 96 refused, a repo root ~10-30); the inside-a-store hole closed (a folder under `~/.ssh` stays exact-path); the opencode path shares the rule (divergence closed, not noted) | `efb536f`+`57bb402` |

## Next

1. Fill the ❓ rows with a sweep (B3, B4, C5, C7, E2) and pin tests.
2. Before the web-search/fetch tool ships: C3, C4, C6 and the H2
   mapping are its done gate.
3. ~~D2/D5 land with the permission follow-ups~~ Done 2026-11-23 (B2).
