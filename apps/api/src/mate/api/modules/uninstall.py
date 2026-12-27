"""Per-user module uninstall with last-owner artifact teardown.

Shared by the user-facing ``DELETE /modules/{id}`` route, the admin
force-uninstall route and user deletion so all apply identical semantics: drop
this user's ownership row, and only when the *last* owner leaves - and the id
isn't a protected default or an approved upload - tear the shared artifact down (unload, delete
on-disk upload, drop the S3 archive). An admin decision that leaves a module
without an owner ends in the same teardown.
"""

from __future__ import annotations

import asyncio
import shutil
from typing import TYPE_CHECKING

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.config import get_settings
from mate.api.db.models import ModuleFeedback, ModuleReview
from mate.api.modules.installer import remove_module_artifacts
from mate.api.modules.installs import owner_count, remove_install
from mate.api.modules.reviews import drop_pending_dirs, review_status
from mate.api.storage.module_archive import delete_module_archive_sync

if TYPE_CHECKING:
    from mate.api.modules.loader import ModuleLoader


async def uninstall_for_user(
    session: AsyncSession,
    loader: ModuleLoader,
    user_id: str,
    module_id: str,
    *,
    protected_ids: set[str],
) -> None:
    """Remove *user_id*'s install of *module_id* and tear down the shared
    artifact iff it was the last owner and the id isn't in *protected_ids*.

    *protected_ids* is the effective default set (bundled + admin-declared) - a
    default's shared code is never deleted even by its last owner. Publishes a
    ``module.uninstalled`` event scoped to *user_id*.
    """
    async with await loader.id_lock(module_id):  # an upload may be installing it
        await remove_install(session, user_id, module_id)
        await session.commit()
        await tear_down_if_unowned(session, loader, module_id, protected_ids=protected_ids)

    # Scope the event to this user so the stream only notifies their sessions -
    # other owners' module lists are unaffected.
    await loader.bus.publish("module.uninstalled", {"id": module_id, "user_id": user_id})


async def tear_down_if_unowned(
    session: AsyncSession, loader: ModuleLoader, module_id: str, *, protected_ids: set[str]
) -> None:
    """Delete a module nobody has installed any more, unless it is a default or approved:
    the catalogue still offers an approved one. Its feedback goes too, or the next person
    who uploads under this id would read it. The caller holds
    ``loader.id_lock(module_id)``."""
    if module_id in protected_ids or await owner_count(session, module_id) > 0:
        return
    if await review_status(session, module_id) == "approved":
        return
    for table in (ModuleReview, ModuleFeedback):
        await session.execute(delete(table).where(table.module_id == module_id))
    await session.commit()
    drop_pending_dirs(module_id)
    target = get_settings().uploaded_modules_dir.resolve() / module_id
    await loader.unload_one(module_id)
    if target.exists():
        remove_module_artifacts(target)
        shutil.rmtree(target, ignore_errors=True)
    # Drop the S3 source archive too (no-op in local mode) so a later boot
    # doesn't re-materialise a module the last owner just removed.
    await asyncio.to_thread(delete_module_archive_sync, module_id)
