"""Published datasets, part of the processes toolset: find one, read its card, copy it.

Same visibility rules as ``/api/v1/hub``. The preview rows never leave the
platform (MCP data wall), and a dataset that forbids external AI also keeps its
aggregate statistics back.
"""

from __future__ import annotations

from typing import Any

from fastapi import HTTPException

from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.hub import service
from mate.api.hub.access import NOT_FOUND, get_readable_dataset
from mate.api.mcp.core import MCPContext, authz, guarded
from mate.api.mcp.errors import CODE_INVALID, CODE_NOT_FOUND, from_http_exception, tool_error
from mate.api.mcp.pagination import clamp_limit, decode_cursor, page_envelope
from mate.api.mcp.registry import mcp_tool
from mate.api.mcp.scopes import SCOPE_PROCESSES_READ, SCOPE_PROCESSES_WRITE


def _require_hub() -> None:
    if not get_settings().hub_datasets_enabled:
        raise tool_error(CODE_INVALID, "The dataset hub is not enabled on this server.")


def _split(slug: str) -> tuple[str, str]:
    namespace, _, name = slug.partition("/")
    if not (service.slug_ok(namespace) and service.slug_ok(name)):
        raise tool_error(CODE_NOT_FOUND, NOT_FOUND)
    return namespace, name


@mcp_tool(toolset="processes", scope=SCOPE_PROCESSES_READ, idempotent=True)
async def search_datasets(
    ctx: MCPContext, q: str | None = None, cursor: str | None = None, limit: int | None = None
) -> dict[str, Any]:
    """Search the published event-log datasets you may read.

    ``q`` matches title, summary, tags and publisher. Each item carries its
    ``slug`` (``namespace/name``) for ``get_dataset`` / ``use_dataset``, plus
    license and size.
    """
    p = await authz(ctx, SCOPE_PROCESSES_READ)
    _require_hub()
    offset, size = decode_cursor(cursor), clamp_limit(limit)

    async def _impl() -> dict[str, Any]:
        async with get_sessionmaker()() as session:
            items, total = await service.list_datasets(
                session, p.user, q=q, license=None, sort="updated", limit=size, offset=offset
            )
        rows = [i.model_dump(mode="json") for i in items]
        return page_envelope(rows, offset=offset, limit=size, total=total)

    return await guarded(p, "search_datasets", {"q": q or ""}, _impl())


@mcp_tool(toolset="processes", scope=SCOPE_PROCESSES_READ, idempotent=True)
async def get_dataset(ctx: MCPContext, slug: str) -> dict[str, Any]:
    """One dataset's card: description, license, citation, counts and your copies of it.

    Cite the dataset with ``citation`` when you use its results.
    """
    p = await authz(ctx, SCOPE_PROCESSES_READ)
    _require_hub()
    namespace, name = _split(slug)

    async def _impl() -> dict[str, Any]:
        async with get_sessionmaker()() as session:
            try:
                ds = await get_readable_dataset(session, namespace, name, p.user)
            except HTTPException as exc:
                raise from_http_exception(exc) from exc
            detail = (await service.get_detail(session, ds, p.user)).model_dump(mode="json")
        del detail["revision"]["preview"]
        if not detail["allow_external_ai"]:
            del detail["revision"]["stats"]
        return detail

    return await guarded(p, "get_dataset", {"slug": slug}, _impl())


@mcp_tool(toolset="processes", scope=SCOPE_PROCESSES_WRITE, write=True)
async def use_dataset(ctx: MCPContext, slug: str) -> dict[str, Any]:
    """Copy a dataset into your processes, or return the copy you already have.

    Use the returned ``log_id`` with the other tools. The analysis tools refuse
    a copy whose dataset has ``allow_external_ai: false``.
    """
    p = await authz(ctx, SCOPE_PROCESSES_WRITE, write=True)
    _require_hub()
    namespace, name = _split(slug)

    async def _impl() -> dict[str, Any]:
        async with get_sessionmaker()() as session:
            try:
                ds = await get_readable_dataset(session, namespace, name, p.user)
                row, created = await service.use(session, ds, p.user, new_copy=False)
            except HTTPException as exc:
                raise from_http_exception(exc) from exc
            return {
                "log_id": row.id,
                "name": row.name,
                "status": row.status,
                "created": created,
                "allow_external_ai": ds.allow_external_ai,
                "citation": ds.citation,
            }

    return await guarded(p, "use_dataset", {"slug": slug}, _impl(), mutation=True)
