"""POST/GET/DELETE /api/v1/event-logs - the import surface (§6, §13)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

import aiofiles
import structlog
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, HttpUrl
from sqlalchemy import select

from mate.api.auth import (
    CurrentUserDep,
    get_owned_event_log,
    get_owned_folder,
)
from mate.api.db.models import EventLog
from mate.api.db.session import SessionDep
from mate.api.hub import gate as hub_gate
from mate.api.hub import service as hub_service
from mate.api.ingest import staging
from mate.api.ingest.archive import (
    ArchiveEntry,
    ArchiveListing,
    extract_member,
    inspect_archive,
)
from mate.api.ingest.compression import DecompressionLimitError, decompressed, human_bytes
from mate.api.ingest.detect import (
    detect_format,
    original_extension,
    sniff_format,
)
from mate.api.ingest.dispatch import IMPORT_JOB_TYPE, describe_upload
from mate.api.ingest.probe import ProbeResult, probe_staged
from mate.api.ingest.storage import log_paths
from mate.api.jobs.runtime import JobRuntime, get_job_runtime
from mate.api.jobs.slots import PlatformBusyError
from mate.api.modules.reads import busy_error
from mate.api.schemas.event_logs import (
    ArchiveMember,
    ArchiveProbeResponse,
    CsvColumnMapping,
    EventLogCreateResponse,
    EventLogDetail,
    EventLogSummary,
    EventLogUpdate,
    ExtractMemberRequest,
    JsonColumnMapping,
    JsonProbeResponse,
    LogProbeResponse,
    ProbeColumn,
    RemapColumnRoles,
    SourceDataset,
    StageResponse,
    XmlColumnMapping,
    XmlProbeResponse,
)

# The from-url / reimport / remap / duplicate / delete bodies live in the
# service layer so the MCP toolset can reuse them; these routes are thin
# adapters over it.
from mate.api.services import log_aggregates
from mate.api.storage import admission
from mate.api.uuid7 import uuid7_str

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/event-logs", tags=["event-logs"])


def _runtime_dep() -> JobRuntime:
    return get_job_runtime()


_RuntimeDep = Annotated[JobRuntime, Depends(_runtime_dep)]

# A mapping probe only needs a sample of the file; cap the streamed upload so a
# hostile multi-GB body can't exhaust the parser/disk. The real import has its
# own (larger) decompression cap; this is just for the cheap wizard probe.
_PROBE_MAX_UPLOAD_BYTES = 256 * 1024 * 1024


async def _stream_upload_capped(
    file: UploadFile, dest: Path, limit: int = _PROBE_MAX_UPLOAD_BYTES
) -> None:
    """Stream an upload to ``dest``, rejecting with 413 once it exceeds ``limit``."""
    written = 0
    async with aiofiles.open(dest, "wb") as out:
        while chunk := await file.read(1024 * 1024):
            written += len(chunk)
            if written > limit:
                raise HTTPException(
                    status_code=413,
                    detail=f"File is larger than {human_bytes(limit)}; upload a smaller sample.",
                )
            await out.write(chunk)


@router.post(
    "/stage",
    response_model=StageResponse,
)
async def stage_event_log(
    user: CurrentUserDep,
    file: Annotated[
        UploadFile,
        File(
            description="XES, CSV, XML, JSON, or OCEL (.jsonocel/.xmlocel/.sqlite) upload, "
            "optionally compressed (.gz/.bz2/.xz/.zip), or a .zip / .tar(.gz/.bz2/.xz) "
            "archive holding several of them"
        ),
    ],
) -> LogProbeResponse | ArchiveProbeResponse:
    """Stage an upload and describe its columns for the import wizard.

    The bytes are written once, under `data/staging/{user}/{token}/`, and then
    sampled: the response carries the source columns with real example values
    plus the role mapping the import *would* apply (`roles`) and how confident
    each guess is (`quality`). Nothing is created in the database - the client
    posts `staging_token` back to `POST /event-logs` to confirm, or walks away
    and lets the TTL sweep reclaim the bytes.

    An archive holding several event logs answers with an `ArchiveProbeResponse`
    (`kind: "archive"`) instead: its members, none of them unpacked yet. The
    client stages the ones the user picks with `POST /event-logs/stage/{token}/extract`.
    """
    if file.filename is None:
        raise HTTPException(status_code=400, detail="Upload is missing a filename.")

    try:
        coarse_format = detect_format(file.filename)
    except ValueError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc

    token = uuid7_str()
    root = staging.staging_root(user.id, token)
    async with admission.admit(user.id, size=file.size, path=root):
        return await _stage_upload(user.id, token, root, file, file.filename, coarse_format)


async def _stage_upload(
    user_id: str, token: str, root: Path, file: UploadFile, filename: str, coarse_format: str
) -> LogProbeResponse | ArchiveProbeResponse:
    await asyncio.to_thread(staging.create_staging_dir, user_id, token)
    staged_path = root / f"original.{original_extension(filename, coarse_format).lstrip('.')}"

    try:
        async with aiofiles.open(staged_path, "wb") as out:
            while chunk := await file.read(1024 * 1024):
                await out.write(chunk)

        # By content, not by name: a `.csv` that is really a zip of three CSVs
        # still gets the picker.
        listing = await _inspect_staged_archive(staged_path)
        if listing is not None and len(listing.importable) > 1:
            await asyncio.to_thread(
                staging.write_manifest,
                root,
                {"kind": "archive", "filename": filename, "archive": listing.as_dict()},
            )
            return _archive_response(token, filename, staged_path, listing)
        if listing is not None and listing.kind == "tar" and listing.importable:
            # A tar is one stream: unpack its lone log once, here, instead of
            # re-reading the whole archive on every probe and (re)import.
            member = listing.importable[0]
            probe, _written = await _stage_member(user_id, staged_path, member)
            await asyncio.to_thread(shutil.rmtree, root, True)
            return probe

        return await _describe_staged(
            user_id, token, root, staged_path, filename=filename, coarse_format=coarse_format
        )
    except Exception:
        # Never leave bytes behind for a staging attempt that failed - the TTL
        # sweep would eventually get them, but a 415 should cost nothing.
        await asyncio.to_thread(shutil.rmtree, root, True)
        raise


@router.post(
    "/stage/{token}/extract",
    response_model=LogProbeResponse,
)
async def extract_staged_member(
    token: str,
    body: ExtractMemberRequest,
    user: CurrentUserDep,
) -> LogProbeResponse:
    """Stage one member of a staged archive as an upload of its own.

    The member is unpacked into a fresh staging slot - bounded by its declared
    size and by what is left of the archive's budget - and probed like any
    other upload, so it is confirmed with `POST /event-logs` exactly like a
    single file. Asking for the same member again answers from its existing
    slot instead of unpacking it twice.
    """
    archive = await asyncio.to_thread(staging.resolve_staged, user.id, token)
    listing = archive.archive if archive is not None and archive.kind == "archive" else None
    if archive is None or listing is None:
        raise HTTPException(
            status_code=404,
            detail="This archive is no longer staged - it expired or was discarded. "
            "Choose the file again.",
        )
    entry = listing.get(body.member)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{body.member!r} is not in this archive.")
    if not entry.importable:
        raise HTTPException(
            status_code=413 if entry.unsafe else 422, detail=f"{entry.name}: {entry.reason}"
        )

    async with staging.lock_for(user.id, token):
        manifest = await asyncio.to_thread(staging.read_manifest, archive.root)
        extracted: dict[str, str] = dict(manifest.get("extracted") or {})
        previous = extracted.get(entry.path)
        if previous:
            slot = await asyncio.to_thread(staging.resolve_staged, user.id, previous)
            if slot is not None and slot.kind == "log":
                probe = await _probe(user.id, slot.file, slot.source_format)
                return _probe_response(
                    slot.token, slot.file, slot.filename, slot.source_format, probe
                )

        # Every unpack counts, re-unpacks of an already imported member too:
        # the budget bounds what this one upload can ever expand to.
        unpacked = int(manifest.get("unpacked_bytes") or 0)
        if unpacked + entry.size > listing.budget:
            raise HTTPException(
                status_code=413,
                detail=f"Unpacking {entry.name} would take this archive past its "
                f"{human_bytes(listing.budget)} limit - import fewer logs from it.",
            )
        probe, written = await _stage_member(user.id, archive.file, entry)
        extracted[entry.path] = probe.staging_token
        manifest.update(extracted=extracted, unpacked_bytes=unpacked + written)
        await asyncio.to_thread(staging.write_manifest, archive.root, manifest)
        return probe


@router.delete("/stage/{token}", status_code=status.HTTP_204_NO_CONTENT)
async def discard_staged_upload(token: str, user: CurrentUserDep) -> None:
    """Drop a staged upload the wizard is done with: a cancelled import, or an
    archive whose picked members are staged on their own. Unknown tokens are a
    no-op, so the client can always call it."""
    staged = await asyncio.to_thread(staging.resolve_staged, user.id, token)
    if staged is not None:
        await asyncio.to_thread(staged.discard)


async def _inspect_staged_archive(path: Path) -> ArchiveListing | None:
    try:
        return await asyncio.to_thread(inspect_archive, path)
    except DecompressionLimitError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc


async def _stage_member(
    user_id: str, archive_path: Path, entry: ArchiveEntry
) -> tuple[LogProbeResponse, int]:
    """Unpack one archive member into a staging slot of its own and probe it.

    Returns the probe and the bytes unpacked.
    """
    token = uuid7_str()
    root = staging.staging_root(user_id, token)
    # Importable members always carry a format; "csv" only satisfies the checker.
    coarse_format = entry.format or "csv"
    dest = root / f"original.{original_extension(entry.name, coarse_format).lstrip('.')}"
    async with admission.admit(user_id, size=entry.size, path=root):
        return await _unpack_and_probe(user_id, token, archive_path, entry, dest, coarse_format)


async def _unpack_and_probe(
    user_id: str,
    token: str,
    archive_path: Path,
    entry: ArchiveEntry,
    dest: Path,
    coarse_format: str,
) -> tuple[LogProbeResponse, int]:
    root = await asyncio.to_thread(staging.create_staging_dir, user_id, token)
    try:
        try:
            written = await asyncio.to_thread(_unpack_member, archive_path, entry, dest)
        except DecompressionLimitError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=422, detail=f"Could not unpack {entry.name}: {exc}"
            ) from exc
        probe = await _describe_staged(
            user_id, token, root, dest, filename=entry.name, coarse_format=coarse_format
        )
        return probe, written
    except Exception:
        await asyncio.to_thread(shutil.rmtree, root, True)
        raise


def _unpack_member(archive_path: Path, entry: ArchiveEntry, dest: Path) -> int:
    with dest.open("wb") as out:
        return extract_member(archive_path, entry.path, out, limit=entry.size)


async def _describe_staged(
    user_id: str, token: str, root: Path, staged_path: Path, *, filename: str, coarse_format: str
) -> LogProbeResponse:
    """Sniff + probe a staged file and record what was found next to it."""
    try:
        source_format, ocel_flavor = await asyncio.to_thread(
            sniff_format, staged_path, coarse_format, filename=filename
        )
    except DecompressionLimitError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=415, detail=str(exc)) from exc

    probe = await _probe(user_id, staged_path, source_format)
    await asyncio.to_thread(
        staging.write_manifest,
        root,
        {"filename": filename, "source_format": source_format, "ocel_flavor": ocel_flavor},
    )
    return _probe_response(token, staged_path, filename, source_format, probe)


def _probe_plain_xml(path: Path) -> dict[str, Any]:
    from mate.api.ingest.xml_parser import probe_xml

    with decompressed(path) as plain:
        return probe_xml(plain)


def _probe_plain_json(path: Path) -> dict[str, Any]:
    from mate.api.ingest.json_parser import probe_json

    with decompressed(path) as plain:
        return probe_json(plain)


async def _probe(user_id: str, staged_path: Path, source_format: str) -> ProbeResult:
    try:
        return await describe_upload(
            get_job_runtime(), user_id, staged_path, probe_staged, source_format
        )
    except PlatformBusyError as exc:
        raise busy_error() from exc
    except DecompressionLimitError as exc:
        raise HTTPException(status_code=413, detail=str(exc)) from exc
    except Exception as exc:
        log.warning("event_log.probe_failed", format=source_format, error=str(exc))
        raise HTTPException(
            status_code=400, detail=f"Could not read the uploaded file: {exc}"
        ) from exc


def _probe_response(
    token: str, staged_path: Path, filename: str, source_format: str, probe: ProbeResult
) -> LogProbeResponse:
    return LogProbeResponse(
        staging_token=token,
        source_format=source_format,
        log_model="object_centric" if probe.log_model == "object_centric" else "case_centric",
        needs_mapping=probe.needs_mapping,
        columns=[ProbeColumn.model_validate(c, from_attributes=True) for c in probe.columns],
        roles=probe.roles,
        quality=probe.quality,
        events_sampled=probe.events_sampled,
        size_bytes=staged_path.stat().st_size,
        filename=filename,
        delimiter=probe.delimiter,
        event_element=probe.event_element,
        event_path=probe.event_path,
        encoding=probe.encoding,
        encoding_guessed=probe.encoding_guessed,
        lines_above_header=probe.lines_above_header,
    )


def _archive_response(
    token: str, filename: str, staged_path: Path, listing: ArchiveListing
) -> ArchiveProbeResponse:
    return ArchiveProbeResponse(
        staging_token=token,
        filename=filename,
        size_bytes=staged_path.stat().st_size,
        archive_format=listing.label,
        members=[
            ArchiveMember(
                path=e.path,
                name=e.name,
                size_bytes=e.size,
                compressed_bytes=e.packed,
                format=e.format,
                importable=e.importable,
                reason=e.reason,
                unsafe=e.unsafe,
            )
            for e in listing.entries
        ],
        limit_bytes=listing.budget,
    )


@router.post(
    "",
    response_model=EventLogCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_event_log(
    session: SessionDep,
    runtime: _RuntimeDep,
    user: CurrentUserDep,
    file: Annotated[
        UploadFile | None,
        File(
            description="XES, CSV, XML, JSON, or OCEL (.jsonocel/.xmlocel/.sqlite) upload, "
            "optionally compressed (.gz/.bz2/.xz/.zip). Omit when passing staging_token."
        ),
    ] = None,
    staging_token: Annotated[
        str | None,
        Form(description="Token from POST /event-logs/stage - confirms an already-staged upload"),
    ] = None,
    name: Annotated[str | None, Form()] = None,
    csv_mapping: Annotated[str | None, Form(description="JSON-encoded CsvColumnMapping")] = None,
    xml_mapping: Annotated[str | None, Form(description="JSON-encoded XmlColumnMapping")] = None,
    json_mapping: Annotated[str | None, Form(description="JSON-encoded JsonColumnMapping")] = None,
    column_roles: Annotated[
        str | None,
        Form(description="JSON-encoded {role: source column} override, from the wizard"),
    ] = None,
    folder_id: Annotated[str | None, Form()] = None,
) -> EventLogCreateResponse:
    if (file is None) == (staging_token is None):
        raise HTTPException(
            status_code=422,
            detail="Provide either a file upload or a staging_token, not both.",
        )

    staged: staging.StagedUpload | None = None
    if staging_token is not None:
        staged = await asyncio.to_thread(staging.resolve_staged, user.id, staging_token)
        if staged is None:
            raise HTTPException(
                status_code=404,
                detail="This upload is no longer staged - it expired or was already imported. "
                "Choose the file again.",
            )
        if staged.kind == "archive":
            raise HTTPException(
                status_code=409,
                detail="This upload is an archive holding several event logs - stage the "
                "ones to import with POST /event-logs/stage/{token}/extract first.",
            )
        source_filename = staged.filename
        coarse_format = staged.source_format or "csv"
    else:
        assert file is not None  # narrowed by the XOR check above
        if file.filename is None:
            raise HTTPException(status_code=400, detail="Upload is missing a filename.")
        source_filename = file.filename
        try:
            coarse_format = detect_format(file.filename)
        except ValueError as exc:
            raise HTTPException(status_code=415, detail=str(exc)) from exc

    parsed_mapping: CsvColumnMapping | None = None
    if csv_mapping:
        try:
            parsed_mapping = CsvColumnMapping.model_validate(json.loads(csv_mapping))
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid csv_mapping: {exc}") from exc

    parsed_xml_mapping: XmlColumnMapping | None = None
    if xml_mapping:
        try:
            parsed_xml_mapping = XmlColumnMapping.model_validate(json.loads(xml_mapping))
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid xml_mapping: {exc}") from exc

    parsed_json_mapping: JsonColumnMapping | None = None
    if json_mapping:
        try:
            parsed_json_mapping = JsonColumnMapping.model_validate(json.loads(json_mapping))
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid json_mapping: {exc}") from exc

    parsed_roles: dict[str, str] | None = None
    if column_roles:
        try:
            loaded = json.loads(column_roles)
        except json.JSONDecodeError as exc:
            raise HTTPException(status_code=422, detail=f"Invalid column_roles: {exc}") from exc
        if not isinstance(loaded, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in loaded.items()
        ):
            raise HTTPException(
                status_code=422, detail="column_roles must be an object of role → column strings."
            )
        # An empty column is an answer too: the log has no such column, do not guess one.
        parsed_roles = loaded or None

    if folder_id is not None:
        await get_owned_folder(session, folder_id, user.id)

    log_id = uuid7_str()
    paths = log_paths(log_id, user.id)
    # A staged upload is on the disk already and paid for its bytes at /stage.
    size = 0 if file is None else file.size
    async with admission.admit(user.id, size=size, new_logs=1, path=paths.root):
        try:
            # Even a mkdir can take a second while the disk is busy with other uploads.
            await asyncio.to_thread(paths.ensure)
            if staged is not None:
                # Already on disk and already sniffed at /stage time: move the bytes into
                # the log directory instead of re-uploading them.
                original_path = paths.root / staged.file.name
                await asyncio.to_thread(shutil.move, str(staged.file), str(original_path))
                await asyncio.to_thread(staged.discard)
                source_format = staged.source_format
                ocel_flavor = staged.ocel_flavor
            else:
                assert file is not None  # narrowed at the top of the handler
                ext = original_extension(source_filename, coarse_format)
                original_path = paths.original_for(ext)

                async with aiofiles.open(original_path, "wb") as out:
                    while chunk := await file.read(1024 * 1024):
                        await out.write(chunk)

                # Refine the coarse extension guess by inspecting the staged file: plain
                # .json / .xml auto-route to the object-centric (OCEL) or case-centric path,
                # and a bare .zip resolves to its single member's format. ValueError =
                # empty/ambiguous archive → reject before any DB row exists.
                try:
                    source_format, ocel_flavor = await asyncio.to_thread(
                        sniff_format, original_path, coarse_format, filename=source_filename
                    )
                except ValueError as exc:
                    code = 413 if isinstance(exc, DecompressionLimitError) else 415
                    raise HTTPException(status_code=code, detail=str(exc)) from exc

            display_name = (name or source_filename).strip() or source_filename

            session.add(
                EventLog(
                    id=log_id,
                    user_id=user.id,
                    name=display_name,
                    source_format=source_format,
                    source_filename=source_filename,
                    status="importing",
                    folder_id=folder_id,
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            await session.commit()
        except Exception:
            # No row, no bytes: a full disk or a lost database must not leave a folder
            # behind that no log points to.
            await asyncio.to_thread(paths.remove)
            raise

    job_id = await runtime.submit(
        type_=IMPORT_JOB_TYPE,
        user_id=user.id,
        title=f"Import - {display_name}",
        subtitle=f"event_log.import · {source_format}",
        payload={
            "log_id": log_id,
            "source_format": source_format,
            "ocel_flavor": ocel_flavor,
            "original_path": str(original_path),
            "csv_mapping": parsed_mapping.model_dump() if parsed_mapping else None,
            "xml_mapping": parsed_xml_mapping.model_dump() if parsed_xml_mapping else None,
            "json_mapping": parsed_json_mapping.model_dump() if parsed_json_mapping else None,
            "column_roles": parsed_roles,
        },
    )

    log.info(
        "event_log.created",
        log_id=log_id,
        job_id=job_id,
        source_format=source_format,
    )
    return EventLogCreateResponse(log_id=log_id, job_id=job_id)


class ImportFromUrlRequest(BaseModel):
    url: HttpUrl
    name: str | None = None
    csv_mapping: str | None = None  # JSON-encoded CsvColumnMapping
    xml_mapping: str | None = None  # JSON-encoded XmlColumnMapping
    json_mapping: str | None = None  # JSON-encoded JsonColumnMapping


@router.post(
    "/from-url",
    response_model=EventLogCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def create_event_log_from_url(
    body: ImportFromUrlRequest,
    session: SessionDep,
    runtime: _RuntimeDep,
    user: CurrentUserDep,
) -> EventLogCreateResponse:
    """Download a remote XES / XES.GZ / CSV / XML / JSON / OCEL and queue it."""
    log_id, job_id = await log_aggregates.import_log_from_url(
        session,
        runtime,
        user.id,
        url=str(body.url),
        name=body.name,
        csv_mapping=body.csv_mapping,
        xml_mapping=body.xml_mapping,
        json_mapping=body.json_mapping,
    )
    return EventLogCreateResponse(log_id=log_id, job_id=job_id)


@router.post("/probe-xml", response_model=XmlProbeResponse)
async def probe_xml_upload(
    user: CurrentUserDep,
    file: Annotated[UploadFile, File(description="XML file to probe for fields")],
) -> XmlProbeResponse:
    """Inspect an uploaded XML file and return its candidate event element +
    field list. Drives the import-form mapping wizard before the actual upload.

    Authenticated like every other route (login is mandatory), and the sample
    stream is capped so an anonymous/giant upload can't exhaust the parser.
    """
    # Stream the upload to a temp file so the probe can use lxml's path-based
    # parsing without holding the whole document in memory twice.
    fd, tmp_name = tempfile.mkstemp(suffix=".xml", prefix="ff-xml-probe-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        await _stream_upload_capped(file, tmp_path)
        # Accepts compressed uploads (gz/bz2/xz/zip) - same contract as import.
        from mate.api.ingest.xml_parser import autodetect_mapping

        try:
            probe = await describe_upload(get_job_runtime(), user.id, tmp_path, _probe_plain_xml)
        except PlatformBusyError as exc:
            raise busy_error() from exc
        except DecompressionLimitError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Could not parse XML file: {exc}") from exc
        # XES- and OCEL-shaped probes ship without fields - they're handled by
        # the XES / OCEL parser at import time, so the frontend skips the wizard.
        hint = probe.get("format_hint") or "generic"
        mapping = (
            None if hint in ("xes", "ocel") else await asyncio.to_thread(autodetect_mapping, probe)
        )
        return XmlProbeResponse(
            format_hint=hint,
            event_element=probe.get("event_element"),
            events_sampled=int(probe.get("events_sampled") or 0),
            fields=probe.get("fields") or [],
            auto_mapping=mapping,
        )
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


@router.post("/probe-json", response_model=JsonProbeResponse)
async def probe_json_upload(
    user: CurrentUserDep,
    file: Annotated[UploadFile, File(description="JSON file to probe for fields")],
) -> JsonProbeResponse:
    """Inspect an uploaded JSON file and return its candidate event array +
    field list (or flag it as OCEL). Drives the import-form mapping wizard.

    Authenticated, with the same capped sample stream as probe-xml.
    """
    fd, tmp_name = tempfile.mkstemp(suffix=".json", prefix="ff-json-probe-")
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        await _stream_upload_capped(file, tmp_path)
        from mate.api.ingest.json_parser import autodetect_mapping

        try:
            probe = await describe_upload(get_job_runtime(), user.id, tmp_path, _probe_plain_json)
        except PlatformBusyError as exc:
            raise busy_error() from exc
        except DecompressionLimitError as exc:
            raise HTTPException(status_code=413, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"Could not parse JSON file: {exc}"
            ) from exc
        hint = probe.get("format_hint") or "generic"
        mapping = None if hint == "ocel" else await asyncio.to_thread(autodetect_mapping, probe)
        return JsonProbeResponse(
            format_hint=hint,
            event_path=probe.get("event_path"),
            events_sampled=int(probe.get("events_sampled") or 0),
            fields=probe.get("fields") or [],
            auto_mapping=mapping,
        )
    finally:
        with contextlib.suppress(OSError):
            tmp_path.unlink()


@router.get("", response_model=list[EventLogSummary])
async def list_event_logs(
    session: SessionDep,
    user: CurrentUserDep,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
    q: Annotated[str | None, Query()] = None,
) -> list[EventLogSummary]:
    stmt = (
        select(EventLog)
        .where(EventLog.user_id == user.id, EventLog.deleted_at.is_(None))
        .order_by(EventLog.created_at.desc())
    )
    if status_filter:
        stmt = stmt.where(EventLog.status == status_filter)
    if q:
        like = f"%{q.lower()}%"
        stmt = stmt.where(EventLog.name.ilike(like))
    rows = (await session.execute(stmt)).scalars().all()
    sources = await hub_gate.source_datasets_for(session, rows)
    out: list[EventLogSummary] = []
    for r in rows:
        item = EventLogSummary.model_validate(r)
        info = sources.get(r.id)
        if info is not None:
            item.source_dataset = SourceDataset.model_validate(info.as_dict())
        out.append(item)
    return out


@router.get("/{log_id}", response_model=EventLogDetail)
async def get_event_log(log_id: str, session: SessionDep, user: CurrentUserDep) -> EventLogDetail:
    # Exempt from the dataset takedown gate: the web renders the "withdrawn"
    # panel from `source_dataset.status`.
    row = await get_owned_event_log(session, log_id, user.id, allow_unavailable=True)
    return await hub_service.log_detail(session, row, user)


@router.get("/{log_id}/original")
async def download_original(log_id: str, session: SessionDep, user: CurrentUserDep) -> FileResponse:
    """Download your own log as it was uploaded, without filters or cell edits."""
    return await log_aggregates.original_file(await get_owned_event_log(session, log_id, user.id))


@router.delete("/{log_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_event_log(
    log_id: str,
    session: SessionDep,
    runtime: _RuntimeDep,
    user: CurrentUserDep,
) -> None:
    # Exempt from the takedown gate: the owner can always delete a withdrawn copy.
    row = await get_owned_event_log(session, log_id, user.id, allow_unavailable=True)
    await log_aggregates.delete_log_and_data(session, runtime, row, user.id)


@router.patch("/{log_id}", response_model=EventLogDetail)
async def update_event_log(
    log_id: str,
    payload: EventLogUpdate,
    session: SessionDep,
    user: CurrentUserDep,
) -> EventLogDetail:
    row = await get_owned_event_log(session, log_id, user.id)
    if payload.name is not None:
        cleaned = payload.name.strip()
        if not cleaned:
            raise HTTPException(status_code=422, detail="Name cannot be empty.")
        if len(cleaned) > 255:
            raise HTTPException(status_code=422, detail="Name is too long (max 255 characters).")
        row.name = cleaned
    if payload.description is not None:
        # Empty string clears the description; any non-empty value is stored verbatim.
        cleaned_desc = payload.description.strip()
        row.description = cleaned_desc or None
    if payload.column_overrides is not None:
        # Pydantic already enforces dict shape; the schema is open-ended (labels/order/hidden).
        row.column_overrides = payload.column_overrides
    # `folder_id` is explicitly nullable - model_fields_set distinguishes
    # "key wasn't sent" from "explicitly set to null (move to root)".
    if "folder_id" in payload.model_fields_set:
        if payload.folder_id is not None:
            await get_owned_folder(session, payload.folder_id, user.id)
        row.folder_id = payload.folder_id
    if payload.position is not None:
        row.position = payload.position
    await session.commit()
    return await hub_service.log_detail(session, row, user)


@router.post(
    "/{log_id}/reimport",
    response_model=EventLogCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def reimport_event_log(
    log_id: str,
    session: SessionDep,
    runtime: _RuntimeDep,
    user: CurrentUserDep,
) -> EventLogCreateResponse:
    """Re-run the import job using the original upload that's still on disk.

    The CSV mapping (when applicable) is recovered from the previous run's
    `meta.json` so column-mapped CSVs don't need to be re-mapped.
    """
    row = await get_owned_event_log(session, log_id, user.id)
    job_id = await log_aggregates.reimport_log(session, runtime, row, user.id)
    return EventLogCreateResponse(log_id=log_id, job_id=job_id)


@router.post(
    "/{log_id}/remap",
    response_model=EventLogCreateResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def remap_event_log(
    log_id: str,
    body: RemapColumnRoles,
    session: SessionDep,
    runtime: _RuntimeDep,
    user: CurrentUserDep,
) -> EventLogCreateResponse:
    """Re-import the log from its retained original with the user's chosen
    column roles forced. Backs the settings "Column roles" picker - the user
    points case_id / activity / timestamp (+ optional roles) at the right source
    columns and the importer rebuilds everything from scratch.
    """
    row = await get_owned_event_log(session, log_id, user.id)
    job_id = await log_aggregates.remap_log(session, runtime, row, user.id, body.as_roles())
    return EventLogCreateResponse(log_id=log_id, job_id=job_id)


@router.post(
    "/{log_id}/duplicate",
    response_model=EventLogDetail,
    status_code=status.HTTP_201_CREATED,
)
async def duplicate_event_log(
    log_id: str, session: SessionDep, user: CurrentUserDep
) -> EventLogDetail:
    """Fast-clone an event log by copying its on-disk directory.

    Cheaper than re-importing because the parquet outputs already exist; we
    just clone the bytes into a fresh log id and persist a new metadata row
    in the same folder, immediately after the source log.
    """
    src = await get_owned_event_log(session, log_id, user.id)
    duplicate = await log_aggregates.duplicate_log(session, src, user.id)
    return await hub_service.log_detail(session, duplicate, user)
