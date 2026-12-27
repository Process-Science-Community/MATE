"""SSRF guard for server-side fetches of user-supplied URLs.

MATE fetches URLs that a logged-in user controls in two places: the
"import from URL" event-log import (``services.log_aggregates._download``) and a
self-hosted AI provider's ``base_url`` (``ai_guidance`` / ``routes.ai``). Without
a guard, a user could point either at an internal address the API container can
reach — other containers, the host, the university network, or a cloud-metadata
endpoint — and use the server as a proxy (SSRF), reading back internal responses.

``assert_public_url`` enforces, before any connection:

- scheme is ``http`` or ``https`` (no ``file://``, ``gopher://``, ``ftp://`` …);
- the host resolves only to **public** addresses — every A/AAAA record is
  rejected if it is loopback, private, link-local (incl. ``169.254.0.0/16`` /
  ``fd00::/8`` / cloud metadata), unspecified, reserved or multicast.

Use ``PublicOnlyTransport`` for the request itself. It runs that check on every
request, redirect hops included, and connects to the address it has just checked.
A name that resolves to a public address for the check and to an internal one for
the connection (DNS rebinding) therefore reaches nothing.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator
from typing import cast
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

_ALLOWED_SCHEMES = frozenset({"http", "https"})


def _is_public(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    # is_global also leaves out ranges with no flag of their own: the shared provider
    # space 100.64.0.0/10, which hosts use for internal networks too.
    if not addr.is_global or (isinstance(addr, ipaddress.IPv6Address) and addr.is_site_local):
        return False
    return not (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _reject(detail: str) -> HTTPException:
    # 400, not 403: don't confirm reachability of internal hosts to the caller.
    return HTTPException(status_code=400, detail=detail)


async def assert_public_url(url: str) -> list[str]:
    """Validate ``url`` for a server-side fetch; return its resolved public IPs.

    Raises ``HTTPException(400)`` on a non-http(s) scheme, an unresolvable host,
    or any address that is not public.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() not in _ALLOWED_SCHEMES:
        raise _reject("Only http and https URLs can be imported.")
    host = parts.hostname
    if not host:
        raise _reject("The URL has no host.")
    # A bare IP literal in the URL: check it directly (no DNS).
    try:
        ipaddress.ip_address(host)
        literal = True
    except ValueError:
        literal = False

    if literal:
        if not _is_public(host):
            raise _reject("That address is not allowed.")
        return [host]

    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, parts.port or (443 if parts.scheme == "https" else 80), proto=socket.IPPROTO_TCP
        )
    except socket.gaierror as exc:
        raise _reject("The URL's host could not be resolved.") from exc

    ips = {info[4][0] for info in infos}
    if not ips:
        raise _reject("The URL's host could not be resolved.")
    for ip in ips:
        if not _is_public(ip):
            raise _reject("That host resolves to a non-public address and is not allowed.")
    # IPv4 first: a container often has no IPv6 route.
    return sorted(ips, key=lambda ip: (":" in ip, ip))


class PublicOnlyTransport(httpx.AsyncHTTPTransport):
    """Connects only to addresses ``assert_public_url`` has accepted."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        ips = await assert_public_url(str(request.url))
        for ip in ips:
            # The Host header is already set; TLS still names and verifies the host.
            pinned = httpx.Request(
                request.method,
                request.url.copy_with(host=ip),
                headers=request.headers,
                stream=request.stream,
                extensions={**request.extensions, "sni_hostname": request.url.host},
            )
            try:
                return await super().handle_async_request(pinned)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                if ip == ips[-1]:
                    raise
        raise AssertionError("assert_public_url returns at least one address")


# A model list or an answer is a few hundred KB.
_MAX_ANSWER_BYTES = 32 * 1024 * 1024


class _Capped(httpx.AsyncByteStream):
    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self._stream = stream

    async def __aiter__(self) -> AsyncIterator[bytes]:
        received = 0
        async for chunk in self._stream:
            received += len(chunk)
            if received > _MAX_ANSWER_BYTES:
                raise httpx.ReadError("The AI provider's answer is too large.")
            yield chunk

    async def aclose(self) -> None:
        await self._stream.aclose()


class ProviderTransport(PublicOnlyTransport):
    """For an AI provider whose address a user chose: what it answers is kept in memory, so
    it may neither be endless nor a few KB of gzip that unpack to gigabytes."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        request.headers["Accept-Encoding"] = "identity"
        response = await super().handle_async_request(request)
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            await response.aclose()
            raise httpx.ReadError("The AI provider sent a compressed answer nobody asked for.")
        response.stream = _Capped(cast("httpx.AsyncByteStream", response.stream))
        return response
