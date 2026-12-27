"""SSRF guard: server-side fetches of user URLs may only reach public addresses."""

from __future__ import annotations

import asyncio
import gzip
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import HTTPException

from mate.api.net_guard import PublicOnlyTransport, assert_public_url


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/x.csv",  # loopback
        "http://169.254.169.254/latest/meta.csv",  # cloud metadata (link-local)
        "http://10.0.0.5/a.csv",  # private
        "http://192.168.1.1/a.csv",  # private
        "http://[::1]/a.csv",  # IPv6 loopback
        "http://0.0.0.0/a.csv",  # unspecified
        "http://100.64.0.1/a.csv",  # shared provider space, used for internal networks
        "http://[fec0::1]/a.csv",  # site-local
        "http://[::ffff:127.0.0.1]/a.csv",  # loopback, written as IPv6
        "http://[64:ff9b::7f00:1]/a.csv",  # loopback, behind NAT64
        "file:///etc/passwd",  # non-http scheme
        "gopher://x/a",  # non-http scheme
        "http:///a.csv",  # no host
    ],
)
async def test_internal_and_bad_urls_are_blocked(url: str) -> None:
    with pytest.raises(HTTPException) as caught:
        await assert_public_url(url)
    assert caught.value.status_code == 400


@pytest.mark.asyncio
async def test_public_ip_literal_is_allowed() -> None:
    # A literal public IP needs no DNS and must pass.
    assert await assert_public_url("https://93.184.216.34/a.csv") == ["93.184.216.34"]


@pytest.mark.asyncio
async def test_localhost_hostname_resolving_to_loopback_is_blocked() -> None:
    with pytest.raises(HTTPException):
        await assert_public_url("http://localhost/a.csv")


@pytest.mark.asyncio
async def test_request_connects_to_the_checked_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """DNS rebinding: a second lookup must not be able to pick another address."""
    lookups: list[str] = []

    async def fake_dns(host: str, port: int, **_k: Any) -> list[Any]:
        lookups.append(host)
        ip = "93.184.216.34" if len(lookups) == 1 else "127.0.0.1"
        return [(2, 1, 6, "", (ip, port))]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fake_dns)
    sent: list[httpx.Request] = []

    async def record(_self: Any, request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", record)
    async with httpx.AsyncClient(transport=PublicOnlyTransport()) as client:
        resp = await client.get("https://rebind.example/log.xes")
        # Redirects resolve against the name, not the address.
        assert str(resp.url) == "https://rebind.example/log.xes"
        assert sent[0].url.host == "93.184.216.34"
        assert sent[0].headers["host"] == "rebind.example"
        assert sent[0].extensions["sni_hostname"] == "rebind.example"

        with pytest.raises(HTTPException):
            await client.get("https://rebind.example/again")
    assert len(sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("attack", ["endless", "gzip bomb"])
async def test_an_ai_provider_cannot_fill_the_memory(
    monkeypatch: pytest.MonkeyPatch, attack: str
) -> None:
    """Every account may name an address, and the answer is read whole."""
    from mate.api.ai_models import fetch_provider_models

    chunk = bytes(1024 * 1024)
    sent = 0

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal sent
            while sent < 100:
                sent += 1
                yield chunk

    async def answer(_self: Any, request: httpx.Request) -> httpx.Response:
        if attack == "endless":
            return httpx.Response(200, stream=Endless())
        # A server is free to ignore what the request accepts.
        bomb = gzip.compress(chunk * 40)
        return httpx.Response(
            200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(bomb)
        )

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    with pytest.raises(HTTPException) as caught:
        await fetch_provider_models("custom", "key", "https://93.184.216.34/v1")
    assert caught.value.status_code == 502
    assert "answer" in str(caught.value.detail)
    assert sent < 40


@pytest.mark.asyncio
async def test_an_ai_provider_answers_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    from mate.api.ai_models import fetch_provider_models

    async def answer(_self: Any, request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(200, stream=httpx.ByteStream(b'{"data": [{"id": "m1"}]}'))

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    found = await fetch_provider_models("custom", "key", "https://93.184.216.34/v1")
    assert [m.id for m in found.models] == ["m1"]
