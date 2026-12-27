"""Meta toolset: server identity + caller identity. Always enabled.

Neither tool returns process data, so neither requires a scope or egress
consent - they only describe the token and the server contract.
"""

from __future__ import annotations

from typing import Any

from mate.api.mcp.core import MCP_SERVER_VERSION, MCPContext, guarded, principal
from mate.api.mcp.registry import mcp_resource, mcp_tool


@mcp_tool(toolset="meta", scope=None, idempotent=True)
async def get_server_info(ctx: MCPContext) -> dict[str, Any]:
    """Server version, enabled toolsets, read-only state and your token's scopes."""
    p = principal(ctx)

    async def _impl() -> dict[str, Any]:
        from mate.api.mcp.governance import mcp_read_only
        from mate.api.mcp.registry import registered_toolsets

        return {
            "name": "Mate",
            "version": MCP_SERVER_VERSION,
            "auth_type": p.auth_type,
            "scopes": list(p.scopes),
            "toolsets": list(registered_toolsets()),
            "read_only": await mcp_read_only(),
        }

    return await guarded(p, "get_server_info", {}, _impl())


@mcp_tool(toolset="meta", scope=None, idempotent=True)
async def whoami(ctx: MCPContext) -> dict[str, Any]:
    """The authenticated account this token acts as."""
    p = principal(ctx)

    async def _impl() -> dict[str, Any]:
        return {
            "user_id": p.user.id,
            "email": p.user.email,
            "name": p.user.name,
            "preferred_username": p.user.preferred_username,
            "auth_type": p.auth_type,
            "token_id": p.token_id,
            "scopes": list(p.scopes),
        }

    return await guarded(p, "whoami", {}, _impl())


@mcp_resource("mate://docs/usage", toolset="meta")
async def usage_docs() -> str:
    """How to drive this server, for agent consumption."""
    return (
        "Mate MCP server usage\n"
        "=====================\n"
        "1. list_processes: an id from it is the log_id of every other tool.\n"
        "2. list_modules(log_id): the analyses, whether they work on the log, run_status.\n"
        "3. get_process_overview: what is already computed, shortened.\n"
        "   get_module_output: one analysis in full. If it has not run yet it is started\n"
        "   and the answer is [conflict] with a job id: wait_for_job, then call again.\n"
        "4. get_activities, get_variants, get_data_quality, get_time_bounds: from the log.\n"
        "5. get_result_method: versions, data revision, settings and a citation for a\n"
        "   result. Give it with any figure that goes into a report.\n"
        "\n"
        "Size: an answer has at most 40 KB and is always valid JSON. truncated=true comes\n"
        "with omitted=[{path, next_offset, total}]. get_module_output, get_module_results\n"
        "and get_module_output_data take path and offset and return that part. Lists with\n"
        "next_cursor go on with cursor.\n"
        "\n"
        "Changes: the tool list shows only what your token may use. Destructive tools\n"
        "return a preview and change nothing without confirm=true.\n"
        "\n"
        "Errors start with a stable [code]: not_found, forbidden, conflict, invalid,\n"
        "rate_limited, timeout, read_only, consent_required, scope_missing,\n"
        "confirm_required, internal.\n"
        "\n"
        "Raw event rows are never returned, only aggregates and module outputs.\n"
    )
