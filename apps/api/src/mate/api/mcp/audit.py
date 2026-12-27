"""Audit trail for MCP access.

The authoritative record is a structured log line emitted on **every** tool
call (and auth failure) - always, independent of the user's usage-tracking choice -
so it ships to log aggregation / SIEM for compliance. A best-effort mirror into
the usage log feeds the admin insights UI (that one respects the user's choice, is
deleted with the usage log's retention, and never blocks the call).

Both say who called which tool on which resource, and neither says what was asked:
of a call's arguments only resource ids and on/off flags are kept
(``usage_sanitizer.safe_ids``), never names, search texts or case ids.
"""

from __future__ import annotations

from typing import Any

import structlog

from mate.api.services.usage_sanitizer import safe_ids

log = structlog.get_logger("mcp.audit")


async def record_tool_call(
    *,
    user_id: str,
    tool: str,
    status: str,
    duration_ms: int,
    token_id: str | None,
    auth_type: str,
    labels: dict[str, Any] | None = None,
    mutation: bool = False,
) -> None:
    # Nested under one key so a tool argument can never collide with (or
    # overwrite) the envelope fields ("status", "tool", ...).
    args = safe_ids(labels)
    log.info(
        "mcp.tool_call",
        user_id=user_id,
        tool=tool,
        status=status,
        duration_ms=duration_ms,
        token_id=token_id,
        auth_type=auth_type,
        mutation=mutation,
        args=args or {},
    )
    try:
        from mate.api.db.engine import get_sessionmaker
        from mate.api.services.analytics_objects import ObjectRef
        from mate.api.services.usage_recorder import record_server_event

        sm = get_sessionmaker()
        async with sm() as session:
            await record_server_event(
                session,
                user_id=user_id,
                event_type="mcp",
                event_name=tool,
                duration_ms=duration_ms,
                properties={
                    "status": status,
                    "token_id": token_id,
                    "auth_type": auth_type,
                    "mutation": mutation,
                    "args": args,
                },
                # The tool is the MCP analogue of the paper's target object.
                objects=[ObjectRef(f"tool:{tool}", "mcp_tool", "target")],
            )
    except Exception as exc:
        log.warning("mcp.audit.analytics_failed", error=str(exc))
