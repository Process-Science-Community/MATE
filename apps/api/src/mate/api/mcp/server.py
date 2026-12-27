"""The Mate MCP server: full-platform tools over a user's process-mining data.

Every call resolves the caller from the authenticated :class:`MCPPrincipal`
that [auth.MCPAuthMiddleware](auth.py) stashed on the ASGI scope - ``user_id``
is never a tool argument, so a token only ever acts as its owner (the platform
tenant invariant). Tool bodies live in :mod:`mate.api.mcp.toolsets` (one module
per toolset) and share :mod:`mate.api.mcp.core` for authz/guard/limits; this
module owns the FastMCP instance and performs the one-time registration of the
enabled toolsets. Raw event rows are never exposed - reads are aggregates and
curated module outputs only (the MCP data wall).
"""

from __future__ import annotations

from typing import Any, cast

from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import Tool

from mate.api.auth import ADMIN_ROLE
from mate.api.mcp.auth import SCOPE_PRINCIPAL_KEY, MCPPrincipal
from mate.api.mcp.core import MCP_SERVER_VERSION
from mate.api.mcp.governance import mcp_read_only
from mate.api.mcp.registry import ToolSpec, all_tool_specs, register_enabled
from mate.api.mcp.scopes import SCOPE_ADMIN

_INSTRUCTIONS = (
    "The authenticated user's Mate process-mining workspace. Start with list_processes; an "
    "id from it is the log_id of every other tool. list_modules shows the analyses for a "
    "log, get_process_overview what is already computed, get_module_output one analysis in "
    "full (it starts one that has not run: wait_for_job, then call again). Shortcuts: "
    "get_process_model, get_bottlenecks, get_conformance, get_drifts. Counts straight from "
    "the log: get_activities, get_variants, get_data_quality; there `*_pct` is a share from 0 "
    "to 1. A committed filter (`active_filter`) applies to all of these, not to the counts in "
    "list_processes and get_process. get_result_method says how a "
    "result was produced, with a citation. "
    "Answers are limited to 40 KB: `truncated: true` comes with `omitted`, whose `path` and "
    "`next_offset` fetch the rest. Destructive tools only show a preview without "
    "confirm=true. Raw event rows are never returned."
)


def _may_use(spec: ToolSpec, caller: MCPPrincipal, *, read_only: bool) -> bool:
    if spec.write and read_only:
        return False
    if spec.scope is None:
        return True
    if spec.scope not in caller.scopes:
        return False
    return spec.scope != SCOPE_ADMIN or (
        caller.auth_type == "oauth" and ADMIN_ROLE in caller.user.roles
    )


def _compact_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """A tool's arguments without what pydantic adds to them: a title made from the name,
    and "or null, default null" for what is optional because it is not ``required``. Every
    client loads the tool list into its context."""
    out = {key: value for key, value in schema.items() if key != "title"}
    properties: dict[str, Any] = {}
    for name, spec in cast("dict[str, dict[str, Any]]", schema.get("properties", {})).items():
        prop = {key: value for key, value in spec.items() if key != "title"}
        if "default" in prop and prop["default"] is None:
            del prop["default"]
            options = [o for o in prop.pop("anyOf", []) if o != {"type": "null"}]
            prop |= options[0] if len(options) == 1 else {"anyOf": options} if options else {}
        properties[name] = prop
    return {**out, "properties": properties}


class MateMCP(FastMCP):
    async def list_tools(self) -> list[Tool]:
        """Only what this token can use. Not a permission check: a hidden tool that is
        called anyway answers ``[scope_missing]`` (``core.authz``)."""
        tools = [
            tool.model_copy(update={"inputSchema": _compact_schema(tool.inputSchema)})
            for tool in await super().list_tools()
        ]
        context = self.get_context()
        try:
            request = context.request_context.request
        except ValueError:  # outside a request, e.g. a test
            return tools
        caller = request.scope.get(SCOPE_PRINCIPAL_KEY) if request is not None else None
        if not isinstance(caller, MCPPrincipal):
            return []
        read_only = await mcp_read_only()
        usable = {s.name for s in all_tool_specs() if _may_use(s, caller, read_only=read_only)}
        return [tool for tool in tools if tool.name in usable]


# ``streamable_http_path="/"`` so the app serves at its mount root; FastMCP's
# default ("/mcp") would double-prefix to /mcp/mcp when mounted at /mcp.
#
# The SDK's DNS-rebinding protection defaults to a localhost-only Host
# allowlist - behind the prod proxy every request carries the public hostname
# and would 421. Host/Origin trust is owned by our own layer instead:
# MCPAuthMiddleware enforces the Origin allowlist + bearer auth on every
# request, and OAuth discovery URLs never derive from the Host header.
mcp = MateMCP(
    "Mate",
    instructions=_INSTRUCTIONS,
    streamable_http_path="/",
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
)

# Without it the handshake names the version of the MCP library as Mate's.
mcp._mcp_server.version = MCP_SERVER_VERSION  # pyright: ignore[reportPrivateUsage]

# register_enabled imports the toolset modules (collecting every spec) and
# registers the enabled ones - exactly once for this process.
register_enabled(mcp)

# Back-compat aliases: tests + external imports use `server.<tool>`.
from mate.api.mcp.toolsets.analysis import (  # noqa: E402
    get_bottlenecks,
    get_conformance,
    get_drifts,
    get_module_output,
    get_process_model,
    get_process_overview,
    list_modules,
    module_output_resource,
)
from mate.api.mcp.toolsets.meta import get_server_info, whoami  # noqa: E402
from mate.api.mcp.toolsets.processes import (  # noqa: E402
    list_processes,
    processes_resource,
)


def build_mcp_app():
    """Build the streamable-HTTP ASGI app (also creates ``mcp.session_manager``)."""
    return mcp.streamable_http_app()


__all__ = [
    "MCP_SERVER_VERSION",
    "build_mcp_app",
    "get_bottlenecks",
    "get_conformance",
    "get_drifts",
    "get_module_output",
    "get_process_model",
    "get_process_overview",
    "get_server_info",
    "list_modules",
    "list_processes",
    "mcp",
    "module_output_resource",
    "processes_resource",
    "whoami",
]
