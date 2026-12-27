"""SSRF guard: server-side fetches of user URLs may only reach public addresses."""

from __future__ import annotations

import asyncio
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
