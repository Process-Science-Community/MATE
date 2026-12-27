"""Module install pipeline (§7.6.2).

Modules are installed from an uploaded archive only, implemented as a
`@job`-style handler on the platform's `JobRuntime` so progress flows to the
bottom-left dock and the jobs drawer just like an event-log import:

- ``modules.upload`` - a user uploaded a zip / tar.gz from the UI
  (`POST /api/v1/modules/install`). The route writes the bytes to a staging
  tmpdir and submits a job carrying the file path.

The upload is untrusted. Before it replaces anything it is unpacked with size limits,
validated, scanned (`mate.sdk.scan`), given its dependencies (wheels only, checked
against osv.dev) and started once in the sandbox. Only then does it move into
`data/uploaded_modules/` and load, private to the uploader (`modules/reviews.py`). If that
last step fails or is cancelled, the version that ran before is put back.

When another user already owns a byte-identical module under the same id, the handler
instead reuses the loaded code and just records this user's ownership
(content-addressed sharing - see `_check_id`). A new version of an approved module is
vetted like any other and then waits for review (`_stage`); `approve_staged` puts it in.
"""

from __future__ import annotations

import asyncio
import shutil
import tarfile
import tempfile
import zipfile
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import structlog
from fastapi import HTTPException
from sqlalchemy import select

from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import Job, ModuleReview
from mate.api.jobs.runtime import JobHandle, JobRuntime
from mate.api.modules.content_hash import (
    module_content_hash,
    read_content_hash,
    write_content_hash,
)
from mate.api.modules.installs import module_owned_by_other, record_install
from mate.api.modules.reviews import (
    PendingVersion,
    approve_pending,
    drop_pending_dirs,
    installed_packages,
    pending_dir,
    record_upload,
    require_review,
    scan_packages,
)
from mate.api.modules.sandbox import (
    install_dependencies,
    require_sandboxable,
    sandbox_manifest,
    trial_start,
)
from mate.api.storage.admission import ensure_within_limits
from mate.api.storage.module_archive import BUILD_ARTIFACT_NAMES, archive_module_sync
from mate.sdk.cli import check_module
from mate.sdk.errors import ModuleManifestError
from mate.sdk.guide import require_guide
from mate.sdk.manifest import Manifest
from mate.sdk.scan import SKIP_DIRS, Finding, scan_module

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from mate.api.modules.loader import ModuleLoader

log = structlog.get_logger(__name__)


# Outside `module.<id>.*`, the job types of the modules themselves: one called `install`
# would take this job over.
JOB_TYPE_UPLOAD = "modules.upload"

Step = Callable[[int, str, str], Awaitable[None]]
Action = Literal["replace", "share", "stage"]

_STAGING = ".staging-"
_PREVIOUS = f"{_STAGING}previous-"  # the version being replaced, until the database agrees
_MAX_UNPACKED_BYTES = 200 * 1024**2
_MAX_FILES = 5000


async def _record_owner(user_id: str, module_id: str, source: str) -> None:
    """Mark *module_id* as installed for the user who ran the install job, so
    it shows up in their (per-user) module list and only they can uninstall it.
    """
    sm = get_sessionmaker()
    async with sm() as session:
        await record_install(session, user_id, module_id, source)
        await session.commit()


def register_module_install_handlers(runtime: JobRuntime, loader: ModuleLoader) -> None:
    """Wire the module-install job type onto the runtime.

    Called from `main.py` lifespan after the loader and runtime are built.
    Idempotent - re-registration of the same type would raise, so we skip
    silently if it is already registered (helpful for hot-reload tests).
    """
    if JOB_TYPE_UPLOAD in runtime._handlers:  # type: ignore[attr-defined]
        return
    for leftover in loader.uploaded_modules_dir.glob(f"{_STAGING}*"):  # a crash mid-install
        if not leftover.name.startswith(_PREVIOUS):  # `restore_interrupted_installs`
            shutil.rmtree(leftover, ignore_errors=True)
    # No install job survives a restart, so nothing will read these archives again.
    for archive in (get_settings().data_dir / "module-uploads").glob("upload-*"):
        archive.unlink(missing_ok=True)
    runtime.register(JOB_TYPE_UPLOAD, _install_from_upload(loader))


async def restore_interrupted_installs(uploaded_modules_dir: Path) -> None:
    """Undo a version swap the process died in, before anything is loaded: unless the
    database names the new version, it was never approved and the old one goes back."""
    for previous in uploaded_modules_dir.glob(f"{_PREVIOUS}*"):
        target = previous.with_name(previous.name.removeprefix(_PREVIOUS))
        async with get_sessionmaker()() as session:
            review = await session.get(ModuleReview, target.name)
        if review is None or read_content_hash(target) != review.content_hash:
            log.warning("modules.install.swap_undone", module_id=target.name)
            shutil.rmtree(target, ignore_errors=True)
            previous.rename(target)
        else:
            shutil.rmtree(previous, ignore_errors=True)


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def _install_from_upload(loader: ModuleLoader):
    async def handler(handle: JobHandle) -> None:
        archive_path = Path(handle.payload["archive_path"])
        original_name = handle.payload.get("original_name", archive_path.name)

        async def step(percent: int, stage: str, message: str) -> None:
            await handle.progress(percent, 100, stage=stage, message=message)

        # Next to the installed modules, so the sandbox container sees it for the trial
        # start. Discovery skips dot folders.
        loader.uploaded_modules_dir.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=_STAGING, dir=loader.uploaded_modules_dir))
        try:
            await _drop_cancelled_archives()
            await ensure_within_limits(handle.user_id)
            await step(5, "extracting", f"Extracting {original_name}")
            await asyncio.to_thread(_extract_archive, archive_path, staging)
            await step(20, "validating", "Validating manifest")
            inner, manifest = _read_staged_manifest(staging)
            content_hash = await asyncio.to_thread(module_content_hash, inner)
            lock = await loader.id_lock(manifest.id)
            async with lock:
                action = await _share(loader, handle.user_id, manifest, content_hash)
            if action != "share":
                # Not under the lock: the author decides how long this takes, and an
                # admin's decision or an uninstall must not wait for it.
                report = await _vet(inner, manifest, step)
                await step(85, "installing", "Installing")
                async with lock:
                    # Again: the running version may have been approved since.
                    action = await _share(loader, handle.user_id, manifest, content_hash)
                    if action == "stage":
                        await _stage(inner, manifest, content_hash, report)
                    elif action == "replace":
                        await _install_new(
                            loader, inner, manifest, content_hash, handle.user_id, report
                        )
            done = "Module installed"
            if action == "stage":
                done = (
                    f"Version {manifest.version} waits for review. The approved one keeps running."
                )
            await step(100, "ready", done)
            handle.payload["module_id"] = manifest.id
            await handle.bus.publish(
                "module.installed",
                {"id": manifest.id, "source": "upload", "user_id": handle.user_id},
            )
        finally:
            shutil.rmtree(staging, ignore_errors=True)
            # Always clean up the upload temp file regardless of outcome.
            archive_path.unlink(missing_ok=True)

    return handler


async def _drop_cancelled_archives() -> None:
    """Delete the archives of installs cancelled while they were queued: their job never
    ran, so it did not clean up."""
    async with get_sessionmaker()() as session:
        payloads = await session.scalars(
            select(Job.payload_json).where(Job.type == JOB_TYPE_UPLOAD, Job.status == "cancelled")
        )
        for payload in payloads:
            Path(payload["archive_path"]).unlink(missing_ok=True)


async def _share(
    loader: ModuleLoader, user_id: str, manifest: Manifest, staged_hash: str
) -> Action:
    """Grant *user_id* the byte-identical module that is already there, if there is one.
    Returns what the upload is. The caller holds the id's lock."""
    action = await _check_id(loader, user_id, manifest, staged_hash)
    if action != "share":
        return action
    if manifest.id not in loader.loaded:  # it failed to start earlier; its review stands
        await loader.load_one(loader.uploaded_modules_dir / manifest.id, manifest)
    await _record_owner(user_id, manifest.id, "upload")
    return action


async def _stage(
    inner: Path, manifest: Manifest, content_hash: str, report: dict[str, Any]
) -> None:
    """Put a vetted new version of an approved module aside until an admin decides. A
    version staged before is replaced. The caller holds the id's lock."""
    target = pending_dir(manifest.id, content_hash)
    shutil.rmtree(target, ignore_errors=True)
    shutil.move(str(inner), str(target))
    write_content_hash(target, content_hash)
    # Nothing runs from here. The check gave its worker's group access, and a later worker of
    # another module can get the same one; starting the version sets the rights again.
    target.chmod(0o700)
    try:
        async with get_sessionmaker()() as session:
            row = await require_review(session, manifest.id)
            row.pending_json = PendingVersion(
                version=manifest.version,
                content_hash=content_hash,
                report=report,
                uploaded_at=datetime.now(UTC),
            ).model_dump(mode="json")
            await _finish(session.commit())
    except Exception:
        shutil.rmtree(target, ignore_errors=True)
        raise
    drop_pending_dirs(manifest.id, keep=target)


async def approve_staged(
    loader: ModuleLoader,
    module_id: str,
    pending: PendingVersion,
    *,
    note: str | None,
    reviewer_id: str,
) -> None:
    """Swap the staged version in for everyone who has the module. If it does not start,
    the approved version is put back. The caller holds the id's lock."""
    staged = pending_dir(module_id, pending.content_hash)
    if read_content_hash(staged) != pending.content_hash:
        raise HTTPException(
            status_code=409,
            detail="The waiting files are not the version in this report. "
            "The module has to be uploaded again.",
        )
    # A copy: a version that fails to start stays there to be looked at.
    work = Path(tempfile.mkdtemp(prefix=_STAGING, dir=loader.uploaded_modules_dir))
    work.chmod(0o711)
    try:
        inner = work / module_id
        await asyncio.to_thread(shutil.copytree, staged, inner)

        async def record(session: AsyncSession) -> None:
            row = await require_review(session, module_id)
            approve_pending(row, pending, note=note, reviewer_id=reviewer_id)

        manifest = Manifest.load_yaml(inner / "manifest.yaml")
        await _replace(loader, inner, manifest, pending.content_hash, record)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    drop_pending_dirs(module_id)


async def _finish(work: Coroutine[Any, Any, None]) -> None:
    """Run *work* to its end even if the job is cancelled meanwhile, however often. The
    cancellation is raised afterwards."""
    task = asyncio.create_task(work)
    cancelled: asyncio.CancelledError | None = None
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError as exc:
            cancelled = exc
    task.result()
    if cancelled is not None:
        raise cancelled


async def _install_new(
    loader: ModuleLoader,
    inner: Path,
    manifest: Manifest,
    content_hash: str,
    user_id: str,
    report: dict[str, Any],
) -> None:
    """Install a vetted upload for its uploader alone."""

    async def record(session: AsyncSession) -> None:
        await record_upload(
            session,
            manifest=manifest,
            content_hash=content_hash,
            user_id=user_id,
            report=report,
        )
        await record_install(session, user_id, manifest.id, "upload")

    await _replace(loader, inner, manifest, content_hash, record)


async def _replace(
    loader: ModuleLoader,
    inner: Path,
    manifest: Manifest,
    content_hash: str,
    record: Callable[[AsyncSession], Awaitable[None]],
) -> None:
    """Install a vetted module over the version that is there, or leave that one in place.
    *record* writes the database side in the same transaction. The caller holds the id's
    lock."""
    target = loader.uploaded_modules_dir / manifest.id
    previous = target.with_name(f"{_PREVIOUS}{manifest.id}")
    shutil.rmtree(previous, ignore_errors=True)
    if target.exists():
        target.rename(previous)
    committed = False

    async def commit(session: AsyncSession) -> None:
        nonlocal committed
        await session.commit()
        committed = True
        shutil.rmtree(previous, ignore_errors=True)
        # S3 mode: archive the source so a fresh VM can re-materialise it (best-effort +
        # local-mode no-op).
        await asyncio.to_thread(archive_module_sync, target, manifest.id)

    async def restore() -> None:
        shutil.rmtree(target, ignore_errors=True)
        if previous.exists():
            previous.rename(target)
        await loader.unload_one(manifest.id)
        loader.load_errors.pop(manifest.id, None)
        if target.exists():
            try:
                await loader.load_one(target, Manifest.load_yaml(target / "manifest.yaml"))
            except Exception:
                log.exception("modules.install.restore_failed", module_id=manifest.id)

    try:
        shutil.move(str(inner), str(target))
        write_content_hash(target, content_hash)
        await loader.load_one(target, manifest)
        async with get_sessionmaker()() as session:
            await record(session)
            await _finish(commit(session))
    except BaseException:  # a cancelled job, too
        if not committed:  # once the database names the new version, its files stay
            await _finish(restore())
        raise


async def _vet(folder: Path, manifest: Manifest, step: Step) -> dict[str, Any]:
    """Check an unpacked upload and return the report its reviewer reads. Raises on
    anything that must not be installed."""
    problems = check_module(folder)
    if problems:
        raise ModuleManifestError("The module is not valid:\n" + "\n".join(problems))
    if manifest.sdk is None:
        # Uploads installed before the field existed keep running without it.
        raise ModuleManifestError(
            "manifest.yaml has no `sdk` range. Add the mate-sdk versions the module was "
            'tested with, for example `sdk: ">=0.3,<1.0"`.'
        )
    sandboxed = sandbox_manifest(manifest)
    notes = require_sandboxable(manifest)

    await step(35, "scanning", "Scanning the code")
    findings = await asyncio.to_thread(scan_module, folder)
    _refuse_blocked(findings)

    await step(45, "dependencies", "Installing dependencies")
    await install_dependencies(folder, sandboxed)
    packages = installed_packages(folder)
    advisories = await scan_packages(packages)
    _refuse_blocked(advisories)

    await step(70, "testing", "Starting the module in the sandbox")
    routes = await trial_start(folder, sandboxed)
    return {
        "findings": [f.as_dict() for f in [*findings, *advisories]],
        "packages": packages,
        "notes": notes,
        "routes": routes,
    }


def _refuse_blocked(findings: list[Finding]) -> None:
    blocked = [
        f"{f.file or 'dependencies'}: {f.message}" for f in findings if f.severity == "block"
    ]
    if blocked:
        raise ModuleManifestError("The security scan refused the module:\n" + "\n".join(blocked))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_archive(archive_path: Path, dest: Path) -> None:
    suffix = "".join(archive_path.suffixes[-2:]).lower()
    if archive_path.suffix.lower() == ".zip":
        with zipfile.ZipFile(archive_path) as zf:
            _safe_extract(zf, dest)
        return
    if suffix in (".tar.gz", ".tgz") or archive_path.suffix.lower() in (".tar",):
        with tarfile.open(archive_path) as tf:  # detects the compression
            _safe_extract_tar(tf, dest)
        return
    raise ValueError(
        f"Unsupported archive format {archive_path.name!r} - accept .zip, .tar, .tar.gz, .tgz."
    )


def _check_size(sizes: Iterable[int]) -> None:
    """Refuse an archive bomb before anything is written."""
    total = 0
    for count, size in enumerate(sizes, start=1):
        total += size
        if total > _MAX_UNPACKED_BYTES or count > _MAX_FILES:
            raise ValueError(
                f"The archive is too large: at most {_MAX_FILES} files and "
                f"{_MAX_UNPACKED_BYTES // 1024**2} MB unpacked."
            )


def _safe_extract(zf: zipfile.ZipFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    _check_size(info.file_size for info in zf.infolist())
    for name in zf.namelist():
        target = (dest / name).resolve()
        try:
            target.relative_to(dest_resolved)
        except ValueError as exc:
            raise ValueError(f"Refusing zip path traversal: {name!r}") from exc
    zf.extractall(dest)


def _safe_extract_tar(tf: tarfile.TarFile, dest: Path) -> None:
    dest_resolved = dest.resolve()
    _check_size(member.size for member in tf)  # reads on only while within the limit
    for member in tf.getmembers():
        target = (dest / member.name).resolve()
        try:
            target.relative_to(dest_resolved)
        except ValueError as exc:
            raise ValueError(f"Refusing tar path traversal: {member.name!r}") from exc
    # `filter="data"` strips device files, absolute paths, and the like -
    # available since Python 3.12, which is our minimum.
    tf.extractall(dest, filter="data")


def _read_staged_manifest(staging: Path) -> tuple[Path, Manifest]:
    """Locate + parse the manifest in a staged extraction *without* moving it,
    and require the module's ``HOW_TO_USE.md`` guide next to it.

    Many archives wrap their content in a single top-level folder (e.g.
    GitHub's tarball auto-names with a SHA). We unwrap one level if there's a
    single child directory containing the manifest.
    """
    # What macOS adds to an archive, before it hides the module's own folder.
    shutil.rmtree(staging / "__MACOSX", ignore_errors=True)
    for path in [p for p in staging.rglob("._*") if p.is_file()]:
        path.unlink()
    inner = _resolve_archive_root(staging)
    # Build output is made here, never taken from the archive: the scan does not look
    # into it, and Python would run a `.pyc` instead of the source next to it.
    # Permissions from the archive are dropped: in the sandbox the module's own user reads
    # these files, and the staging folder's name is what nobody else can guess.
    staging.chmod(0o711)
    for path in sorted(inner.rglob("*")):
        if path.is_symlink():
            raise ValueError(f"The archive contains a link: {path.name}")
        if not path.exists():  # inside a folder removed below
            continue
        path.chmod(0o755 if path.is_dir() else 0o644)
        if path.name in BUILD_ARTIFACT_NAMES | SKIP_DIRS:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
    manifest_path = inner / "manifest.yaml"
    if not manifest_path.exists():
        raise ModuleManifestError(
            f"Archive is missing manifest.yaml at the top level (looked in {inner})."
        )
    manifest = Manifest.load_yaml(manifest_path)
    # A new module must ship its how-to-use guide. This is the one hard gate:
    # nothing has been written to disk yet, and modules already installed (which
    # predate the rule) keep loading with only a warning (`modules.guides`).
    require_guide(inner, manifest.name)
    return inner, manifest


async def _check_id(
    loader: ModuleLoader, user_id: str, manifest: Manifest, staged_hash: str
) -> Action:
    """What an upload under this id is. Module code is shared under a single id, so two
    users can co-own the *same* code, but two *different* code bodies can't coexist:

    - ``replace``: the id is free, or only *user_id* has the module and it is not
      approved. The upload takes its place.
    - ``share``: the byte-identical module is there already; the caller only records
      ownership.
    - ``stage``: a new version of an approved module by the person who uploaded it. It
      waits for review, and nobody who has the module is affected.

    Anything else is refused: an id that collides with a built-in default (uploads must
    never shadow repo code), and different code under an id that others use.
    """
    if manifest.id in loader.default_module_ids:
        raise ModuleManifestError(
            f"Module id {manifest.id!r} is a built-in default module and cannot be "
            "overwritten by an upload. Choose a different id."
        )
    async with get_sessionmaker()() as session:
        shared = await module_owned_by_other(session, user_id, manifest.id)
        review = await session.get(ModuleReview, manifest.id)
    approved = review is not None and review.status == "approved"
    if not shared and not approved:
        return "replace"
    if read_content_hash(loader.uploaded_modules_dir / manifest.id) == staged_hash:
        return "share"
    if review is not None and approved and review.uploader_id == user_id:
        return "stage"
    raise ModuleManifestError(
        f"Module id {manifest.id!r} is already used by a different module owned by "
        "another user. Shared module code can't diverge under one id - rename yours "
        "(change `id` in manifest.yaml)."
    )


def _resolve_archive_root(staging: Path) -> Path:
    """If the archive contained one wrapper directory, descend into it."""
    # `__MACOSX` is metadata cruft macOS adds to zips alongside the real folder.
    entries = [p for p in staging.iterdir() if not p.name.startswith(".") and p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir() and not (staging / "manifest.yaml").exists():
        return entries[0]
    return staging
