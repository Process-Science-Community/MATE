"""CLI entry point - `mate-api` script (declared in pyproject.toml).

Currently a thin wrapper around uvicorn so the API can be launched without
remembering the full module path. Heavier subcommands (db migrate, module
sync, etc.) land alongside the relevant phases.
"""

from __future__ import annotations

import argparse
import sys

import uvicorn
from uvicorn.main import STARTUP_FAILURE

from mate.api.config import get_settings
from mate.api.shutdown import set_shutdown_probe


def main() -> None:
    parser = argparse.ArgumentParser(prog="mate-api")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reload", action="store_true")
    parser.add_argument(
        "--uds",
        metavar="PATH",
        help="Serve on this Unix socket instead of host/port (multi-process test harness).",
    )
    args = parser.parse_args()
    if args.uds and args.reload:
        parser.error("--uds cannot be combined with --reload")
    # API_GRACEFUL_SHUTDOWN_S (03-bus §3.9): k8s sets 60, inside the pod's
    # terminationGracePeriodSeconds; SSE drain frames go out well before it.
    grace_s = get_settings().api_graceful_shutdown_s

    # Reload mode runs the app inside a reloader-managed subprocess, so a Server
    # built here isn't the one serving requests - keep the string form and leave
    # the shutdown probe unregistered (SSE falls back to the grace timeout).
    if args.reload:
        uvicorn.run(
            "mate.api.main:app",
            host=args.host,
            port=args.port,
            reload=True,
            timeout_graceful_shutdown=grace_s,
        )
        return

    # Prod: own the Server so SSE streams can poll `should_exit` and self-close
    # during the connection-drain phase, before the grace timeout force-cancels
    # them (which otherwise dumps a CancelledError ASGI traceback on shutdown).
    config = uvicorn.Config(
        "mate.api.main:app",
        host=args.host,
        port=args.port,
        uds=args.uds,
        timeout_graceful_shutdown=grace_s,
    )
    server = uvicorn.Server(config)
    set_shutdown_probe(lambda: server.should_exit)
    server.run()
    # `Server.run()` returns normally when the lifespan startup fails (DB down,
    # MODULES_REQUIRED unmet): the exit code must say so, or a supervisor (k8s,
    # the compose restart policy, the migrate-then-serve CMD) sees a clean exit.
    # uvicorn.run() does the same check; owning the Server means doing it here.
    if not server.started:
        sys.exit(STARTUP_FAILURE)


if __name__ == "__main__":
    main()
