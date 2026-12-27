"""Uploaded modules: the scan report and who may use them.

An upload is private to its uploader. They can ask for a review; an admin reads the
source and the report and approves or rejects. An approved module is *available*: every
account can add it from the catalogue. Giving it to everyone (*recommended*, the admin
default set in ``modules/defaults.py``) is a separate step.

A new version of a module that is not approved starts over as private. A new version of
an approved one is *staged*: it waits in ``pending_dir`` for a decision while the approved
version keeps running for everybody who has it.
"""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from email.parser import HeaderParser
from pathlib import Path
from typing import Any, Literal

import httpx
import structlog
from fastapi import HTTPException
from pydantic import BaseModel
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.config import get_settings
from mate.api.db.models import ModuleInstall, ModuleReview
from mate.api.modules.content_hash import read_content_hash
from mate.api.modules.defaults import get_admin_default_ids, set_admin_default_ids
from mate.api.modules.sandbox import DEPS_DIR
from mate.api.schemas.common import UtcDateTime
from mate.sdk.manifest import Manifest
from mate.sdk.scan import Finding

log = structlog.get_logger(__name__)

ReviewStatus = Literal["private", "requested", "approved", "rejected"]

_OSV_URL = "https://api.osv.dev/v1/querybatch"


def installed_packages(folder: Path) -> list[dict[str, str]]:
    """Name and version of everything the installer put into the module's ``.deps``."""
    found: list[dict[str, str]] = []
    for meta in sorted((folder / DEPS_DIR).glob("*.dist-info/METADATA")):
        header = HeaderParser().parsestr(meta.read_text("utf-8", errors="replace"))
        found.append({"name": str(header["Name"]), "version": str(header["Version"])})
    return found


async def scan_packages(packages: list[dict[str, str]]) -> list[Finding]:
    """Ask the public OSV database about known problems in the installed packages. A
    package reported as malicious blocks the module; a vulnerability is for the reviewer."""
    if not packages:
        return []
    queries = [
        {"package": {"name": p["name"], "ecosystem": "PyPI"}, "version": p["version"]}
        for p in packages
    ]
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post(_OSV_URL, json={"queries": queries})
            response.raise_for_status()
            results = response.json()["results"]
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        log.warning("modules.review.osv_failed", error=str(exc))
        message = "known vulnerabilities could not be checked (osv.dev did not answer)"
        return [Finding("review", "advisory", message)]
    findings: list[Finding] = []
    for package, result in zip(packages, results, strict=False):
        ids = sorted(v["id"] for v in (result or {}).get("vulns", []))
        if not ids:
            continue
        name = f"{package['name']} {package['version']}"
        if malicious := [i for i in ids if i.startswith("MAL-")]:
            message = f"{name} is reported as malicious: {', '.join(malicious)}"
            findings.append(Finding("block", "malicious-package", message))
        else:
            shown = ", ".join(ids[:5]) + (" ..." if len(ids) > 5 else "")
            message = f"{name} has known vulnerabilities: {shown}"
            findings.append(Finding("review", "advisory", message))
    return findings


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class PendingVersion(BaseModel):
    """A new version of an approved module (``ModuleReview.pending_json``)."""

    version: str
    content_hash: str
    report: dict[str, Any]
    uploaded_at: UtcDateTime
    # ``rejected`` keeps the admin's note readable; the files are gone then.
    status: Literal["requested", "rejected"] = "requested"
    review_note: str | None = None


def pending_version(row: ModuleReview) -> PendingVersion | None:
    return PendingVersion.model_validate(row.pending_json) if row.pending_json else None


def pending_dir(module_id: str, content_hash: str) -> Path:
    """Where a staged version waits. Discovery skips dot folders, so it never runs there."""
    return get_settings().uploaded_modules_dir / f".pending-{module_id}-{content_hash}"


def drop_pending_dirs(module_id: str, keep: Path | None = None) -> None:
    # A module id has no dash, so this cannot match another module's folder.
    for folder in get_settings().uploaded_modules_dir.glob(f".pending-{module_id}-*"):
        if folder != keep:
            shutil.rmtree(folder, ignore_errors=True)


async def record_upload(
    session: AsyncSession,
    *,
    manifest: Manifest,
    content_hash: str,
    user_id: str,
    report: dict[str, Any],
) -> None:
    """Start the review of a freshly installed version at ``private`` (no commit). Only
    the uploader has it, whoever may have had the version before."""
    await session.merge(
        ModuleReview(
            module_id=manifest.id,
            version=manifest.version,
            content_hash=content_hash,
            uploader_id=user_id,
            status="private",
            report_json=report,
            request_note=None,
            review_note=None,
            reviewer_id=None,
            uploaded_at=_now(),
            reviewed_at=None,
            pending_json=None,
        )
    )
    await _drop_default(session, manifest.id)
    await _keep_only(session, manifest.id, user_id)


async def _keep_only(session: AsyncSession, module_id: str, user_id: str | None) -> None:
    """Take the module away from everyone but *user_id*."""
    others = delete(ModuleInstall).where(ModuleInstall.module_id == module_id)
    if user_id is not None:
        others = others.where(ModuleInstall.user_id != user_id)
    await session.execute(others)


async def _drop_default(session: AsyncSession, module_id: str) -> None:
    defaults = await get_admin_default_ids(session)
    if module_id in defaults:
        await set_admin_default_ids(session, defaults - {module_id})


async def review_status(session: AsyncSession, module_id: str) -> ReviewStatus:
    row = await session.get(ModuleReview, module_id)
    return row.status if row is not None else "private"  # type: ignore[return-value]


async def require_review(session: AsyncSession, module_id: str) -> ModuleReview:
    row = await session.get(ModuleReview, module_id)
    if row is None:
        raise HTTPException(status_code=404, detail="This module was not uploaded here.")
    return row


class ReviewPayload(BaseModel):
    """The review of one uploaded module, for its owner and for admins."""

    module_id: str
    version: str
    content_hash: str
    status: ReviewStatus
    # {findings: [{severity, rule, message, file, line}], packages: [{name, version}],
    #  notes: [str], routes: [str]}
    report: dict[str, Any]
    request_note: str | None
    review_note: str | None
    uploaded_at: datetime
    reviewed_at: datetime | None
    # Whether the caller uploaded it. The notes and a waiting version are between the
    # uploader and the admins; others who have the module get null.
    is_uploader: bool
    pending: PendingVersion | None


def review_payload(row: ModuleReview, viewer_id: str, *, admin: bool = False) -> ReviewPayload:
    is_uploader = row.uploader_id == viewer_id
    private = is_uploader or admin
    return ReviewPayload(
        module_id=row.module_id,
        version=row.version,
        content_hash=row.content_hash,
        status=row.status,  # type: ignore[arg-type]
        report=row.report_json,
        request_note=row.request_note if private else None,
        review_note=row.review_note if private else None,
        uploaded_at=row.uploaded_at,
        reviewed_at=row.reviewed_at,
        is_uploader=is_uploader,
        pending=pending_version(row) if private else None,
    )


async def decide(
    row: ModuleReview,
    *,
    session: AsyncSession,
    folder: Path,
    approve: bool,
    content_hash: str,
    note: str | None,
    reviewer_id: str,
) -> None:
    """Approve or reject the version the admin looked at (no commit). *folder* is where the
    module runs from; the caller holds its ``ModuleLoader.id_lock``.

    Rejecting an approved module withdraws it: everyone but the uploader loses it."""
    if row.content_hash != content_hash:
        raise HTTPException(
            status_code=409,
            detail="A new version was uploaded in the meantime. Reload and check that one.",
        )
    # Only after a crash in the middle of an installation. Rejecting stays possible.
    if approve and read_content_hash(folder) != content_hash:
        raise HTTPException(
            status_code=409,
            detail="The installed files are not the version in this report. "
            "The module has to be uploaded again.",
        )
    row.status = "approved" if approve else "rejected"
    row.review_note = note
    row.reviewer_id = reviewer_id
    row.reviewed_at = _now()
    if approve:
        return
    row.pending_json = None  # the caller deletes its folder after the commit
    await _drop_default(session, row.module_id)
    await _keep_only(session, row.module_id, row.uploader_id)


def approve_pending(
    row: ModuleReview, pending: PendingVersion, *, note: str | None, reviewer_id: str
) -> None:
    """Make the staged version the approved one (no commit). Who has the module and
    whether it is recommended stay as they are."""
    row.version = pending.version
    row.content_hash = pending.content_hash
    row.report_json = pending.report
    row.uploaded_at = pending.uploaded_at.replace(tzinfo=None)
    row.request_note = None
    row.review_note = note
    row.reviewer_id = reviewer_id
    row.reviewed_at = _now()
    row.pending_json = None


def reject_pending(row: ModuleReview, pending: PendingVersion, *, note: str | None) -> None:
    """Turn the staged version down (no commit). The approved one is not touched."""
    row.pending_json = pending.model_copy(
        update={"status": "rejected", "review_note": note}
    ).model_dump(mode="json")
