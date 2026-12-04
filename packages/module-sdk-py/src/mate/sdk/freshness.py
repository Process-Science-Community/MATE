"""Freshness of cached module results, valid on every pod.

A result computed from a log is current only while the log's data is unchanged.
The platform tracks that as the log's *data revision*: every data change (import,
reimport/remap, committed filter, cell edit) moves it on. Store the revision with
the result and compare on read:

    from mate.sdk.freshness import get_fresh, set_fresh

    cached = await get_fresh(ctx, "metrics")
    if cached is None:
        cached = await compute(ctx)
        await set_fresh(ctx, "metrics", cached)

Never decide freshness from file modification times or by listing ``ctx.cache.dir``:
with S3 storage another pod may have computed the result, the local directory may
be cold, and a downloaded file's mtime is its download time, not its compute time.
``ctx.cache.get``/``exists`` always see the current published result.

Only JSON-object (dict) results carry the stamp. An unknown revision (a context
not bound to a log) reads as stale, so nothing is ever served by mistake.
"""

from __future__ import annotations

from typing import Any, cast

from mate.sdk.context import ModuleContext

REVISION_FIELD = "_data_revision"
"""The key ``set_fresh`` adds to the stored dict (``get_fresh`` strips it again)."""


def data_revision(ctx: ModuleContext) -> int | None:
    """The bound log's data revision, or None when there is none to compare."""
    try:
        rev = getattr(ctx.event_log, "data_revision", None)
    except Exception:  # an unbound log raises on access
        return None
    return rev if isinstance(rev, int) and not isinstance(rev, bool) else None


async def get_fresh(ctx: ModuleContext, key: str) -> dict[str, Any] | None:
    """``ctx.cache.get(key)`` if it was stored by ``set_fresh`` at the log's
    current data revision; None if missing, stale, unstamped or the revision is
    unknown. The returned dict has no ``REVISION_FIELD``."""
    rev = data_revision(ctx)
    if rev is None:
        return None
    value = await ctx.cache.get(key)
    if not isinstance(value, dict) or value.get(REVISION_FIELD) != rev:
        return None
    out: dict[str, Any] = {k: v for k, v in value.items() if k != REVISION_FIELD}
    return out


async def set_fresh(ctx: ModuleContext, key: str, value: object) -> None:
    """``ctx.cache.set(key, value)`` stamped with the log's current data revision.

    ``value`` must be a dict (a JSON object) and is not modified; anything else
    raises ``TypeError`` (checked at runtime: modules are not type-checked).
    """
    if not isinstance(value, dict):
        raise TypeError(f"set_fresh stores JSON objects (dict), got {type(value).__name__}")
    stamped: dict[str, Any] = {**cast("dict[str, Any]", value), REVISION_FIELD: data_revision(ctx)}
    await ctx.cache.set(key, stamped)
