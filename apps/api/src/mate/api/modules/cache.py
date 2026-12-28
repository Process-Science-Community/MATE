"""Per-(user_id, log_id, module_id) result cache (§5.5).

Stores under ``data/users/{user_id}/module_results/{log_id}/{module_id}/{key}.{ext}``.
We serialise dicts/lists/scalars to JSON; pandas DataFrames to Parquet; bytes
verbatim. Module authors decide what to cache; the SDK only mediates the
filesystem layout.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import platform
import re
import shutil
import threading
import zlib
from datetime import UTC, datetime
from functools import lru_cache
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from packaging.version import InvalidVersion, Version

from mate.api import __version__
from mate.api.build import build_commit
from mate.api.config import get_settings
from mate.api.path_segments import safe_segment
from mate.api.storage import eviction
from mate.api.storage import sync as storage_sync
from mate.api.storage.free_space import ensure_free_space

# Next to an entry: what it was computed with (`Stamp`).
STAMP_SUFFIX = ".rev"
# Filter variants kept per log and module (`ResultCache._drop_old_variants`).
MAX_FILTER_VARIANTS = 20
# An entry and its stamp change together. shortcut: per API process, like the jobs that
# write; several API processes would need the revision inside the entry.
_LOCKS = [threading.Lock() for _ in range(64)]


if TYPE_CHECKING:
    from mate.api.db.models import EventLog


_RESULT_LIBRARIES = ("pm4py", "duckdb", "pandas", "numpy")
_DIST_INFO = re.compile(r"([A-Za-z0-9._]+)-([A-Za-z0-9.+!_]+)\.dist-info")


def _canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


@lru_cache(maxsize=1)
def software_versions() -> dict[str, str]:
    """What this process computes with, besides the module: MATE and its commit, Python and
    the libraries whose version can change a result."""
    versions = {
        "mate": __version__,
        "commit": build_commit(),
        "python": platform.python_version(),
    }
    for name in _RESULT_LIBRARIES:
        with contextlib.suppress(metadata.PackageNotFoundError):
            versions[name] = metadata.version(name)
    return versions


def module_software(
    site_packages: Path, packages: list[str], *, own_process: bool
) -> dict[str, str]:
    """`software_versions` for a module with its own packages.

    A module in its own process computes with its own Python and pandas, not with the platform's. One
    in the API's process can meet both (`ctx.run_in_process` prefers its own), so both are
    named. Reads folder names only: the packages of an upload are not trusted."""
    installed: dict[str, str] = {}
    if site_packages.is_dir():
        for entry in site_packages.iterdir():
            if found := _DIST_INFO.fullmatch(entry.name):
                installed[_canonical(found[1])] = found[2]
    versions = dict(software_versions())
    if own_process:
        for name in _RESULT_LIBRARIES:
            versions.pop(name, None)
        with contextlib.suppress(OSError):
            config = (site_packages.parents[2] / "pyvenv.cfg").read_text()
            if own := re.search(r"^version_info\s*=\s*(\d+(?:\.\d+)+)", config, re.MULTILINE):
                versions["python"] = own[1]
    declared = [m[0] for p in packages if (m := re.match(r"[A-Za-z0-9._-]+", p.strip()))]
    for name in dict.fromkeys(map(_canonical, (*_RESULT_LIBRARIES, *declared))):
        if (version := installed.get(name)) is not None and versions.get(name) != version:
            versions[f"{name} (module's own)" if name in versions else name] = version
    return versions


class DataVersion(NamedTuple):
    """Which state of a log's data a context works on. Every import, committed filter and
    cell edit raises the revision."""

    revision: int
    changed_at: datetime | None

    @classmethod
    def of(cls, log: EventLog) -> DataVersion:
        changes = [t for t in (log.imported_at, log.last_edited_at) if t is not None]
        return cls(int(log.data_revision or 0), max(changes, default=None))


class Stamp(NamedTuple):
    """What a stored result was computed with. A field nobody recorded is ``None``."""

    revision: int
    module_version: str | None = None
    computed_at: datetime | None = None
    # The analysis settings (`dataset_config.recorded_settings`) and `module_software`. For
    # the reader only: neither makes a result outdated.
    settings: dict[str, Any] | None = None
    software: dict[str, str] | None = None
    # `{"id", "version"}` of the submodule that computed it. Submodules store in their
    # parent's folder, and `module_version` is the parent's.
    submodule: dict[str, str] | None = None

    @classmethod
    def parse(cls, text: str) -> Stamp:
        """``ValueError`` for anything that is not a stamp. Before versions were recorded
        the file held the bare revision, which is also what a dataset copy writes."""
        raw = json.loads(text)
        if isinstance(raw, int):
            return cls(raw)
        try:
            at = raw.get("computed_at")
            settings, software = raw.get("settings"), raw.get("software")
            submodule = raw.get("submodule")
            return cls(
                int(raw["revision"]),
                raw.get("module_version"),
                datetime.fromisoformat(at) if at else None,
                cast("dict[str, Any]", settings) if isinstance(settings, dict) else None,
                cast("dict[str, str]", software) if isinstance(software, dict) else None,
                cast("dict[str, str]", submodule) if isinstance(submodule, dict) else None,
            )
        except (AttributeError, KeyError, TypeError) as exc:
            raise ValueError("not a result stamp") from exc

    def dump(self) -> str:
        at = self.computed_at
        return json.dumps(
            {
                "revision": self.revision,
                "module_version": self.module_version,
                "computed_at": at.isoformat() if at else None,
                "settings": self.settings,
                "software": self.software,
                "submodule": self.submodule,
            },
            default=str,
        )


def _at_least(version: str, since: str) -> bool:
    try:
        return Version(version) >= Version(since)
    except InvalidVersion:
        return False


def filter_variant(filters: list[dict[str, Any]]) -> str:
    """The cache namespace of a page's or dashboard's own filter."""
    return hashlib.sha1(json.dumps(filters, sort_keys=True, default=str).encode()).hexdigest()[:16]


def result_dir(user_id: str, log_id: str, module_id: str, variant: str | None = None) -> Path:
    """Where a module's results for a log live. Creates nothing."""
    base = get_settings().module_results_dir_for(user_id)
    folder = base / safe_segment(log_id, "log id") / safe_segment(module_id, "module id")
    return folder / f"_v_{variant}" if variant else folder


class ResultCache:
    def __init__(
        self,
        log_id: str,
        module_id: str,
        user_id: str,
        root: Path | None = None,
        variant: str | None = None,
        data_version: DataVersion | None = None,
        current_only: bool = False,
        module_version: str | None = None,
        settings: dict[str, Any] | None = None,
        software: dict[str, str] | None = None,
        submodule: dict[str, str] | None = None,
    ) -> None:
        self._data_version = data_version
        self._submodule = submodule
        self._settings = settings
        self._software = software
        self._module_version = module_version
        # For readers that cannot ask (an AI prompt): an outdated entry does not exist.
        self._current_only = current_only
        # Entries the module itself accepted with ``is_current(key, since=...)``.
        self._accepted: set[str] = set()
        base = root or get_settings().module_results_dir_for(user_id)
        self.dir = base / safe_segment(log_id, "log id") / safe_segment(module_id, "module id")
        # ``variant`` isolates an ephemeral dataset view (a dashboard's
        # column/time filter) into its own sub-namespace. Without it a
        # filtered request would collide with - and serve - the unfiltered
        # cache, since the freshness check only watches the (unchanged)
        # parquet mtime. ``None`` keeps the canonical, committed-filter cache
        # at the module root, and ``clear()``'s rmtree still wipes variants.
        self._is_variant = bool(variant)
        if variant:
            self.dir = self.dir / f"_v_{variant}"
        self.dir.mkdir(parents=True, exist_ok=True)

    @property
    def revision(self) -> int | None:
        """The data revision of the log this context works on."""
        return self._data_version.revision if self._data_version is not None else None

    def _candidate(self, key: str) -> Path:
        if "/" in key or ".." in key:
            raise ValueError(f"Invalid cache key {key!r} - must be a flat name.")
        return self.dir / key

    async def get(self, key: str) -> Any:
        if not await self._visible(key):
            return None
        return await asyncio.to_thread(self._get_sync, key)

    async def _visible(self, key: str) -> bool:
        """Whether this reader may see the entry. A ``current_only`` reader sees what the
        module shows its users: results of the running version, and older ones it accepted."""
        if not self._current_only or key.startswith("__") or key in self._accepted:
            return True
        return await self.is_current(key)

    def _get_sync(self, key: str) -> Any:
        # Lease the dir so the S3 cache reaper can't evict it mid-read; in S3
        # mode pull this module's outputs down if the cache is cold (once per dir
        # per process). No-op in local mode / warm cache.
        with eviction.LeaseDir(self.dir):
            storage_sync.hydrate_dir_sync(self.dir)
            for ext in ("json", "parquet", "bin"):
                path = self._candidate(f"{key}.{ext}")
                if not path.exists():
                    continue
                if ext == "json":
                    return json.loads(path.read_text())
                if ext == "parquet":
                    import pandas as pd

                    return pd.read_parquet(path)
                if ext == "bin":
                    return path.read_bytes()
        return None

    async def set(self, key: str, value: Any) -> None:
        await asyncio.to_thread(self._set_and_persist, key, value)

    def _set_and_persist(self, key: str, value: Any) -> None:
        ensure_free_space()
        # One lease spans write + upload so the reaper can't reclaim the dir
        # between the local write and its S3 persist.
        with eviction.LeaseDir(self.dir):
            with self._lock(key):
                if self._is_newer(key):
                    return
                stamp = self._candidate(f"{key}{STAMP_SUFFIX}")
                if self._data_version is None:
                    stamp.unlink(missing_ok=True)
                elif not stamp.exists():
                    stamp.write_text("-1")  # not current until the real stamp is there
                self._set_sync(key, value)
                # The state when the context was made, so a change during the computation
                # makes the result outdated.
                if self._data_version is not None:
                    made = Stamp(
                        self._data_version.revision,
                        self._module_version,
                        datetime.now(UTC).replace(microsecond=0),
                        self._settings,
                        self._software or software_versions(),
                        self._submodule,
                    )
                    stamp.write_text(made.dump())
            storage_sync.persist_dir_sync(self.dir)
        if self._is_variant:
            self._drop_old_variants()

    def _drop_old_variants(self) -> None:
        """Keep the newest filter variants. Every filter anyone tries (the people a
        dashboard is shared with included) stores its results in the owner's folder."""

        def written(path: Path) -> float:
            try:
                return path.stat().st_mtime
            except OSError:  # another request removed it
                return 0.0

        variants = sorted(self.dir.parent.glob("_v_*"), key=written, reverse=True)
        for old in variants[MAX_FILTER_VARIANTS:]:
            if old != self.dir:
                shutil.rmtree(old, ignore_errors=True)
                storage_sync.delete_dir_remote_sync(old)

    def _lock(self, key: str) -> threading.Lock:
        return _LOCKS[zlib.crc32(str(self.dir / key).encode()) % len(_LOCKS)]

    def _is_newer(self, key: str) -> bool:
        """Whether the entry was made on newer data than this context has: a run that
        started before the change must not replace or delete it."""
        if self._data_version is None:
            return False
        try:
            stamp = Stamp.parse(self._candidate(f"{key}{STAMP_SUFFIX}").read_text())
        except (OSError, ValueError):
            return False
        return stamp.revision > self._data_version.revision

    async def is_current(self, key: str, *, since: str | None = None) -> bool:
        """Whether there is an entry and it was computed on the log's current data by the
        module version that runs now, or by any version from ``since`` on.

        A stamp without a version (a dataset copy, whose run checks the version) counts as
        current. An entry without a stamp is older than every version that writes stamps, so
        only ``since="0"`` accepts it."""
        current = await asyncio.to_thread(self.is_current_sync, key, since)
        if current:
            self._accepted.add(key)
        else:
            self._accepted.discard(key)
        return current

    def is_current_sync(self, key: str, since: str | None = None) -> bool:
        with eviction.LeaseDir(self.dir):
            storage_sync.hydrate_dir_sync(self.dir)
            entry = next((p for p in self._files(key) if p.exists()), None)
            if entry is None:
                return False
            if self._data_version is None:
                return True
            try:
                stamp = Stamp.parse(self._candidate(f"{key}{STAMP_SUFFIX}").read_text())
                return stamp.revision == self._data_version.revision and (
                    stamp.module_version is None
                    or self._module_version in (None, stamp.module_version)
                    or (since is not None and _at_least(stamp.module_version, since))
                )
            except ValueError:  # being written
                return False
            except OSError:
                # From before the stamps, or written into the folder directly: nothing says
                # which version computed it. shortcut: with S3 storage a file downloaded again
                # carries the date of its download, so with ``since="0"`` an outdated entry of
                # that age can count as current until it is written again.
                if self._module_version is not None and not (since and _at_least("0", since)):
                    return False
                changed_at = self._data_version.changed_at
                written = datetime.fromtimestamp(entry.stat().st_mtime, UTC).replace(tzinfo=None)
                return changed_at is None or written >= changed_at

    def _files(self, key: str) -> list[Path]:
        return [self._candidate(f"{key}.{ext}") for ext in ("json", "parquet", "bin")]

    def _set_sync(self, key: str, value: Any) -> None:
        # Pick the encoding by type.
        try:
            import pandas as pd
        except ModuleNotFoundError:  # pragma: no cover - pandas is a platform dep
            pd = None  # type: ignore[assignment]

        if pd is not None and hasattr(pd, "DataFrame") and isinstance(value, pd.DataFrame):
            path = self._candidate(f"{key}.parquet")
            value.to_parquet(path, engine="pyarrow", compression="zstd", index=False)
            return
        if isinstance(value, (bytes, bytearray)):
            path = self._candidate(f"{key}.bin")
            path.write_bytes(bytes(value))
            return
        path = self._candidate(f"{key}.json")
        path.write_text(json.dumps(value, default=str))

    async def exists(self, key: str) -> bool:
        if not await self._visible(key):
            return False
        return any(path.exists() for path in self._files(key))

    async def delete(self, key: str) -> None:
        with self._lock(key):
            if self._is_newer(key):
                return
            for path in [*self._files(key), self._candidate(f"{key}{STAMP_SUFFIX}")]:
                path.unlink(missing_ok=True)

    def clear(self, *, keep_reserved: bool = False) -> None:
        """Drop every cached result in this namespace, filter variants included.

        ``keep_reserved`` leaves the platform's own ``__*`` entries in place - the
        stored AI guidance (``__ai_guidance``) shares this directory but is not a
        module result, and it re-validates itself against a hash of the module's
        output, so a recompute never needs to throw it away.
        """
        if self.dir.exists():
            if keep_reserved:
                for path in list(self.dir.iterdir()):
                    if path.is_file() and path.name.startswith("__"):
                        continue
                    if path.is_dir():
                        shutil.rmtree(path)
                    else:
                        path.unlink()
            else:
                shutil.rmtree(self.dir)
                self.dir.mkdir(parents=True, exist_ok=True)
        # Drop the mirrored outputs from S3 too, so a cold cache doesn't
        # re-hydrate stale results (no-op in local mode). What was kept is
        # re-uploaded so the mirror matches the local directory.
        storage_sync.delete_dir_remote_sync(self.dir)
        if keep_reserved:
            storage_sync.persist_dir_sync(self.dir)
