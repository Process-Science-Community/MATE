"""Delete an account and every trace of it, for an admin or for the person themself.

FK cascade off ``users.id`` clears the DB tables; this module handles
everything cascade does NOT reach, in an order chosen so a failure never
orphans data irrecoverably:

1. guards (missing user; an admin deletes their own account under Settings, not here)
2. cancel the user's queued/running jobs (before any disk teardown)
3. tear down each installed module (BEFORE the cascade - see below)
4. hard-delete the ``users`` row (FK cascade drops the child tables) and leave a
   ``deleted_accounts`` row, so an old token cannot bring the account back
5. remove ``data/users/{id}/`` and ``data/staging/{id}/``
6. delete the S3 subtree (no-op in local mode)
7. delete the Keycloak account (last, best-effort)
8. evict the in-process JIT-sync cache (mandatory)

Only step 4 is transactional. Steps 2-4 failing => raise (the row survives,
every step is idempotent, safe to retry). Steps 5-8 failing => collect a warning
and continue; NEVER raise after the step-4 commit (that would tell the caller
nothing happened when the account is already gone). Files that could not be removed are
retried every day (:func:`finish_deletions`). The account's own requests are refused (409)
from step 2 on. Modeled on
``services/log_aggregates.delete_log_and_data``.

Module teardown MUST precede the cascade: ``module_installs`` is
``ondelete=CASCADE``, so once the row is gone the install list is unrecoverable
and a last-owner's shared uploaded-module code / venv / S3 archive can never be
garbage-collected.

What stays, without a link to the person: datasets they published (``hub_datasets``, the
author reference becomes NULL), approved modules they uploaded, and teams. All three belong
to the platform by then and other people work with them.

``uninstall_for_user`` commits internally, so it is the first
committing step and a mid-loop failure stays cleanly retriable from DB state.
"""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import structlog
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mate.api.auth import deleted_accounts
from mate.api.auth.dependencies import evict_user_from_jit_cache
from mate.api.auth.keycloak_admin import KeycloakAdmin, KeycloakAdminError
from mate.api.config import get_settings
from mate.api.db.models import DeletedAccount, HubDatasetRevision, User
from mate.api.jobs.runtime import JobRuntime
from mate.api.modules.defaults import get_admin_default_ids
from mate.api.modules.installs import user_module_ids
from mate.api.modules.loader import ModuleLoader
from mate.api.modules.uninstall import uninstall_for_user
from mate.api.services.usage_recorder import discard_pending
from mate.api.storage import is_s3, quota, s3
from mate.api.storage.sync import rel_key

log = structlog.get_logger(__name__)

# Longer than any sign-in lasts (Keycloak's longest default is a 30-day session), and than
# the backups are kept (8 weeks): a restored one must not bring the account back.
KEEP_RECORD = timedelta(days=90)


@dataclass
class UserDeletionReport:
    """What the purge did. ``deleted`` flips True once the DB commit lands;
    everything after that is best-effort and surfaced via ``warnings``."""

    user_id: str
    deleted: bool = False
    jobs_cancelled: int = 0
    modules_torn_down: int = 0
    files_pending: bool = False
    keycloak_deleted: bool = False
    keycloak_skipped_reason: str | None = None
    warnings: list[str] = field(default_factory=list)


async def delete_user_and_all_data(
    session: AsyncSession,
    runtime: JobRuntime,
    loader: ModuleLoader,
    keycloak: KeycloakAdmin,
    *,
    target_user_id: str,
    caller_id: str,
    self_service: bool = False,
) -> UserDeletionReport:
    """Delete *target_user_id* and every artifact they own. See module docstring."""
    # 1. Guards - raise before any side effect. The admin list deletes other people;
    #    deleting oneself is a decision of its own, with its own confirmation.
    if (target_user_id == caller_id) != self_service:
        raise HTTPException(
            status_code=400, detail="Delete your own account under Settings > Privacy."
        )
    with deleted_accounts.deletion(target_user_id):
        return await _delete(session, runtime, loader, keycloak, target_user_id)


async def _delete(
    session: AsyncSession,
    runtime: JobRuntime,
    loader: ModuleLoader,
    keycloak: KeycloakAdmin,
    target_user_id: str,
) -> UserDeletionReport:
    user = await session.get(User, target_user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="User not found.")

    report = UserDeletionReport(user_id=target_user_id)
    # 2. Cancel the user's jobs so no worker keeps writing into a directory we
    #    are about to delete.
    report.jobs_cancelled = await runtime.cancel_for_user(target_user_id)

    # 3. Module teardown BEFORE the cascade (module_installs is CASCADE - once
    #    the row is gone we can no longer enumerate last-owned shared artifacts).
    protected = loader.default_module_ids | await get_admin_default_ids(session)
    for module_id in await user_module_ids(session, target_user_id):
        try:
            await uninstall_for_user(
                session, loader, target_user_id, module_id, protected_ids=protected
            )
            report.modules_torn_down += 1
        except Exception as exc:  # a stuck module must not strand the whole delete
            log.warning(
                "user_deletion.module_teardown_failed",
                user_id=target_user_id,
                module_id=module_id,
                error=str(exc),
            )
            report.warnings.append(f"module {module_id} teardown failed: {exc}")

    # 4. DB hard-delete - the atomic tombstone. FK cascade clears the child
    #    tables (incl. dashboard_shares where the user is created_by OR target).
    #    Re-fetch: uninstall_for_user commits internally, expiring the instance.
    #    A watched folder may have started an import since step 2.
    report.jobs_cancelled += await runtime.cancel_for_user(target_user_id)
    await session.execute(
        update(HubDatasetRevision)
        .where(HubDatasetRevision.purged_by == target_user_id)  # no FK
        .values(purged_by=None)
    )
    user = await session.get(User, target_user_id)
    if user is not None:
        await session.delete(user)
    deleted_at = deleted_accounts.now()
    await session.merge(
        DeletedAccount(user_id=target_user_id, deleted_at=deleted_at, files_removed=False)
    )
    await session.commit()
    discard_pending(target_user_id)
    report.deleted = True

    # --- past the point of no return: never raise below, collect warnings. ---

    try:
        await asyncio.to_thread(deleted_accounts.remember, {target_user_id: deleted_at})
    except OSError as exc:  # the next start adds it from the table
        log.warning("user_deletion.not_listed", user_id=target_user_id, error=str(exc))

    # 5 + 6. Files, off-thread so a large tree doesn't stall the event loop.
    try:
        await asyncio.to_thread(remove_files, target_user_id)
        await _files_are_gone(session, target_user_id)
    except Exception as exc:
        log.warning("user_deletion.files_left", user_id=target_user_id, error=str(exc))
        report.files_pending = True
        report.warnings.append("Some files could not be removed yet. MATE retries every day.")

    # 7. Keycloak (last external hop, best-effort). A failure here leaves only a
    #    KC account whose next brokered login mints a fresh empty identity.
    try:
        kc = await keycloak.delete_user(target_user_id)
        report.keycloak_deleted = kc.deleted
        report.keycloak_skipped_reason = kc.skipped_reason
        if kc.skipped_reason:
            report.warnings.append(f"Keycloak account not removed: {kc.skipped_reason}")
    except KeycloakAdminError as exc:
        log.warning("user_deletion.keycloak_delete_failed", user_id=target_user_id, error=str(exc))
        report.keycloak_deleted = False
        report.warnings.append(f"Keycloak account not removed: {exc}")

    # 8. Evict the JIT-sync cache (mandatory - else a same-sub re-login skips
    #    re-creating the users row + dirs and 500s on every insert).
    evict_user_from_jit_cache(target_user_id)

    log.info(
        "user_deletion.completed",
        user_id=target_user_id,
        jobs_cancelled=report.jobs_cancelled,
        modules_torn_down=report.modules_torn_down,
        keycloak_deleted=report.keycloak_deleted,
        warnings=len(report.warnings),
    )
    return report


def remove_files(user_id: str) -> None:
    """Delete everything stored in files for *user_id*, locally and in S3. Raises if
    something is left."""
    if user_id in ("", ".", "..") or Path(user_id).name != user_id:
        raise ValueError("not an account id")  # never let an odd id point at a parent folder
    settings = get_settings()
    user_dir = settings.users_dir / user_id
    for folder in (user_dir, settings.staging_dir_for(user_id)):
        if folder.exists():
            shutil.rmtree(folder)
    if is_s3():
        prefix = rel_key(user_dir)
        s3.delete_prefix(prefix)
        if s3.prefix_nonempty(prefix):
            raise s3.StorageError("objects are left in the bucket")
        quota.invalidate_usage_cache()


async def _files_are_gone(session: AsyncSession, user_id: str) -> None:
    row = await session.get(DeletedAccount, user_id)
    if row is not None:
        row.files_removed = True
        await session.commit()


async def repeat_deletions(
    sessions: async_sessionmaker[AsyncSession],
    runtime: JobRuntime,
    loader: ModuleLoader,
    keycloak: KeycloakAdmin,
) -> int:
    """At start: delete the accounts again that a restored backup brought back.

    An account that is older than its deletion was restored; a younger one belongs to
    someone who signed in again afterwards and stays. Returns how many it deleted.
    """
    listed = await asyncio.to_thread(deleted_accounts.remembered)
    async with sessions() as session:
        recorded = {r.user_id: r.deleted_at for r in await session.scalars(select(DeletedAccount))}
        created = {
            user_id: at
            for user_id, at in (await session.execute(select(User.id, User.created_at))).all()
            if user_id in listed
        }
    await asyncio.to_thread(
        deleted_accounts.remember,
        {u: at for u, at in recorded.items() if u not in listed or listed[u] < at},
    )
    again = 0
    for user_id, deleted_at in listed.items():
        if user_id in created:
            if created[user_id] > deleted_at:
                continue
            async with sessions() as session:
                with deleted_accounts.deletion(user_id):
                    report = await _delete(session, runtime, loader, keycloak, user_id)
            again += 1
            log.warning(
                "user_deletion.repeated",
                user_id=user_id,
                deleted_at=deleted_at.isoformat(),
                warnings=report.warnings,
            )
        elif user_id not in recorded and deleted_accounts.now() - deleted_at < KEEP_RECORD:
            # Its files may be back; `finish_deletions` removes them.
            async with sessions() as session:
                session.add(
                    DeletedAccount(user_id=user_id, deleted_at=deleted_at, files_removed=False)
                )
                await session.commit()
    return again


async def finish_deletions(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Retry files of deleted accounts, also those a job wrote while it was being stopped.
    Drops the record of a deletion once it is complete and old. Returns how many it dropped.
    """
    async with sessions() as session:
        rows = list(await session.scalars(select(DeletedAccount)))
        back = set(
            await session.scalars(select(User.id).where(User.id.in_([r.user_id for r in rows])))
        )
    dropped = 0
    for row in rows:
        # Someone who signed in again owns the folder again.
        if row.user_id not in back:
            try:
                await asyncio.to_thread(remove_files, row.user_id)
            except Exception as exc:
                log.warning("user_deletion.files_left", user_id=row.user_id, error=str(exc))
                continue
        async with sessions() as session:
            if deleted_accounts.now() - row.deleted_at < KEEP_RECORD:
                if row.user_id not in back and not row.files_removed:
                    await _files_are_gone(session, row.user_id)
            elif (old := await session.get(DeletedAccount, row.user_id)) is not None:
                await session.delete(old)
                await session.commit()
                dropped += 1
    await asyncio.to_thread(deleted_accounts.forget_before, deleted_accounts.now() - KEEP_RECORD)
    return dropped
