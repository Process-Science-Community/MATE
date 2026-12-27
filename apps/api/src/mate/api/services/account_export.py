"""Everything MATE stores about one account, as a zip that is written while it is sent.

``data/*.ndjson`` holds the database rows, one file per table; ``files/`` the uploaded logs,
their prepared copies and the module results; ``uploaded_modules/`` the code the person
uploaded. Nothing is collected in memory or in a temporary file first, so the size of an
account does not matter.

Every table that belongs to a user is in it: :func:`owned_tables` takes them from the
schema, and a test fails for a new one that is neither exported nor listed as left out.
Keys, passwords and token hashes are left out; the export says which are set.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, cast

import structlog
from fastapi import HTTPException
from sqlalchemy import ColumnElement, inspect, or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mate.api.ai_config import AI_CONFIG_KEY, PROVIDERS
from mate.api.config import get_settings
from mate.api.db.models import (
    AnalyticsEvent,
    AnalyticsEventObject,
    AnalyticsObject,
    AnalyticsObjectRelation,
    AnalyticsSession,
    Base,
    DashboardShare,
    DeletedAccount,
    EventLog,
    HubDataset,
    HubDatasetRevision,
    LogModuleConfig,
    ModuleConfig,
    ModuleFeedback,
    ModuleReview,
    User,
    UserSetting,
    WatchedFolder,
    WatchedFolderFile,
)
from mate.api.hub.gate import ensure_log_usable
from mate.api.modules import config_secrets
from mate.api.storage import is_s3, s3
from mate.api.storage.module_archive import BUILD_ARTIFACT_NAMES
from mate.api.storage.sync import rel_key

log = structlog.get_logger(__name__)

Sessions = async_sessionmaker[AsyncSession]

_PAGE = 1000
_CHUNK = 1024 * 1024
# Compressed already; deflating them again only costs time.
_STORED = {".parquet", ".gz", ".zip", ".png", ".jpg", ".arrow", ".whl"}
_USAGE = (
    AnalyticsSession,
    AnalyticsEvent,
    AnalyticsObject,
    AnalyticsEventObject,
    AnalyticsObjectRelation,
)
# Columns that are left out: a secret, or somebody else's identity.
_HIDDEN = {
    ("api_tokens", "token_hash"),
    ("module_reviews", "reviewer_id"),
    ("module_reviews", "review_note"),
    ("hub_datasets", "disabled_by"),
}

README = """MATE: your data
===============

Account:  {who}
Created:  {at} (UTC)

data/account.json       your account
data/*.ndjson           everything else MATE stores about you, one JSON object per line
data/usage/*.ndjson     what usage tracking recorded
files/event_logs/       your process logs: original.* is the file you uploaded, the
                        .parquet files are what MATE works with. The names of the logs are in
                        data/process_logs.ndjson.
files/module_results/   stored analysis results, by log and module
uploaded_modules/       the code of modules you uploaded
not_included.txt        only there if something could not be added, with the reason

Not in here: keys, passwords and tokens (the files only say that one is set), your password
(it is managed by the sign-in service), datasets you published (they are in the dataset
catalogue), and backups of the server.
"""


def owned_tables(user_id: str) -> list[tuple[type[Base], ColumnElement[bool]]]:
    """Every table with rows of *user_id*, with the condition that selects them."""
    own_logs = select(EventLog.id).where(EventLog.user_id == user_id)
    own_folders = select(WatchedFolder.id).where(WatchedFolder.user_id == user_id)
    special: dict[type[Base], ColumnElement[bool]] = {
        DashboardShare: or_(
            DashboardShare.created_by == user_id, DashboardShare.target_user_id == user_id
        ),
        HubDataset: HubDataset.created_by == user_id,
        HubDatasetRevision: HubDatasetRevision.created_by == user_id,
        LogModuleConfig: LogModuleConfig.log_id.in_(own_logs),
        ModuleFeedback: ModuleFeedback.sender_id == user_id,
        ModuleReview: ModuleReview.uploader_id == user_id,
        WatchedFolderFile: WatchedFolderFile.watch_id.in_(own_folders),
    }
    tables: list[tuple[type[Base], ColumnElement[bool]]] = []
    for mapper in Base.registry.mappers:
        model = cast("type[Base]", mapper.class_)
        if model in special:
            tables.append((model, special[model]))
        elif model is not DeletedAccount and "user_id" in mapper.columns:
            tables.append((model, mapper.columns["user_id"] == user_id))
    return sorted(tables, key=lambda t: t[0].__tablename__)


def _row(row: Base) -> dict[str, Any]:
    table = row.__tablename__
    data = {
        c.key: getattr(row, c.key)
        for c in inspect(type(row)).column_attrs
        if (table, c.key) not in _HIDDEN
    }
    if isinstance(row, UserSetting) and row.key == AI_CONFIG_KEY:
        data["value_json"] = _without_provider_keys(row.value_json)
    elif isinstance(row, ModuleConfig | LogModuleConfig):
        manifest = _manifest(row.module_id)
        data["config_json"] = config_secrets.masked(manifest, row.config_json or {})
        data["secrets_set"] = config_secrets.secrets_set(manifest, row.config_json or {})
    return data


def _manifest(module_id: str) -> Any:
    from mate.api.modules import get_module_loader

    try:
        loaded = get_module_loader().loaded.get(module_id)
    except HTTPException:  # the loader is not ready
        return None
    return loaded.manifest if loaded is not None else None


def _without_provider_keys(value: Any) -> Any:
    if not isinstance(value, dict):
        return value
    out = dict(cast("dict[str, Any]", value))
    for provider in PROVIDERS:
        entry = out.get(provider)
        if isinstance(entry, dict):
            entry = dict(cast("dict[str, Any]", entry))
            entry["api_key_set"] = bool(entry.pop("api_key", None))
            out[provider] = entry
    return out


async def _ndjson(
    sessions: Sessions, model: type[Base], where: ColumnElement[bool]
) -> AsyncIterator[bytes]:
    """The rows, a page and a short session at a time: a slow download must not hold a
    database connection."""
    keys = list(inspect(model).primary_key)
    last: tuple[Any, ...] | None = None
    while True:
        query = select(model).where(where).order_by(*keys).limit(_PAGE)
        if last is not None:
            query = query.where(tuple_(*keys) > tuple_(*last))
        async with sessions() as session:
            page = list(await session.scalars(query))
            if page:
                yield "".join(
                    json.dumps(_row(r), default=str, ensure_ascii=False) + "\n" for r in page
                ).encode()
                last = tuple(inspect(page[-1]).identity or ())
        if len(page) < _PAGE:
            return


@dataclass
class _File:
    name: str
    path: Path


def _files_below(root: Path, prefix: str, skip: frozenset[str] = frozenset()) -> Iterator[_File]:
    """Regular files under *root*. Links are not followed: a module may have written the
    folder, and a link would export whatever it points at."""
    for folder, dirs, names in os.walk(root, followlinks=False):
        dirs[:] = sorted(d for d in dirs if d not in skip)
        for name in sorted(names):
            path = Path(folder) / name
            if name in skip or path.is_symlink() or not path.is_file():
                continue
            yield _File(f"{prefix}/{path.relative_to(root).as_posix()}", path)


def _open(path: Path) -> BinaryIO:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError("not a regular file")
    return os.fdopen(fd, "rb")


def _fetch_missing(folder: Path) -> None:
    """S3 mode: bring back what was moved out of the local copy."""
    if is_s3():
        s3.download_prefix(rel_key(folder), folder, skip=lambda rel: (folder / rel).exists())


class _Sink:
    """What ``ZipFile`` writes into. It has no ``tell``, so nothing is ever rewritten."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data: bytes) -> int:
        self._parts.append(bytes(data))
        return len(data)

    def flush(self) -> None: ...

    def take(self) -> bytes:
        out = b"".join(self._parts)
        self._parts.clear()
        return out


async def stream_export(sessions: Sessions, user_id: str) -> AsyncGenerator[bytes]:
    """The zip, in pieces. Ends early (a broken download) if reading a file fails midway;
    one that cannot be opened is named in ``not_included.txt``."""
    sink = _Sink()
    archive = zipfile.ZipFile(cast("Any", sink), "w", allowZip64=True)
    now = datetime.now(UTC)
    missing: list[str] = []

    async def add(name: str, source: AsyncIterator[bytes], *, stored: bool = False):
        info = zipfile.ZipInfo(name, date_time=now.timetuple()[:6])
        info.compress_type = zipfile.ZIP_STORED if stored else zipfile.ZIP_DEFLATED
        info.external_attr = 0o600 << 16
        with archive.open(info, "w", force_zip64=True) as entry:
            async for chunk in source:
                await asyncio.to_thread(entry.write, chunk)
                if out := sink.take():
                    yield out
        if out := sink.take():
            yield out

    async def add_text(name: str, text: str):
        async def once() -> AsyncIterator[bytes]:
            yield text.encode()

        async for out in add(name, once()):
            yield out

    async def add_files(files: Iterator[_File]):
        while (file := await asyncio.to_thread(next, files, None)) is not None:
            try:
                handle = await asyncio.to_thread(_open, file.path)
            except OSError:
                missing.append(f"{file.name}: could not be read")
                continue

            async def chunks(handle: BinaryIO = handle) -> AsyncIterator[bytes]:
                while data := await asyncio.to_thread(handle.read, _CHUNK):
                    yield data

            with handle:
                stored = file.path.suffix.lower() in _STORED
                async for out in add(file.name, chunks(), stored=stored):
                    yield out

    async with sessions() as session:
        user = await session.get(User, user_id)
        account = _row(user) if user is not None else {}
        logs = list(
            await session.scalars(
                select(EventLog).where(EventLog.user_id == user_id).order_by(EventLog.id)
            )
        )
        withdrawn: set[str] = set()
        for row in logs:
            try:
                await ensure_log_usable(session, row)
            except HTTPException:
                withdrawn.add(row.id)
        module_ids = list(
            await session.scalars(
                select(ModuleReview.module_id).where(ModuleReview.uploader_id == user_id)
            )
        )

    who = account.get("email") or account.get("name") or user_id
    async for out in add_text("README.txt", README.format(who=who, at=f"{now:%Y-%m-%d %H:%M}")):
        yield out
    async for out in add_text(
        "data/account.json", json.dumps(account, default=str, ensure_ascii=False, indent=2)
    ):
        yield out
    for model, where in owned_tables(user_id):
        folder = "data/usage" if model in _USAGE else "data"
        name = f"{folder}/{model.__tablename__}.ndjson"
        async for out in add(name, _ndjson(sessions, model, where)):
            yield out

    settings = get_settings()
    for row in logs:
        if row.id in withdrawn:
            missing.append(f"files of log {row.id}: its dataset was withdrawn")
            continue
        for kind, root in (
            ("event_logs", settings.event_logs_dir_for(user_id)),
            ("module_results", settings.module_results_dir_for(user_id)),
        ):
            folder_path = root / row.id
            try:
                await asyncio.to_thread(_fetch_missing, folder_path)
            except s3.StorageError as exc:
                log.warning("account_export.storage_failed", log_id=row.id, error=str(exc))
                missing.append(f"files/{kind}/{row.id}: the storage could not be reached")
            async for out in add_files(_files_below(folder_path, f"files/{kind}/{row.id}")):
                yield out

    results = settings.module_results_dir_for(user_id)
    if results.is_dir():
        for other in sorted({p.name for p in results.iterdir()} - {row.id for row in logs}):
            missing.append(f"results on log {other}: the log belongs to somebody else")

    uploads = settings.uploaded_modules_dir
    for module_id in module_ids:
        for source in (uploads / module_id, *sorted(uploads.glob(f".pending-{module_id}-*"))):
            files = _files_below(
                source, f"uploaded_modules/{source.name}", frozenset(BUILD_ARTIFACT_NAMES)
            )
            async for out in add_files(files):
                yield out

    if missing:
        async for out in add_text("not_included.txt", "\n".join(missing) + "\n"):
            yield out
    archive.close()
    yield sink.take()


__all__ = ["owned_tables", "stream_export"]
