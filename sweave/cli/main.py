from __future__ import annotations

import asyncio
import os
from pathlib import Path

import typer
from rich.console import Console
from rich.panel import Panel
from rich.syntax import Syntax
from rich.table import Table

from sweave.config.manager import ConfigManager
from sweave.memory.backends import MemoryFactory
from sweave.router.router import RuleRouter
from sweave.tools import (
    DelegateTaskTool,
)
from sweave.workspace.manager import WorktreeManager

app = typer.Typer(
    name="sweave",
    help="Multi-agent orchestration platform with persistent specialist agents",
    add_completion=False,
)

console = Console()
config_manager = ConfigManager()


@app.callback()
def callback(
    config: Path = typer.Option(Path("config.yaml"), "--config", "-c", help="Config file path"),
):
    """Sweave - Multi-agent orchestration platform."""
    config_manager.config_path = config
    config_manager.load()


@app.command()
def run(
    task: str = typer.Argument(..., help="Task to execute"),
    agent: str = typer.Option(None, "--agent", "-a", help="Force specific agent"),
    model: str = typer.Option(None, "--model", "-m", help="Override model for this task"),
):
    """Run a task through the orchestrator."""
    config_manager.get()
    console.print(Panel(f"[bold]Task:[/bold] {task}", title="Sweave Run"))

    asyncio.run(_run_task(task, agent, model))


async def _run_task(task: str, agent_override: str | None, model_override: str | None):
    """Execute a task asynchronously."""
    # Initialize tools
    router = RuleRouter(config_manager)
    worktree_manager = WorktreeManager(config.git.worktree_base)
    delegate_tool = DelegateTaskTool(config_manager, worktree_manager)

    # Route task
    if agent_override:
        decision = router._llm_fallback(task)
        decision.agent = agent_override
        decision.model = model_override or config_manager.resolve_model(agent_override)
        console.print(f"[yellow]Forced agent:[/yellow] {agent_override}")
    else:
        decision = router.route(task)

    console.print(f"[green]Routing:[/green] {decision.agent} ({decision.model}) - {decision.reasoning}")

    # Delegate task
    result = await delegate_tool.execute(
        agent=decision.agent,
        task=task,
        model=model_override or decision.model,
    )

    if result.success:
        console.print(Panel(result.output, title=f"[green]Result from {result.agent}[/green]"))
    else:
        console.print(Panel(result.error or "Unknown error", title=f"[red]Error in {result.agent}[/red]", border_style="red"))


@app.command()
def models(
    list_: bool = typer.Option(False, "--list", "-l", help="List current models"),
    set_: str = typer.Option(None, "--set", "-s", help="Set model (format: role=model)"),
    reset: bool = typer.Option(False, "--reset", help="Reset to defaults"),
    sync: bool = typer.Option(
        False, "--sync", help="Regenerate models.yaml from models.dev + the opencode serve"
    ),
    sync_all: bool = typer.Option(
        False, "--all", help="With --sync: include the full upstream universe (213 providers)"
    ),
):
    """Manage model configuration."""
    if sync:
        _sync_models(include_all_upstream=sync_all)
    elif list_:
        _list_models()
    elif set_:
        _set_model(set_)
    elif reset:
        _reset_models()
    else:
        _list_models()


def _list_models():
    """List current model configuration (single global registry)."""
    config = config_manager.get_models()

    table = Table(title="Model Configuration")
    table.add_column("Provider", style="cyan")
    table.add_column("Models", style="green")

    for provider, provider_models in sorted(config.providers.items()):
        table.add_row(provider, ", ".join(provider_models))
    console.print(table)
    console.print(f"[green]Default: {config_manager.get_default_model()}[/green]")


def _set_model(value: str):
    """Set the global default model (accepts ``role=model`` or bare ``provider/model``)."""
    model = value.split("=", 1)[1].strip() if "=" in value else value.strip()
    try:
        config_manager.set_default_model(model)
    except ValueError as e:
        console.print(f"[red]{e}[/red]")
        return
    console.print(f"[green]Default model -> {model}[/green]")


def _reset_models():
    """Reset models to defaults."""
    # Would regenerate from models.yaml
    console.print("[yellow]Reset not yet implemented[/yellow]")


def _sync_models(include_all_upstream: bool = False):
    """Regenerate models.yaml from models.dev + a scratch opencode serve.

    models.dev is the neutral base (model ids, metadata sidecar with
    the reasoning facts); the serve overlay appends the local layer
    (custom providers, serve-only models).
    Default scope is the registry's current providers plus anything
    the serve reports (``--all`` dumps the full 213-provider
    universe). Review with ``git diff``; restart the server after.
    """
    from pathlib import Path as _Path

    from sweave.models_sync import sync_registry

    config = config_manager.get()
    registry_path = _Path(config.models.registry_path)
    try:
        report = sync_registry(
            registry_path,
            include_all_upstream=include_all_upstream,
            on_event=console.print,
        )
    except RuntimeError as e:
        console.print(f"[red]sync failed: {e}[/red]")
        return
    console.print(
        f"[green]synced {report['path']}: "
        f"{report['providers']} providers, {report['models']} rows "
        f"({report['meta_entries']} meta entries, "
        f"source={report['source']})[/green]"
    )
    console.print(f"+{report['added']} added, -{report['removed']} removed")
    excluded = report["excluded"]
    console.print(
        f"left out: {excluded['deprecated']} deprecated, {excluded['non_chat']} non-chat"
    )
    for provider, change in report["diff"].items():
        if not change["added"] and not change["removed"]:
            continue
        console.print(f"  [cyan]{provider}[/cyan]: +{len(change['added'])} -{len(change['removed'])}")
        for row in change["added"][:5]:
            console.print(f"    + {row}")
        if len(change["added"]) > 5:
            console.print(f"    + ... ({len(change['added']) - 5} more)")
        for row in change["removed"][:5]:
            console.print(f"    - {row}")
        if len(change["removed"]) > 5:
            console.print(f"    - ... ({len(change['removed']) - 5} more)")
    # NOTE (fast-track 2026-09-11): sync output is providers-only —
    # the user's default lives in config.yaml and no sync can touch
    # it, so there is no default-kept warning anymore.
    console.print("[yellow]restart the server to pick up the new registry[/yellow]")


@app.command()
def worktree(
    list_: bool = typer.Option(False, "--list", "-l", help="List worktrees"),
    clean: bool = typer.Option(False, "--clean", help="Clean merged worktrees"),
    pr: str = typer.Option(None, "--pr", help="Create PR for task (format: task_id:agent)"),
):
    """Manage git worktrees."""
    worktree_manager = WorktreeManager(config_manager.get().git.worktree_base)

    if list_:
        _list_worktrees(worktree_manager)
    elif clean:
        _clean_worktrees(worktree_manager)
    elif pr:
        _create_pr(worktree_manager, pr)
    else:
        _list_worktrees(worktree_manager)


def _list_worktrees(manager: WorktreeManager):
    """List all worktrees."""
    worktrees = manager.list_worktrees()

    table = Table(title="Active Worktrees")
    table.add_column("Path", style="cyan")
    table.add_column("Branch", style="green")
    table.add_column("Task ID", style="yellow")
    table.add_column("Agent", style="blue")

    for wt in worktrees:
        table.add_row(str(wt.path), wt.branch, wt.task_id, wt.agent_name)

    console.print(table)


def _clean_worktrees(manager: WorktreeManager):
    """Clean merged worktrees."""
    worktrees = manager.list_worktrees()
    for wt in worktrees:
        # In production, check if PR is merged
        manager.remove_worktree(wt.task_id, wt.agent_name, force=True)
    manager.prune()
    console.print(f"[green]Cleaned {len(worktrees)} worktrees[/green]")


def _create_pr(manager: WorktreeManager, value: str):
    """Create PR for a worktree."""
    if ":" not in value:
        console.print("[red]Format: task_id:agent[/red]")
        return

    task_id, agent = value.split(":", 1)
    config = config_manager.get()

    url = manager.create_pr(
        task_id=task_id,
        agent_name=agent,
        title=f"Sweave: {task_id} - {agent}",
        body=f"Automated PR from Sweave task {task_id}",
        base_branch=config.git.pr_base_branch,
        token=config.git.token,
    )

    if url:
        console.print(f"[green]PR created:[/green] {url}")
    else:
        console.print("[red]Failed to create PR[/red]")


@app.command()
def memory(
    init: bool = typer.Option(False, "--init", help="Initialize memory backend"),
    recall: str = typer.Option(None, "--recall", "-r", help="Recall memories"),
    reflect: str = typer.Option(None, "--reflect", help="Reflect on memories"),
    mode: str = typer.Option("embedded_slim", "--mode", help="Hindsight mode"),
):
    """Manage long-term memory."""
    if init:
        _init_memory(mode)
    elif recall:
        _recall_memory(recall)
    elif reflect:
        _reflect_memory(reflect)
    else:
        console.print("Use --init, --recall, or --reflect")


def _init_memory(mode: str):
    """Initialize memory backend."""
    config = config_manager.get()
    config.memory.hindsight.mode = mode  # type: ignore
    config_manager.enable_hot_reload()

    memory = MemoryFactory.create(config.memory)
    asyncio.run(_check_memory(memory))
    console.print(f"[green]Memory backend initialized: {mode}[/green]")


async def _check_memory(memory):
    """Check memory backend health."""
    healthy = await memory.health_check()
    if healthy:
        console.print("[green]Memory backend healthy[/green]")
    else:
        console.print("[yellow]Memory backend check failed[/yellow]")


def _recall_memory(query: str):
    """Recall memories."""
    config = config_manager.get()
    memory = MemoryFactory.create(config.memory)
    bank_id = config.memory.hindsight.bank_id

    results = asyncio.run(memory.recall(query, bank_id))

    if results:
        for i, mem in enumerate(results):
            console.print(Panel(mem.content, title=f"Memory {i+1}"))
    else:
        console.print("[yellow]No memories found[/yellow]")


def _reflect_memory(query: str):
    """Reflect on memories."""
    config = config_manager.get()
    memory = MemoryFactory.create(config.memory)
    bank_id = config.memory.hindsight.bank_id

    result = asyncio.run(memory.reflect(query, bank_id))
    console.print(Panel(result, title="Reflection"))


@app.command()
def route(
    task: str = typer.Argument(..., help="Task to route"),
):
    """Show routing decision for a task."""
    router = RuleRouter(config_manager)
    decision = router.route(task)

    console.print(Panel(
        f"Agent: [cyan]{decision.agent}[/cyan]\n"
        f"Model: [green]{decision.model}[/green]\n"
        f"Confidence: [yellow]{decision.confidence:.0%}[/yellow]\n"
        f"Reasoning: {decision.reasoning}",
        title="Routing Decision",
    ))


@app.command()
def rules(
    list_: bool = typer.Option(False, "--list", "-l", help="List routing rules"),
    add: str = typer.Option(None, "--add", help="Add rule (pattern|agent|model)"),
):
    """Manage routing rules."""
    if list_:
        _list_rules()
    elif add:
        _add_rule(add)
    else:
        _list_rules()


def _list_rules():
    """List routing rules."""
    routing = config_manager.get_routing()

    table = Table(title="Routing Rules")
    table.add_column("#", style="dim")
    table.add_column("Pattern", style="cyan")
    table.add_column("Agent", style="green")
    table.add_column("Model", style="yellow")

    for i, rule in enumerate(routing.routes):
        table.add_row(str(i+1), rule.pattern, rule.agent, rule.model or "-")

    table.add_row("-", f"fallback: {routing.fallback}", "-", "-")
    console.print(table)


def _add_rule(value: str):
    """Add a routing rule."""
    parts = value.split("|")
    if len(parts) < 2:
        console.print("[red]Format: pattern|agent|model[/red]")
        return

    pattern = parts[0].strip()
    agent = parts[1].strip()
    model = parts[2].strip() if len(parts) > 2 else None

    config_manager.add_routing_rule(pattern, agent, model)
    console.print(f"[green]Added rule:[/green] {pattern} -> {agent} ({model or 'default'})")


@app.command()
def doctor():
    """Check system dependencies."""
    console.print("[bold]Sweave Doctor[/bold]\n")

    checks = [
        ("Python >=3.11", True),
        ("OpenCode", _check_opencode()),
        ("Git", _check_git()),
        ("gh CLI", _check_gh()),
        ("Docker", _check_docker()),
        ("Hindsight (embedded)", _check_hindsight_embedded()),
    ]

    table = Table()
    table.add_column("Dependency", style="cyan")
    table.add_column("Status", style="green")

    for name, status in checks:
        table.add_row(name, "[green]OK[/green]" if status else "[red]FAIL[/red]")

    console.print(table)


def _check_opencode() -> bool:
    try:
        from sweave.platform import run_no_window
        result = run_no_window(["opencode", "--version"], capture_output=True)
        return result.returncode == 0
    except Exception:
        return False


def _check_git() -> bool:
    try:
        from sweave.platform import run_no_window
        result = run_no_window(["git", "--version"], capture_output=True)
        return result.returncode == 0
    except Exception:
        return False


def _check_gh() -> bool:
    try:
        from sweave.platform import run_no_window
        result = run_no_window(["gh", "--version"], capture_output=True)
        return result.returncode == 0
    except Exception:
        return False


def _check_docker() -> bool:
    try:
        from sweave.platform import run_no_window
        result = run_no_window(["docker", "--version"], capture_output=True)
        return result.returncode == 0
    except Exception:
        return False


def _check_hindsight_embedded() -> bool:
    # find_spec, not `import hindsight_client`: an availability probe
    # should not execute the package it is probing.
    from importlib.util import find_spec

    try:
        return find_spec("hindsight_client") is not None
    except (ImportError, ValueError):
        return False


@app.command()
def version():
    """Print the part + contract version matrix."""
    from sweave.version import get_build_stamp, get_version_matrix

    matrix = get_version_matrix()
    table = Table(title="Sweave versions")
    table.add_column("Part / contract", style="cyan")
    table.add_column("Version", style="green")
    for key in ("backend", "engine", "web", "engine_protocol", "delegation_schema"):
        value = matrix.get(key)
        table.add_row(key, str(value) if value is not None else "[red]unreadable[/red]")
    # Build stamp (v19): which build produced what this run measures.
    # Rendered from version.py like every other row — never computed here.
    build = get_build_stamp()
    build_text = "unreadable" if build.get("commit") is None else (
        f"{build.get('backend') or 'unreadable'} {build['commit']}"
        + (" (dirty)" if build.get("dirty") else " (clean)")
    )
    table.add_row("build", build_text)
    console.print(table)


@app.command()
def config(
    show: bool = typer.Option(False, "--show", help="Show current config"),
    validate: bool = typer.Option(False, "--validate", help="Validate config"),
):
    """Manage configuration."""
    if show:
        _show_config()
    elif validate:
        _validate_config()
    else:
        _show_config()


def _show_config():
    """Show current configuration."""
    config = config_manager.get()
    import yaml
    console.print(Syntax(yaml.safe_dump(config.model_dump(exclude_none=True)), "yaml"))


def _validate_config():
    """Validate configuration."""
    try:
        config_manager.get()
        console.print("[green]Configuration valid[/green]")
    except Exception as e:
        console.print(f"[red]Configuration invalid:[/red] {e}")


@app.command()
def web(
    host: str = typer.Option(None, "--host", help="Host to bind to"),
    port: int = typer.Option(None, "--port", help="Port to bind to"),
    reload: bool = typer.Option(False, "--reload", help="Enable auto-reload"),
):
    """Start the Sweave web server."""
    config = config_manager.get()

    bind_host = host or config.server.host
    bind_port = port or config.server.port

    console.print(Panel(
        f"[bold]Starting Sweave Web Server[/bold]\n"
        f"Host: [cyan]{bind_host}[/cyan]\n"
        f"Port: [cyan]{bind_port}[/cyan]\n"
        f"Reload: [cyan]{'enabled' if reload else 'disabled'}[/cyan]",
        title="Sweave Web",
        border_style="purple"
    ))

    # Step 4: tell in-process children (notably the sweave-engine
    # sidecar) where THIS server listens. sweave.js prefers
    # SWEAVE_API_URL over SWEAVE_HOST/PORT, so an explicit operator
    # export always wins (setdefault, never overwrite).
    os.environ.setdefault("SWEAVE_API_URL", f"http://{bind_host}:{bind_port}")

    import uvicorn
    uvicorn.run(
        "sweave.web.server:app",
        host=bind_host,
        port=bind_port,
        reload=reload,
    )


@app.command()
def harness(
    list_: bool = typer.Option(False, "--list", "-l", help="List available harnesses"),
    detect: bool = typer.Option(False, "--detect", "-d", help="Auto-detect available harnesses"),
):
    """Manage and detect available harnesses."""
    if list_ or detect:
        _list_harnesses(detect)
    else:
        _list_harnesses(False)


def _list_harnesses(detect: bool):
    """List available harnesses."""
    import asyncio

    from sweave.harness import detect_all_harnesses, get_opencode_models

    console.print("[bold]Detecting harnesses...[/bold]")
    harnesses = asyncio.run(detect_all_harnesses())

    if not harnesses:
        console.print("[yellow]No harnesses detected[/yellow]")
        console.print("Install OpenCode, Claude Code, or Codex to get started")
        return

    table = Table(title="Available Harnesses")
    table.add_column("Name", style="cyan")
    table.add_column("Display Name", style="green")
    table.add_column("Command", style="yellow")
    table.add_column("Version", style="blue")
    table.add_column("Providers", style="magenta")

    for h in harnesses:
        table.add_row(
            h.name,
            h.display_name,
            h.command,
            h.version or "unknown",
            ", ".join(h.providers) if h.providers else "unknown",
        )

    console.print(table)

    # Show OpenCode models if available
    if any(h.name == "opencode" for h in harnesses):
        models = asyncio.run(get_opencode_models())
        if models:
            console.print("\n[bold]OpenCode Models by Provider:[/bold]")
            for provider, model_list in models.items():
                console.print(f"  [cyan]{provider}:[/cyan] {', '.join(model_list)}")


def main():
    """Entry point."""
    app()


# ---------------------------------------------------------------------------
# M1.9 step 4: visibility CLI commands (log / watch / tail).
# Imported at the bottom so the @app.command decorators register
# against the same ``app`` instance defined above. (Late import to
# avoid a circular dep with the panel module's helpers.)
# ---------------------------------------------------------------------------


@app.command()
def log(delegation_id: str = typer.Argument(..., help="Delegation id to render")):
    """Pretty-render a delegation's trace JSONL.

    Sections:
    * Composed prompt (memory/whats_new/synthesis/transcript_ref/user char counts).
    * Tool timeline (callID-keyed, snapshot state per tool).
    * Tokens / cost (aggregated across step-finish parts).
    * Status timeline (queued -> running -> review | done | failed).
    """
    from sweave.web.detail_view import render_detail_view

    trace_dir = Path.home() / ".sweave" / "traces"
    detail = render_detail_view(delegation_id, trace_dir=trace_dir)
    console.print(f"[bold]Delegation {detail['delegation_id']}[/bold]")
    if detail["composed_prompt"]:
        cp = detail["composed_prompt"]
        console.print(
            Panel(
                f"memory: {cp['memory_chars']}\n"
                f"whats_new: {cp['whats_new_chars']}\n"
                f"synthesis: {cp['synthesis_chars']}\n"
                f"transcript_ref: {cp['transcript_ref_chars']}\n"
                f"user: {cp['user_chars']}",
                title="Composed prompt",
                border_style="cyan",
            )
        )
    if detail["tool_timeline"]:
        table = Table(title="Tool timeline")
        table.add_column("callID", style="cyan")
        table.add_column("tool", style="green")
        table.add_column("status", style="yellow")
        table.add_column("title", style="blue")
        for t in detail["tool_timeline"]:
            table.add_row(
                t["callID"],
                t.get("tool") or "",
                t.get("status") or "",
                t.get("title") or "",
            )
        console.print(table)
    if detail["tokens"]:
        t = detail["tokens"]
        console.print(
            Panel(
                f"input: {t['input']}\n"
                f"output: {t['output']}\n"
                f"reasoning: {t['reasoning']}\n"
                f"cost: {t['cost']}",
                title="Tokens / cost",
                border_style="magenta",
            )
        )
    if detail["status_timeline"]:
        console.print("[bold]Status timeline:[/bold]")
        for c in detail["status_timeline"]:
            console.print(f"  - {c['status']}")
    # M2.0: estimate-vs-actual (record only; the CLI has the trace but
    # no store, so estimate is null here while actual tokens still
    # project — the HTTP detail endpoint joins the record side).
    eva = detail.get("estimate_vs_actual") or {}
    est = eva.get("estimate")
    act = eva.get("actual") or {}
    act_tokens = act.get("tokens")
    act_seconds = act.get("seconds")
    if est or act_tokens or act_seconds is not None:
        est_line = (
            f"estimate: tokens={est.get('tokens')} seconds={est.get('seconds')}"
            if est
            else "estimate: (none supplied)"
        )
        if act_tokens:
            act_line = (
                f"actual: tokens in={act_tokens['input']} "
                f"out={act_tokens['output']} "
                f"reasoning={act_tokens['reasoning']} "
                f"cost={act_tokens['cost']}"
            )
        else:
            act_line = "actual: tokens=(no trace yet)"
        if act_seconds is not None:
            act_line += f" seconds={act_seconds:.1f}"
        console.print(
            Panel(
                f"{est_line}\n{act_line}",
                title="Estimate vs actual",
                border_style="green",
            )
        )
    # USAGE_LEDGER Phase 0: per-turn price line. The CLI has the trace
    # but no store/meta, so model+rates are unknown here — a
    # provider-reported trace cost still prices via the present-key
    # rule; anything else renders unpriced (same M2.0 precedent as
    # estimate; the HTTP endpoint joins model + sidecar rates).
    price = detail.get("price") or {}
    if price and price.get("source") != "none":
        if price.get("source") == "provider":
            price_line = f"price: ${price['estimated_cost']:.4f} (actual)"
        elif price.get("free"):
            price_line = "price: Free"
        else:
            price_line = f"price: ~${price['estimated_cost']:.4f} est."
        console.print(
            Panel(price_line, title="Price", border_style="cyan")
        )
    # Review Phase 1: bundle pointer line ONLY (the CLI has no
    # store, so record-side inputs are null here — same M2.0
    # precedent as estimate; the HTTP endpoint joins them). Never
    # the diff body.
    bundle = detail.get("review_bundle")
    if bundle:
        scope = bundle.get("scope") or "(unknown)"
        if bundle.get("path"):
            bundle_line = (
                f"review: scope={scope} bytes={bundle.get('bytes')} "
                f"truncated={bundle.get('truncated')} "
                f"path={bundle.get('path')}"
            )
        else:
            bundle_line = f"review: no diff captured ({scope})"
        console.print(
            Panel(bundle_line, title="Review bundle", border_style="yellow")
        )
    if not any(
        [
            detail["composed_prompt"],
            detail["tool_timeline"],
            detail["tokens"],
            detail["status_timeline"],
        ]
    ):
        console.print(
            f"[yellow]No trace for delegation {delegation_id}.[/yellow]"
        )


@app.command()
def tail(delegation_id: str = typer.Argument(..., help="Delegation id to follow")):
    """Follow a running delegation's trace JSONL.

    Streams new lines as they're appended. Press Ctrl+C to stop.
    """
    import asyncio as _asyncio

    from sweave.cli.tail import follow_trace

    path = Path.home() / ".sweave" / "traces" / f"{delegation_id}.jsonl"
    if not path.exists():
        console.print(
            f"[yellow]Trace file not found for {delegation_id}; "
            f"waiting for it to appear at {path}.[/yellow]"
        )

    async def _run():
        async for line in follow_trace(path, from_start=False):
            console.print(line)

    try:
        _asyncio.run(_run())
    except KeyboardInterrupt:
        pass


@app.command()
def watch():
    """Watch the live delegation tree.

    Polls ``GET /api/delegations`` on the running server (default
    host/port from the MCP plumbing) and prints the tree of
    delegations + statuses. Updates every second. Press Ctrl+C to stop.
    """
    import asyncio as _asyncio

    async def _one_iteration() -> int:
        """Poll once. Returns the number of delegations seen."""
        import httpx as _httpx

        from sweave.mcp import _auth_header, _sweave_base_url, _token_from_env_or_file

        base = _sweave_base_url()
        # 2026-10-02 security pass: /api/delegations requires the
        # shared MCP token.
        headers = _auth_header(_token_from_env_or_file())
        try:
            async with _httpx.AsyncClient(base_url=base, timeout=5.0) as client:
                r = await client.get("/api/delegations", headers=headers)
                if r.status_code >= 400:
                    console.print(
                        f"[red]Server returned {r.status_code} for /api/delegations[/red]"
                    )
                    return 0
                data = r.json()
                delegations = data.get("delegations") or []
                if not delegations:
                    console.print("[dim]No delegations yet.[/dim]")
                    return 0
                table = Table(title=f"Live tree ({len(delegations)} delegations)")
                table.add_column("id", style="cyan")
                table.add_column("agent", style="green")
                table.add_column("status", style="yellow")
                table.add_column("kind", style="magenta")
                for d in delegations[:20]:
                    table.add_row(
                        d.get("delegation_id", "?"),
                        d.get("agent", "?"),
                        d.get("status", "?"),
                        d.get("kind", "?"),
                    )
                console.print(table)
                return len(delegations)
        except _httpx.ConnectError:
            console.print(
                f"[yellow]No sweave server at {base}. Start the server with "
                f"`python start_server.py` first.[/yellow]"
            )
            return 0

    async def _loop():
        while True:
            await _one_iteration()
            await _asyncio.sleep(1.0)

    try:
        _asyncio.run(_loop())
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------------------
# Snapshot retention (ruling 2026-09-26)
# ---------------------------------------------------------------------------


@app.command()
def snapshots(
    project: str = typer.Argument(..., help="Project name"),
    apply: bool = typer.Option(False, "--apply", help="Actually delete (default is a dry run)"),
    budget_mb: int = typer.Option(
        None, "--budget-mb", help="Collect only until the ledger fits this many MB"
    ),
    keep_newest: int = typer.Option(50, "--keep-newest", help="Never collect the newest N"),
    min_age_h: float = typer.Option(24.0, "--min-age-h", help="Never collect younger than this"),
):
    """Inspect or collect one project's worktree snapshot ledger.

    Only snapshots no live session can still undo or redo are ever
    collectable, so this never expires an undo point. A dry run is the
    default: it prints exactly what ``--apply`` would remove.
    """
    from sweave.projects import ProjectManager
    from sweave.workspace.retention import RetentionUndecidable, plan_project_gc, run_project_gc

    pm = ProjectManager()
    pm.load()
    entry = pm.get_project(project)
    if entry is None:
        console.print(f"[red]No such project:[/red] {project}")
        raise typer.Exit(code=1)
    budget = None if budget_mb is None else int(budget_mb) * 1024 * 1024
    try:
        if apply:
            plan = plan_project_gc(
                pm, entry.path, project, byte_budget=budget,
                keep_newest=keep_newest, min_age_s=min_age_h * 3600,
            )
            result = run_project_gc(
                pm, entry.path, project, byte_budget=budget,
                keep_newest=keep_newest, min_age_s=min_age_h * 3600,
            )
        else:
            plan = plan_project_gc(
                pm, entry.path, project, byte_budget=budget,
                keep_newest=keep_newest, min_age_s=min_age_h * 3600,
            )
            result = None
    except RetentionUndecidable as undecidable:
        console.print(f"[red]Refusing to collect:[/red] {undecidable}")
        raise typer.Exit(code=1)

    usage = plan["usage"]
    console.print(
        f"[bold]{project}[/bold]: {usage['snapshots']} snapshots, "
        f"{usage['bytes'] / 1e6:.1f}MB, {plan['reachable']} reachable "
        f"(protected: a live session can still undo/redo them)"
    )
    t = Table(title="Collectable snapshots")
    t.add_column("snapshot", style="cyan")
    t.add_column("turn", style="magenta")
    t.add_column("phase", style="green")
    t.add_column("MB", style="yellow", justify="right")
    for item in plan["remove"]:
        t.add_row(
            str(item["snapshot_id"])[-12:],
            str(item["turn_id"])[-14:],
            str(item["phase"]),
            f"{item['bytes'] / 1e6:.2f}",
        )
    console.print(t if plan["remove"] else "[dim]nothing is collectable[/dim]")
    if result is None:
        console.print("[dim]dry run - pass --apply to delete[/dim]")
    else:
        console.print(
            f"[green]removed {len(result['removed'])} snapshots, "
            f"freed {result['freed_bytes'] / 1e6:.1f}MB[/green]"
        )


# ---------------------------------------------------------------------------
# Change-log authority (change-log Step 4.2)
# ---------------------------------------------------------------------------


@app.command()
def changes(
    project: str = typer.Argument(..., help="Project name"),
    do_flip: bool = typer.Option(
        False, "--flip", help="Backfill and make the change log authoritative (Phase B)"
    ),
    do_unflip: bool = typer.Option(
        False, "--unflip", help="Return the project to the copy store (Phase A)"
    ),
    accept_loss: bool = typer.Option(
        False, "--accept-loss",
        help="With --unflip: give up undo for turns the copy store never saw",
    ),
    gc: bool = typer.Option(
        False, "--gc", help="Show (or with --apply, run) the change log's retention"
    ),
    apply: bool = typer.Option(False, "--apply", help="With --gc: actually delete"),
):
    """Show or change which store answers undo for one project.

    A dry run is the default: it prints the phase, the readiness inputs, what
    a flip would backfill, and anything that blocks it. Nothing flips on its
    own; this command is the only writer besides tests.
    """
    from sweave.projects import ProjectManager
    from sweave.workspace.authority import (
        FlipRefused,
        flip,
        plan_flip,
        plan_log_gc,
        run_log_gc,
        unflip,
    )
    from sweave.workspace.retention import RetentionUndecidable

    if sum((do_flip, do_unflip, gc)) > 1:
        console.print("[red]--flip, --unflip and --gc are exclusive[/red]")
        raise typer.Exit(code=2)
    pm = ProjectManager()
    pm.load()
    try:
        if gc:
            if apply:
                done = run_log_gc(pm, project)
                console.print(
                    f"[green]dropped {len(done['dropped_sessions'])} deleted "
                    f"session log(s); {done['kept_trees']} tree(s) kept[/green]"
                )
            else:
                plan = plan_log_gc(pm, project)
                for sid in plan["drop_sessions"]:
                    console.print(f"  would drop: {sid}")
                console.print(
                    f"{len(plan['drop_sessions'])} deleted session log(s), "
                    f"{len(plan['keep_sessions'])} kept"
                )
                console.print("[dim]dry run - pass --apply to delete[/dim]")
        elif do_flip:
            report = flip(pm, project)
            console.print(f"[green]{project} is now Phase B[/green]: {report.summary()}")
        elif do_unflip:
            lost = unflip(pm, project, accept_loss=accept_loss)
            console.print(f"[green]{project} is now Phase A[/green]")
            for item in lost:
                console.print(f"  undo given up: {item}")
        else:
            console.print(plan_flip(pm, project).summary())
            console.print("[dim]dry run - pass --flip or --unflip to change it[/dim]")
    except (FlipRefused, RetentionUndecidable) as refused:
        console.print(f"[red]Refused:[/red] {refused}")
        raise typer.Exit(code=1)


# ---------------------------------------------------------------------------
# Debug inspection (read-only): session / delegation / trace.
# Replaces the throwaway per-incident scripts; logic lives in
# ``sweave.cli.debug`` (tested), commands below are thin rendering.
# ---------------------------------------------------------------------------


@app.command()
def session(
    session_id: str = typer.Argument(..., help="Session id to inspect"),
    full: bool = typer.Option(False, "--full", help="Print full message text"),
):
    """Show a session's messages (roles, tools, previews)."""
    from sweave.cli.debug import find_session, session_messages, sweave_home

    found = find_session(sweave_home(), session_id)
    if found is None:
        console.print(f"[yellow]Session {session_id} not found.[/yellow]")
        return
    project_name, data = found
    messages = session_messages(data)
    console.print(f"[bold]Session {data.get('id')} [{project_name}][/bold]")
    console.print(
        f"status={data.get('status')} "
        f"created={data.get('created_at')} messages={len(messages)}"
    )
    for m in messages:
        meta = m.get("metadata") if isinstance(m.get("metadata"), dict) else {}
        tools = meta.get("tools") if isinstance(meta.get("tools"), list) else []
        console.print(
            f"[cyan]{m.get('timestamp')}[/cyan] | {m.get('role')} "
            f"| {m.get('agent') or ''} | {len(tools)} tools"
        )
        for t in tools[:30]:
            summary = ""
            if isinstance(t, dict):
                summary = str(t.get("summary") or "")[:100]
            console.print(
                f"  [dim]{t.get('callID') if isinstance(t, dict) else '?'}[/dim] "
                f"{t.get('tool') if isinstance(t, dict) else t} {summary}"
            )
        text = m.get("content") or ""
        console.print(f"  {(text if full else text[:300]) or '(empty)'}")


@app.command()
def delegation(
    delegation_id: str = typer.Argument(..., help="Delegation id to inspect"),
    trace: bool = typer.Option(False, "--trace", help="Include trace tool rows"),
    tool_limit: int = typer.Option(20, "--tools", help="Max tool rows with --trace"),
):
    """Show a delegation record, its children, and optionally its trace."""
    import asyncio as _asyncio

    from sweave.cli.debug import find_delegation, summarize_trace, sweave_home

    home = sweave_home()
    record, children, record_dir = _asyncio.run(find_delegation(home, delegation_id))
    if record is None:
        console.print(f"[yellow]Delegation {delegation_id} not found.[/yellow]")
        if children:
            console.print(f"But {len(children)} child row(s) reference it as parent:")
        else:
            return
    else:
        table = Table(title=f"Delegation {delegation_id}")
        table.add_column("Field", style="cyan")
        table.add_column("Value", style="green")
        for key in (
            "agent", "status", "kind", "parent_task_id", "task_id",
            "branch", "worktree_path", "engine_session_id", "fix_of",
            "fix_round", "depth", "blocking", "created_at", "updated_at",
            "error",
        ):
            table.add_row(key, str(getattr(record, key, None))[:160])
        table.add_row("task", str(getattr(record, "task", ""))[:300])
        table.add_row("output", str(getattr(record, "output", "") or "")[:300])
        table.add_row("verdict", str(getattr(record, "verdict", None))[:200])
        table.add_row(
            "review_request", str(getattr(record, "review_request", None))[:200]
        )
        table.add_row("store", str(record_dir))
        console.print(table)
    if children:
        kids = Table(title=f"Children ({len(children)})")
        kids.add_column("id", style="cyan")
        kids.add_column("agent", style="green")
        kids.add_column("status", style="yellow")
        kids.add_column("branch", style="blue")
        for c in sorted(children, key=lambda r: str(getattr(r, "created_at", ""))):
            kids.add_row(
                str(getattr(c, "delegation_id", "?")),
                str(getattr(c, "agent", "?")),
                str(getattr(c, "status", "?")),
                str(getattr(c, "branch", ""))[:60],
            )
        console.print(kids)
    if trace:
        counts, rows = summarize_trace(home, delegation_id, tool_limit)
        console.print(f"[bold]Trace events ({sum(counts.values())}):[/bold] {counts}")
        if rows:
            t = Table(title=f"Tool rows (last {len(rows)})")
            t.add_column("callID", style="cyan")
            t.add_column("tool", style="green")
            t.add_column("status", style="yellow")
            t.add_column("summary", style="blue")
            for r in rows:
                t.add_row(
                    str(r["callID"])[-12:], str(r["tool"]),
                    str(r["status"]), str(r["summary"])[:120],
                )
            console.print(t)


# Entry point LAST: ``python -m sweave.cli.main`` executes the file
# top to bottom, so an earlier ``if __name__`` guard would run the
# app before the commands below register (all of log/tail/watch and
# anything appended after them silently missing from the CLI).
if __name__ == "__main__":
    main()
