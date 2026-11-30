# CLI pass and `sweave connect` — plan of record

**Status:** planned 2026-11-28, **not built** (checked 2026-11-30: no
`sweave server` / `connect` / `needs` commands in `sweave/cli/`). It was
to be built by dogfood run 3 (user ruling, 2026-11-28), but run3
(2026-11-30) was given a small measuring brief instead (the `;`-chain
item; see `docs/HARNESS_HARDENING_PLAN.md` *Progress*). Which run builds
it is open.

**Why:** the everyday work of running Sweave happens outside its CLI:
- starting and stopping the server (`start_server.py` / `stop_server.py`);
- watching a run (`scripts/watch_run.py`);
- reaching a server on another machine (a hand-typed `ssh -L`);
- answering what waits on you (the browser only).

The operator typed the same ssh/rebuild/restart lines all through runs
1 and 2. This pass brings those jobs into `sweave`, adds
`sweave connect <host>` for the "work from the laptop, run on the box"
setup, and audits the 19 commands that are already there.

## Rulings (user-locked 2026-11-28)

1. **The CLI pass is dogfood run 3.**
   - The slash-commands plan's UI task (Task 4 plus its live gate)
     moves to run 4 (`docs/superpowers/plans/2026-11-23-slash-commands-compact.md`).
   - That plan's run-2 findings are not fixed here (see Risks).
2. **`connect` is SSH-only.**
   - SSH does the authentication. The server keeps listening on the
     remote machine's loopback only. There is no new network-facing
     login and no change to `sweave/web/auth.py`.
3. **Sweave-served remote access is deferred**, and so is the user's
   proxy idea (see Deferred). `connect` is still shaped so a proxy can
   be added later: how the CLI *reaches* a server (the transport) is
   kept apart from what it *does* once connected.

## Starting point (verified against `3d02897`)

| Question | Owner today | Evidence |
|---|---|---|
| What commands exist | `sweave/cli/main.py` (typer; 19 `@app.command`s in ~1,060 lines; helpers in `cli/debug.py`, `cli/tail.py`). Entry point `sweave = "sweave.cli.main:app"` (`pyproject.toml`). | `run`, `models`, `worktree`, `memory`, `route`, `rules`, `doctor`, `version`, `config`, `web`, `harness`, `log`, `tail`, `watch`, `snapshots`, `changes`, `session`, `delegation` (+ `debug` helpers) |
| Which config a command reads | `ConfigManager`, loaded by the app callback from `--config` (default `config.yaml` **relative to the working directory**) on *every* command | `main.py` `callback()` |
| How the server is started / stopped | `start_server.py` (detached `python -m sweave.cli.main web`; writes `web.pid`, `web.log`, `web_err.log` **in the repo root**, chdir's there) and `stop_server.py` (reads `web.pid`; `taskkill /T` on Windows so serves die with it, SIGTERM elsewhere) | root scripts |
| Which home a server uses | the process's home directory (`Path.home()` / `HOME`); the dogfood server runs with `HOME=~/dogfood/home` | `~/dogfood/start.sh` on the box |
| How a client authenticates | `sweave/web/auth.py` (rows A1–A3): `X-Sweave-MCP-Token` header with the token from `<home>/.sweave/mcp_token` (`sweave.mcp.get_or_create_token`), or the `sweave_auth` cookie, which is minted only for a loopback Host. The Origin check is port-aware, so a tunnel on any local port is same-origin. | auth module docstring |
| Who already sends the header | `run.py`, `sweave log`, `scripts/watch_run.py` (`_fetch`). Each builds its own request. There is no shared CLI client. | grep `X-Sweave-MCP-Token` |
| What waits on the human | Escalations (`EscalationStore`; human audience) and records in `review`. The list route carries an `escalation` summary per row (2026-11-27). Answer: `POST /api/delegations/{id}/answer`, skip: `…/skip`, mark done: `POST /api/delegations/{id}/promote`. The UI's "Needs you" lane (`attentionReason` in `sweave-web/src/pages/children/LiveTree.tsx`) decides who appears. | `sweave/web/routers/delegations.py` |
| How a run is watched | `GET /api/stats/watch` (`sweave/stats/run_watch.py`), printed by `scripts/watch_run.py --session --base --home`; the CLI's own `sweave watch` is a separate, older tree view over `GET /api/delegations` | both files |
| Box specifics | non-interactive ssh shells do not load `~/.profile`, so `node` is missing (the box's pytest gotcha); `sweave` is installed in `~/.venv` | `docs/GOTCHAS.md` (Linux and the remote box) |

## Goal state

```text
sweave server start [--port 8100] [--host 127.0.0.1] [--home DIR]
sweave server stop|status|logs [--home DIR] [--json]
sweave connect <ssh-host> [--remote-port 8100] [--local-port N] [--remote-home DIR] [--remote-cmd CMD]
sweave needs [--all-projects] [--json]       # what waits on you, and why
sweave answer <delegation-id> "text"         # same route the UI uses
sweave done <delegation-id>                  # promote a record in review
sweave watch [--session ID]                  # tree, or the run measurement (absorbs watch_run.py)
```

All client commands take `--base URL` and `--home DIR` and go through
one client.

## Tasks

Task 1 comes first; the others build on its client. Tasks 2, 3 and 4
touch separate files and can run in parallel. Task 5 needs Task 2.
Task 6 comes last.

### Task 1 — One CLI client (the owner of "how the CLI reaches a server")

- **Create** `sweave/cli/client.py`:
  - `resolve_target(base, home) -> Target(base_url, token)`. Order:
    1. `--base`, then `SWEAVE_API_URL`, then the config's server host/port.
    2. The token from `SWEAVE_MCP_TOKEN`, then `<home or ~>/.sweave/mcp_token`.
  - Small `get` / `post` helpers over `urllib` (no new dependency). The
    header is always sent. Errors become one-line messages naming the
    URL and the HTTP status.
- **Move** `run.py`, `sweave log` and `scripts/watch_run.py` onto it,
  so there is one copy of the header logic.
- **The token never goes on a command line or into a log line.**
- **Gate:** unit tests for the resolution order and for a 401 →
  readable error (against a stub server, not a real one).

### Task 2 — `sweave server start|stop|status|logs`

- **Create** `sweave/cli/server.py`. Move the logic of
  `start_server.py` / `stop_server.py` into it.
- **Root scripts:** they become three-line shims that call the new code
  with the same arguments, because `~/dogfood/start.sh`, `AGENTS.md`
  and habits use them.
- **Where the files go:**
  - The pid and log files move to `<home>/.sweave/server/` (`web.pid`,
    `web.log`, `web_err.log`).
  - Evidence for the default: the repo-root location ties a server to a
    checkout. The dogfood worktree and the main clone each had their
    own `web.pid`, and two servers on one home would fight over neither.
    The home is what a server *is*.
  - Evidence that would change it: a need for two servers on one home.
  - `stop`, `status` and `logs` also read a legacy repo-root `web.pid`,
    so a server started by the old script can still be stopped.
- **`--home`:** sets the child's `HOME` (and `USERPROFILE` on Windows),
  exactly as `start.sh` does by hand.
- **`status`:** pid alive plus `GET /api/version` (public), with the
  commit if the route reports it. `--json` prints
  `{running, pid, port, home, version}`.
- **`stop`:** keeps the tree kill on Windows (the orphaned-serves leak,
  2026-09-10).
- **Gate:**
  - Tests with a fake server process (a short Python script) for
    start → status → stop and for the stale pid.
  - These spawn processes, so the file goes in `INTEGRATION_FILES`
    (`tests/tiers.py`).
  - No wall-clock margins: wait on a condition with a deadline.

### Task 3 — `sweave needs | answer | done`

- **`needs`:** reads `GET /api/delegations` and lists the records that
  wait on the human. Each entry shows:
  - the reason ("asks a question" / "asks permission" / "waiting for
    you to mark it done");
  - the agent;
  - the brief's first line;
  - the question.
- **One rule, not a second copy:** the reason is computed by a Python
  `attention_reason(row)` in `sweave/runtime/` (or next to the list
  route). The list route returns it as `attention_reason` on each row,
  and the UI's `attentionReason` is replaced by that field, so the
  server decides and the UI and CLI only show it. (A3: one owner, two
  projections. The UI change is in scope for this task.)
- **`answer` and `done`:** call the existing routes. There is no new
  route and no new capability: the CLI holds the same token the UI's
  cookie stands for.
- **Defaults:** `needs` defaults to all projects. A terminal has no
  "active project"; a flag narrows it.
- **Gate:**
  - Python tests for `attention_reason`, with the same cases as the UI
    tests in `LiveTree.filters.test.tsx`: question, permission,
    orchestrator-audience question excluded, review.
  - A CLI test against a TestClient-backed stub.
  - The vitest suite still passes with the UI reading the field.

### Task 4 — `sweave watch [--session ID]`

- **Without `--session`:** today's tree view.
- **With `--session`:** `scripts/watch_run.py`'s measurement loop (its
  `RunWatcher` class moves to `sweave/stats/` or `sweave/cli/`). The
  script stays as a shim, because `AGENTS.md` "Dogfooding" names it.
  Update that line to the new command.
- **Gate:** the existing `watch_run` tests pass against the moved code
  unchanged, apart from import paths.

### Task 5 — `sweave connect <ssh-host>`

**Shape:**
- A `Transport` interface: `ensure_server()`, `fetch_token()`,
  `open_forward(local_port) -> handle`, `close()`.
- `SshTransport` implements it with the system `ssh` binary (OpenSSH,
  present on Windows 10+ and Linux), argv lists only (B3).
- The proxy (Deferred) would be a second `Transport`.

**Flow:**
1. `ssh <host> -- <remote-cmd> server status --json --home <remote-home>`.
   - The remote command runs through a login shell (`bash -lc`) by
     default, so the box's `~/.profile` (node) is loaded.
   - `--remote-cmd` defaults to `sweave`.
2. If the server is not running: `… server start --port <remote-port>`,
   then poll `status` until it is up or a deadline passes.
3. Fetch the token over the same SSH channel and **hold it in memory
   only**: never on disk, never in argv, never printed.
   - It is needed only so `connect` can check the forwarded server with
     the header.
   - The browser gets its cookie from the loopback Host itself.
4. Open `ssh -N -L 127.0.0.1:<local>:127.0.0.1:<remote>` with
   `ExitOnForwardFailure=yes` and `ServerAliveInterval=30`.
   - `--local-port` defaults to the remote port. If that port is taken
     locally, pick a free one and say so.
5. Check `GET /api/version` through the forward, then print
   `Sweave on <host> → http://127.0.0.1:<local>`.
6. Stay in the foreground.
   - If the ssh child exits (sleep, network drop), reconnect with
     backoff (1 s, 2 s, 5 s, then 10 s) and print one line per
     reconnect.
   - Ctrl-C closes the forward and leaves the remote server running.

**Rules:**
- The local end binds `127.0.0.1` only. A non-loopback `--local-host`
  is refused: a tunnel open to the LAN would be Sweave-served remote
  access by the back door.
- No new config file. Host, user and key come from the user's ssh
  config, since `<ssh-host>` can be any alias defined there.

**Gate:**
- Tests with a **fake `ssh` executable** (a Python script on `PATH`
  that answers `status`/`start`/token and runs a local TCP forwarder)
  covering:
  - server already up;
  - server started;
  - local port taken;
  - the ssh child dies once (it reconnects);
  - a non-loopback local host is refused;
  - the token never appears in argv (the fake ssh records its argv).
- `INTEGRATION_FILES`.

### Task 6 — Audit and tidy the existing commands; docs

- **Inventory table** of the 19 commands: what each does, whether it
  still works against today's server, and keep / fix / fold /
  propose-removal.
  - **Do not delete a command:** a removal is the user's call. List it
    under "Proposed removals" in the run report.
- **Split `main.py` by area** (server, inspect, config/models, memory,
  workspace), keeping every command name and flag unchanged.
- **Consistent flags:** `--home` / `--base` on every client command;
  `--json` on `server status` and `needs`.
- **Config loading:** the app callback loads `config.yaml` from the
  working directory on every command. Make that lazy for commands that
  do not read config (`server`, `connect`, `needs`, `answer`, `done`),
  so they work from any directory.
- **Docs, in the same change:**
  - `AGENTS.md` "Running & testing" and "Dogfooding" (the new commands;
    the shims still work).
  - `DESIGN.md` §4 (a CLI row).
  - `docs/GOTCHAS.md` (anything that bit).
  - `docs/SECURITY_PLAN.md` rows (below).
  - **The shipped skill `sweave/skills/sweave-harness/SKILL.md`**
    (user requirement, 2026-11-28): it is what agents read about
    Sweave itself, so it must describe the CLI as it is after this
    pass. That means which commands an agent may use to inspect state
    (`sweave delegation <id>`, `sweave session <id>`, `sweave log`,
    `sweave needs`) instead of reading state files (run-2 finding 2
    dug through `escalations/*.json`), and which it must not use
    (`answer`, `done`, `server stop`, and `connect` are the human's).
    Extend the drift guard in `tests/test_engine_context.py` so the
    skill's command list is checked against the CLI's registered
    commands.

## Security register rows (same change, AGENTS.md)

| Proposed ID | Property | Kind | Pinned by |
|---|---|---|---|
| A8 | `sweave connect` binds its local forward to loopback only and refuses another local host | invariant | Task 5 test |
| A9 | The CLI never puts the auth token in argv, a log line or a file of its own; `connect` holds the remote token in memory only | invariant | Task 1 + Task 5 tests (the fake ssh records argv) |
| B7 | `sweave server` pid/log paths are derived from the home, never from request or remote input; `connect` passes host and options as argv, never through a shell string built on the local side | invariant | Task 2 + Task 5 tests |

## Explicit non-goals

- Sweave-served remote access (a network-facing login, TLS), and the
  proxy (Deferred).
- A connection-profiles file, shell completion, a Windows service or
  systemd unit, auto-start at login.
- Answering a *permission* ask from the CLI in a way the UI cannot.
  `answer` is exactly the UI's route.
- Changing `auth.py`, the token's location or the cookie rules.
- Fixing the slash-commands run-2 findings (reviewer verdict hand-back,
  review cost). Those stay in that plan.

## Review focus

1. **The token stays out of argv and output.** Grep the diff for every
   place it is read. The fake ssh's argv log must not contain it.
2. **`stop` keeps the Windows tree kill.** A regression brings back the
   orphaned-serves leak.
3. **`needs` and the UI agree.** One `attention_reason`, served by the
   list route. No second copy left in TypeScript.
4. **The legacy `web.pid` still stops** a server started by the old
   script.
5. **Reconnect does not stack forwards.** One ssh child at a time;
   the old one is reaped before the next starts.
6. **Command names and flags unchanged by the split.** Help-text
   snapshot before and after.

## Risks

- **Run-2 finding 1 is fixed on master (2026-11-28); finding 4 is
  open.**
  - Finding 1: the reviewer now files a `verdict`, which starts the fix
    round itself and reaches the next orchestrator turn. Run 3 is the
    first live test of it: record whether the reviewer used `verdict`
    and whether the fix round ran.
  - Finding 4: the reviewer spent ~70% of run 2's input and the weekly
    budget. Run 3 is larger (six tasks), so it may hit the limit before
    it finishes. The review-cost question (and the orchestrator's long
    solo exploration, run-2 finding 3) is with the user
    (`docs/DOGFOOD_OPEN_QUESTIONS.md`). If it is not settled before
    launch, split run 3 into 3a (Tasks 1–4) and 3b (Tasks 5–6).
- **Process tests on Windows and Linux.** The fake server and fake ssh
  must work on both. The repo is Windows-first, and the run happens on
  the Linux box.
- **ssh on Windows.** OpenSSH's `-N -L` behaves the same, but
  Ctrl-C/child cleanup differs. The live gate below is run from the
  Windows laptop.
- **xdist.** No wall-clock assertions. Reconnect tests use an injected
  backoff (zero delays).

## Live gate (operator, after run 3 is cherry-picked)

From the Windows laptop, against an SSH host the user provides
(`<host>` below; the box `ns564357` stops after 2026-11-29, so the gate
no longer names it). The host needs Sweave installed and a home to
serve from:
1. `sweave connect <host> --remote-home <home> --remote-port 8100`
   with the remote server stopped. It starts it, prints the URL, and the
   Children page loads.
2. Drop the network (or kill the ssh child). It reconnects and the page
   recovers.
3. Ctrl-C. The forward is gone and the remote server is still running
   (`ssh <host> sweave server status --home <home>`).
4. `sweave needs` on the host lists the same records as the UI's
   "Needs you" lane.

Record the results here and in `PROJECT_STATE.md`.

Operator measurement for run 3 (beyond the usual rows;
`docs/DOGFOOD_OPEN_QUESTIONS.md`):
- the orchestrator's steps and input before its first `defer` (Q2,
  ruled "measure first");
- the reviewer's per-step input curve and re-read split, done the same
  way as for trace `2de699f7e17f` (Q1 baseline).

## Run 3 brief (to the orchestrator, as a user would write it)

> Please build the CLI pass in `docs/CLI_PLAN.md`: Tasks 1 to 6, in the
> order the plan gives (Task 1 first; 2, 3 and 4 can go in parallel).
> Each task has its own commit with `Question:` and `Owner:` lines. Keep
> every existing command name and flag working. If a command looks dead,
> list it as a proposed removal instead of deleting it. When you're done,
> tell me which gates you ran and what's left.

Measure with
`sweave watch --session <id>` (or `scripts/watch_run.py` until Task 4
lands). Compare it in the same table shape as runs 1 and 2 (steps,
input, cache share, time, tools, `bash`, compactions, asks, how it
ended, human stops).

## Deferred: Sweave-served remote access and a proxy (user, 2026-11-28)

Raised by the user while planning this pass. Recorded so the design
keeps room for it; not to be built until the auth/remote ruling.

The idea:
- A relay in front of one or more Sweave servers does login, TLS and
  access rules.
- It forwards to servers that still listen only on loopback.
- Possible gains: one address for several boxes, phone access, a
  non-SSH sign-in (device token or single sign-on), and one place to
  audit who connected.

What this plan does for it: the `Transport` seam (Task 5) and the
single client (Task 1). A proxy becomes a second transport and a
different base URL plus credential; `needs`, `answer`, `watch` and
`connect`'s output do not change.

Open questions for that ruling:
- Is the relay part of Sweave or an external tool (Tailscale,
  Cloudflare Tunnel)?
- One user or several?
- What a remote viewer may do: read-only, or answer and approve?

## Execution log

*(empty: run 3 has not started)*
