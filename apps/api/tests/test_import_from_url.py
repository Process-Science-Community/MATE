"""Import-from-URL downloads: streamed to disk, capped, never inflated in memory.

httpx transparently undoes a `Content-Encoding`, so a hostile server could
otherwise answer with a few KB of gzip that expand to gigabytes of RAM.
"""

from __future__ import annotations

import gzip
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

from mate.api.services import log_aggregates
from mate.api.storage.admission import Grant

# Room for every download here; test_storage_limits.py covers a user who has none.
_GRANT = Grant(user_id="u", size=10**9, new_logs=1, path=None)


def _serve(
    monkeypatch: pytest.MonkeyPatch, handler: Callable[[httpx.Request], httpx.Response]
) -> None:
    monkeypatch.setattr(log_aggregates, "PublicOnlyTransport", lambda: httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_gzip_encoded_download_is_stored_raw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bomb = gzip.compress(bytes(16 * 1024 * 1024))  # 16 MiB of zeros, ~16 KB on the wire

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(
            200, stream=httpx.ByteStream(bomb), headers={"content-encoding": "gzip"}
        )

    _serve(monkeypatch, handler)
    dest = tmp_path / "original.csv"
    await log_aggregates._download("https://93.184.216.34/log.csv", dest, _GRANT)  # pyright: ignore[reportPrivateUsage]

    # Still compressed: the importer unpacks it later, behind the zip-bomb guards.
    assert dest.read_bytes() == bomb


@pytest.mark.asyncio
async def test_download_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from mate.api.config import get_settings

    monkeypatch.setattr(get_settings(), "max_upload_bytes", 1024)
    _serve(monkeypatch, lambda _request: httpx.Response(200, stream=httpx.ByteStream(b"x" * 4096)))

    with pytest.raises(HTTPException) as caught:
        await log_aggregates._download("https://93.184.216.34/log.csv", tmp_path / "o.csv", _GRANT)  # pyright: ignore[reportPrivateUsage]
    assert caught.value.status_code == 413
    assert len((tmp_path / "o.csv").read_bytes()) <= 1024


@pytest.mark.asyncio
async def test_undecodable_encoding_and_http_errors_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _serve(
        monkeypatch,
        lambda _request: httpx.Response(200, content=b"\x1b", headers={"content-encoding": "br"}),
    )
    with pytest.raises(HTTPException) as caught:
        await log_aggregates._download("https://93.184.216.34/log.csv", tmp_path / "a.csv", _GRANT)  # pyright: ignore[reportPrivateUsage]
    assert caught.value.status_code == 415

    _serve(monkeypatch, lambda _request: httpx.Response(404))
    with pytest.raises(HTTPException) as caught:
        await log_aggregates._download("https://93.184.216.34/log.csv", tmp_path / "b.csv", _GRANT)  # pyright: ignore[reportPrivateUsage]
    assert caught.value.status_code == 400
