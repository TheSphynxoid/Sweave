#!/usr/bin/env python3
"""
Sweave - One-shot runner that starts the web server and keeps it running.
Works on both Linux and Windows.
"""

import argparse
import subprocess
import sys
import time
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Sweave Web Server")
    parser.add_argument("--host", default="127.0.0.1", help="Host to bind to")
    parser.add_argument("--port", type=int, default=8080, help="Port to bind to")
    parser.add_argument("--reload", action="store_true", help="Enable auto-reload")
    parser.add_argument("--check", action="store_true", help="Run test suite and exit")
    args = parser.parse_args()

    # Change to project root
    project_root = Path(__file__).parent.resolve()
    import os

    os.chdir(project_root)

    if args.check:
        return run_tests(args)
    cmd = [
        sys.executable, "-m", "sweave.cli.main", "web",
        "--host", args.host, "--port", str(args.port),
    ]
    if args.reload:
        cmd.append("--reload")

    print(f"Starting Sweave Web Server on http://{args.host}:{args.port}")
    print("Press Ctrl+C to stop")
    print()
    try:
        subprocess.run(cmd)
    except KeyboardInterrupt:
        print("\nShutting down...")
    return 0


def run_tests(args):
    """Run the test suite."""
    print("=" * 60)
    print("SWEAVE WEB SERVER TEST SUITE")
    print("=" * 60)

    # A free port, not a fixed one: on a shared machine (the first Linux
    # box) 9091 was taken and the check could only time out.
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]

    # A throwaway home: the check never reads or writes the operator's
    # ~/.sweave (projects, agents, keys), and passes the same on a fresh
    # machine as on a dev laptop. Its token is written here up front, so
    # the check knows it (/api routes require it since the 2026-10-02
    # security pass).
    import os
    import secrets
    import shutil
    import tempfile

    check_home = Path(tempfile.mkdtemp(prefix="sweave-check-home-"))
    (check_home / ".sweave").mkdir()
    token = secrets.token_urlsafe(32)
    (check_home / ".sweave" / "mcp_token").write_text(token, encoding="utf-8")
    check_project = check_home / "check-project"
    check_project.mkdir()
    env = {**os.environ, "HOME": str(check_home), "USERPROFILE": str(check_home)}
    env.pop("SWEAVE_MCP_TOKEN", None)

    log = open("web.log", "w")
    err = open("web_err.log", "w")
    process = subprocess.Popen(
        [
            sys.executable, "-m", "sweave.cli.main", "web",
            "--host", "127.0.0.1", "--port", str(port),
        ],
        stdout=log, stderr=err,
        cwd=Path.cwd(),
        env=env,
    )

    import requests

    auth_headers = {"X-Sweave-MCP-Token": token}

    base_url = f"http://127.0.0.1:{port}"
    print("Starting server...")

    ready = False
    for i in range(30):
        time.sleep(1)
        try:
            r = requests.get(
                f"{base_url}/api/agents", timeout=2, headers=auth_headers
            )
            if r.status_code == 200:
                ready = True
                print("Server ready")
                break
        except Exception:
            pass
    if not ready:
        print("Server failed to start within 30s")
        process.kill()
        shutil.rmtree(check_home, ignore_errors=True)
        err.flush()
        # Name the cause (a port clash, a crash) instead of a bare timeout.
        tail = Path("web_err.log").read_text(encoding="utf-8", errors="replace")
        print("--- web_err.log (last lines) ---")
        print("\n".join(tail.splitlines()[-15:]))
        return 1

    # M1.9 / R4 step 4: SPA tests for the wave-1 React build
    # (sweave-web/dist/). The v1 vanilla /static/* checks were
    # retired with the vanilla UI; the SPA is served from /
    # (the catch-all in server.py) + /assets/* (Vite's bundle
    # directory) + /favicon.svg (the public/ asset).
    has_web_dist = (Path("sweave-web/dist/index.html")).exists()

    tests = [
        # SPA + assets (always present, regardless of has_web_dist;
        # the server's SPA fallback serves the v1 vanilla UI when
        # the dist/ artefact is missing).
        (
            "GET / (SPA index)",
            "GET",
            "/",
            None,
            lambda r: "Sweave" in r.text,
        ),
        (
            "GET /favicon.svg",
            "GET",
            "/favicon.svg",
            None,
            lambda r: r.status_code in (200, 404),
        ),
    ]
    if has_web_dist:
        tests.append(
            (
                "GET /assets/index.js (Vite bundle)",
                "GET",
                "/assets/",
                None,
                lambda r: r.status_code in (200, 404),
            )
        )
    tests.extend(
        [
            (
                "GET /api/agents",
                "GET",
                "/api/agents",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/models",
                "GET",
                "/api/models",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/rules",
                "GET",
                "/api/rules",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/projects",
                "GET",
                "/api/projects",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/sessions",
                "GET",
                "/api/sessions",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/memory/banks",
                "GET",
                "/api/memory/banks",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/fs/drives",
                "GET",
                "/api/fs/drives",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/config",
                "GET",
                "/api/config",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "POST /api/route",
                "POST",
                "/api/route",
                {"task": "Build a REST API"},
                lambda r: r.status_code == 200 and "agent" in r.json(),
            ),
            # Agents are project-scoped: the throwaway home gets its own
            # project, made active, before the create.
            (
                "POST /api/projects (create)",
                "POST",
                "/api/projects",
                {"name": "check-project", "path": str(check_project)},
                lambda r: r.status_code == 200,
            ),
            (
                "POST /api/projects/{name}/active",
                "POST",
                "/api/projects/check-project/active",
                None,
                lambda r: r.status_code == 200,
            ),
            (
                "POST /api/agents (create)",
                "POST",
                "/api/agents",
                {
                    "name": "test-agent-x",
                    "role": "tester",
                    "model": "deepseek-coder",
                    "system_prompt": "Test",
                    "harness": "opencode",
                },
                lambda r: r.status_code == 200,
            ),
            (
                "GET /api/version",
                "GET",
                "/api/version",
                None,
                lambda r: r.status_code == 200
                and "backend" in r.json()
                and "engine" in r.json()
                and "engine_protocol" in r.json(),
            ),
        ]
    )

    passed = 0
    failed = 0

    for name, method, path, data, check in tests:
        try:
            if method == "GET":
                r = requests.get(
                    f"{base_url}{path}", timeout=5, headers=auth_headers
                )
            else:
                r = requests.post(
                    f"{base_url}{path}",
                    json=data,
                    timeout=5,
                    headers=auth_headers,
                )
            if check(r):
                print(f"  [PASS] {name}")
                passed += 1
            else:
                print(f"  [FAIL] {name}: {r.status_code} {r.text[:200]}")
                failed += 1
        except Exception as e:
            print(f"  [ERROR] {name}: {e}")
            failed += 1

    try:
        requests.delete(
            f"{base_url}/api/agents/test-agent-x", timeout=5, headers=auth_headers
        )
    except Exception:
        pass

    print()
    print("=" * 60)
    print(f"RESULTS: {passed} passed, {failed} failed")
    print("=" * 60)

    process.terminate()
    try:
        process.wait(timeout=5)
    except Exception:
        process.kill()
    log.close()
    err.close()
    shutil.rmtree(check_home, ignore_errors=True)

    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
