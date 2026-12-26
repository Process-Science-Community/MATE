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
(content-addressed sharing - see `_check_id`).
"""

from __future__ import annotations

import asyncio
import shutil
import tarfile
import tempfile
import zipfile
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import select

from mate.api.config import get_settings
from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import Job
from mate.api.jobs.runtime import JobHandle, JobRuntime
from mate.api.modules.content_hash import (
    module_content_hash,
    read_content_hash,
    write_content_hash,
)
from mate.api.modules.installs import module_owned_by_other, record_install
from mate.api.modules.reviews import installed_packages, record_upload, scan_packages
from mate.api.modules.sandbox import (
    install_dependencies,
    require_sandboxable,
    sandbox_manifest,
    trial_start,
)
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

_STAGING = ".staging-"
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
        shutil.rmtree(leftover, ignore_errors=True)
    # No install job survives a restart, so nothing will read these archives again.
    for archive in (get_settings().data_dir / "module-uploads").glob("upload-*"):
        archive.unlink(missing_ok=True)
    runtime.register(JOB_TYPE_UPLOAD, _install_from_upload(loader))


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
            await step(5, "extracting", f"Extracting {original_name}")
            await asyncio.to_thread(_extract_archive, archive_path, staging)
            await step(20, "validating", "Validating manifest")
            inner, manifest = _read_staged_manifest(staging)
            content_hash = await asyncio.to_thread(module_content_hash, inner)
            lock = await loader.id_lock(manifest.id)
            async with lock:
                shared = await _share(loader, handle.user_id, manifest, content_hash)
            if not shared:
                # Not under the lock: the author decides how long this takes, and an
                # admin's decision or an uninstall must not wait for it.
                report = await _vet(inner, manifest, step)
                await step(85, "installing", "Installing")
                async with lock:
                    # Again: the running version may have been approved for everyone since.
                    if not await _share(loader, handle.user_id, manifest, content_hash):
                        await _replace(
                            loader, inner, manifest, content_hash, handle.user_id, report
                        )
            await step(100, "ready", "Module installed")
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


async def _share(loader: ModuleLoader, user_id: str, manifest: Manifest, staged_hash: str) -> bool:
    """Grant *user_id* the byte-identical module another user already has; ``False`` if
    there is none. The caller holds the id's lock."""
    if not await _check_id(loader, user_id, manifest, staged_hash):
        return False
    if manifest.id not in loader.loaded:  # it failed to start earlier; its review stands
        await loader.load_one(loader.uploaded_modules_dir / manifest.id, manifest)
    await _record_owner(user_id, manifest.id, "upload")
    return True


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


async def _replace(
    loader: ModuleLoader,
    inner: Path,
    manifest: Manifest,
    content_hash: str,
    user_id: str,
    report: dict[str, Any],
) -> None:
    """Install a vetted module over the version that is there, or leave that one in place.
    The caller holds the id's lock."""
    target = loader.uploaded_modules_dir / manifest.id
    previous = target.with_name(f"{_STAGING}previous-{manifest.id}")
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
            await record_upload(
                session,
                manifest=manifest,
                content_hash=content_hash,
                user_id=user_id,
                report=report,
            )
            await record_install(session, user_id, manifest.id, "upload")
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
) -> bool:
    """Whether the byte-identical module is already installed under this id by another
    owner, so that the caller only records this user's ownership. This is
    content-addressed sharing: module code is shared under a single id, so two users
    can co-own the *same* code, but two *different* code bodies can't coexist.

    Rejections:
    - an id that collides with a built-in default (uploads must never shadow repo
      code);
    - an id owned by another user whose on-disk content *differs* from this upload
      (or can't be verified) - the uploader must rename. Once an id is co-owned,
      this also blocks the original owner from changing its code out from under the
      co-owners. An approved module is co-owned by everyone: an admin withdraws it first.

    Re-uploading an id the same user solely owns replaces it.
    """
    if manifest.id in loader.default_module_ids:
        raise ModuleManifestError(
            f"Module id {manifest.id!r} is a built-in default module and cannot be "
            "overwritten by an upload. Choose a different id."
        )
    async with get_sessionmaker()() as session:
        if not await module_owned_by_other(session, user_id, manifest.id):
            return False
    if read_content_hash(loader.uploaded_modules_dir / manifest.id) != staged_hash:
        raise ModuleManifestError(
            f"Module id {manifest.id!r} is already used by a different module owned by "
            "another user. Shared module code can't diverge under one id - rename yours "
            "(change `id` in manifest.yaml). If it is your own approved module, ask an "
            "administrator to withdraw it, then upload the new version."
        )
    return True


def _resolve_archive_root(staging: Path) -> Path:
    """If the archive contained one wrapper directory, descend into it."""
    # `__MACOSX` is metadata cruft macOS adds to zips alongside the real folder.
    entries = [p for p in staging.iterdir() if not p.name.startswith(".") and p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir() and not (staging / "manifest.yaml").exists():
        return entries[0]
    return staging
