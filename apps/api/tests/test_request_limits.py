"""Request limits: what an account, an address without a login and one body may do.

These tests sign in with real tokens, because the limits sit in the login dependency.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from fastapi.params import File
from httpx import ASGITransport, AsyncClient

from mate.api import rate_limit
from mate.api.auth import jwks
from mate.api.config import get_settings
from mate.api.mcp import limits as mcp_limits
from mate.api.middleware.request_guard import body_limit

from . import auth_support
from .auth_support import bearer
from .route_walk import api_routes
from .test_module_processing import wait_until

pytestmark = pytest.mark.asyncio

ORIGIN = "http://localhost:3000"
UPLOAD = "/api/v1/event-logs/stage"
SAMPLE = Path(__file__).parent / "fixtures" / "sample.csv"


@pytest.fixture(autouse=True)
def _fresh_limits() -> None:
    rate_limit.reset_for_tests()
    mcp_limits.reset_for_tests()


@pytest.fixture
def fetches(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Signing keys come from the test; the list grows with every request to Keycloak."""
    calls: list[int] = []

    async def _fetch() -> dict[str, Any]:
        calls.append(1)
        return auth_support.jwks()

    jwks.reset_cache_for_tests()
    monkeypatch.setattr(jwks, "_fetch_jwks", _fetch)
    return calls


@pytest.fixture
async def app(fetches: list[int]) -> AsyncIterator[Any]:
    from mate.api.main import create_app

    app = create_app()
    async with app.router.lifespan_context(app):
        yield app
    jwks.reset_cache_for_tests()


def _client(app: Any, address: str = "10.0.0.1") -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, client=(address, 1)), base_url="http://testserver"
    )


class _Body:
    """A form upload of ``size`` bytes that records how much of it was asked for."""

    def __init__(self, size: int) -> None:
        self.size = size
        self.sent = 0
        self.headers = {"content-type": "multipart/form-data; boundary=b"}

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.csv"\r\n\r\n'
        while self.sent < self.size:
            self.sent += 1024**2
            yield b"x" * 1024**2
        yield b"\r\n--b--\r\n"


async def test_nobody_uploads_without_a_login(app: Any) -> None:
    async with _client(app) as c:
        for headers in ({}, {"Authorization": "Bearer x"}, {"content-length": str(50 * 1024**2)}):
            body = _Body(50 * 1024**2)
            r = await c.post(UPLOAD, content=body, headers={**body.headers, **headers})
            assert (r.status_code, body.sent) == (401, 0), r.text
            assert r.json()["detail"] == "Missing or invalid bearer token"


async def test_a_full_account_is_told_before_it_sends_the_file(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "user_storage_quota_bytes", 20 * 1024**2)
    body = _Body(50 * 1024**2)
    async with _client(app) as c:
        r = await c.post(
            UPLOAD,
            content=body,
            headers={**body.headers, **bearer(str(uuid4())), "content-length": str(50 * 1024**2)},
        )
    assert (r.status_code, body.sent) == (507, 0), r.text


async def test_too_large_a_body_is_refused_with_and_without_a_length(app: Any) -> None:
    limit = get_settings().max_request_bytes
    user = bearer(str(uuid4()))
    async with _client(app) as c:
        declared = await c.post(
            "/api/v1/dashboards/import", content=b"x" * (limit + 1), headers=user
        )
        assert declared.status_code == 413
        assert "at most 10" in declared.json()["detail"]
        body = _Body(3 * limit)
        chunked = await c.post(
            "/api/v1/dashboards/import",
            content=body,
            headers={**user, "content-type": "application/json"},
        )
        assert chunked.status_code == 413
        assert body.sent <= limit + 2 * 1024**2


async def test_only_an_admin_sends_a_module_hundreds_of_megabytes(app: Any) -> None:
    """A CV4CDD model has about 0.5 GB; a route that wants JSON would read that into memory."""
    route = "/api/v1/modules/sample_mod/no-such-route"
    size = 600 * 1024**2
    async with _client(app) as c:
        for roles, expected in ((("user",), 413), (("user", "admin"), 404)):
            headers = {**bearer(str(uuid4()), roles=roles), "content-length": str(size)}
            r = await c.post(route, content=_Body(0), headers=headers)
            assert r.status_code == expected, r.text


async def test_only_file_routes_take_large_bodies_and_they_are_rate_limited(app: Any) -> None:
    """Every route with a file parameter, found in the route table."""
    small = get_settings().max_request_bytes
    file_routes = set()
    for route in api_routes(app):
        if not route.path.startswith("/api/v1"):
            continue
        takes_file = any(isinstance(p.field_info, File) for p in route.body_params)
        for method in route.methods:
            if takes_file:
                file_routes.add(route.path)
                rules = [r for r in rate_limit.RULES if r.path.search(route.path)]
                assert rules, f"{method} {route.path} has no rate limit"
                assert body_limit(method, route.path) > small, route.path
            elif "/modules/" not in route.path and route.path != "/api/v1/event-logs":
                assert body_limit(method, route.path) == small, f"{method} {route.path}"
    assert file_routes >= {UPLOAD, "/api/v1/event-logs", "/api/v1/modules/install"}


async def test_every_rule_still_names_a_route(app: Any) -> None:
    routes = [(m, r.path) for r in api_routes(app) for m in r.methods]
    for rule in rate_limit.RULES:
        assert any(m == rule.methods and rule.path.search(p) for m, p in routes), rule.name


async def test_a_class_behind_one_address_works_while_one_account_is_stopped(app: Any) -> None:
    students = [str(uuid4()) for _ in range(60)]
    async with _client(app) as c:
        for student in students:
            headers = bearer(student)
            replies = await asyncio.gather(
                *(c.get("/api/v1/event-logs", headers=headers) for _ in range(15)),
                *(c.post(f"{UPLOAD}/{'0' * 32}/extract", json={}, headers=headers) for _ in "123"),
            )
            assert 429 not in {r.status_code for r in replies}
        greedy = {**bearer(students[0]), "Origin": ORIGIN}
        url = f"/api/v1/event-logs/{uuid4()}/reimport"
        codes = [(await c.post(url, headers=greedy)).status_code for _ in range(150)]
        assert codes.index(429) >= get_settings().rate_limit_imports_per_minute
        stopped = await c.post(url, headers=greedy)
        assert stopped.status_code == 429
        assert int(stopped.headers["Retry-After"]) >= 1
        assert "Retry-After" in stopped.headers["access-control-expose-headers"]
        assert "Too many imports" in stopped.json()["detail"]
        assert (await c.post(url, headers=bearer(students[1]))).status_code == 404


async def test_requests_without_a_login_are_limited_by_address(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "rate_limit_anonymous_per_minute", 5)
    student = bearer(str(uuid4()))
    async with _client(app) as c, _client(app, "10.0.0.2") as elsewhere:
        codes = [(await c.get("/api/v1/event-logs")).status_code for _ in range(12)]
        assert codes == [401] * 10 + [429] * 2
        # Neither the people who are logged in behind that address nor other addresses.
        assert (await c.get("/api/v1/event-logs", headers=student)).status_code == 200
        assert (await elsewhere.get("/api/v1/event-logs")).status_code == 401


async def test_a_made_up_forwarding_header_does_not_give_a_new_address(
    app: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "rate_limit_anonymous_per_minute", 1)
    async with _client(app) as c:

        async def codes(real: str) -> list[int]:
            return [
                (
                    await c.get(
                        "/api/v1/event-logs", headers={"X-Forwarded-For": f"1.1.1.{i}, {real}"}
                    )
                ).status_code
                for i in range(3)
            ]

        assert await codes("9.9.9.9") == [401, 401, 429]  # no proxy configured: ignored
        monkeypatch.setattr(get_settings(), "trusted_proxy_hops", 1)
        assert await codes("9.9.9.9") == [401, 401, 429]
        assert await codes("8.8.8.8") == [401, 401, 429]


async def test_made_up_key_ids_do_not_reach_keycloak(
    app: Any, fetches: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    user = str(uuid4())
    async with _client(app) as c:
        assert (await c.get("/api/v1/event-logs", headers=bearer(user))).status_code == 200
        for i in range(20):
            forged = bearer(user, kid=f"k{i}")
            assert (await c.get("/api/v1/event-logs", headers=forged)).status_code == 401
        assert len(fetches) == 1
        # A rotated key is still picked up, a little later.
        rotated = auth_support.jwks("new")

        async def _fetch() -> dict[str, Any]:
            return rotated

        monkeypatch.setattr(jwks, "_fetch_jwks", _fetch)
        monkeypatch.setattr(jwks, "_MIN_REFETCH_SECONDS", 0.0)
        fresh = bearer(user, kid="new")
        assert (await c.get("/api/v1/event-logs", headers=fresh)).status_code == 200


async def test_live_connections_per_user_are_limited_and_given_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastapi import HTTPException

    monkeypatch.setattr(get_settings(), "max_streams_per_user", 2)

    async def ticks() -> AsyncIterator[str]:
        while True:
            yield "."

    open_streams = [rate_limit.open_stream("u", ticks()) for _ in range(2)]
    for stream in open_streams:
        await anext(stream)
    with pytest.raises(HTTPException) as refused:
        rate_limit.open_stream("u", ticks())
    assert refused.value.status_code == 429
    await anext(rate_limit.open_stream("someone else", ticks()))
    await open_streams[0].aclose()  # type: ignore[attr-defined]
    await anext(rate_limit.open_stream("u", ticks()))


async def test_one_users_waiting_mcp_calls_do_not_block_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "mcp_max_concurrency_per_user", 1)
    monkeypatch.setattr(get_settings(), "mcp_max_concurrency_global", 3)
    release = asyncio.Event()

    async def call(user: str) -> str:
        async with mcp_limits.concurrency_gate(user):
            if user == "greedy":
                await release.wait()
        return user

    greedy = [asyncio.create_task(call("greedy")) for _ in range(10)]
    await asyncio.sleep(0)
    assert await asyncio.wait_for(call("other"), timeout=5) == "other"
    release.set()
    await asyncio.gather(*greedy)


async def test_an_open_stream_holds_no_database_connection(
    app: Any, borrowed_connections: Callable[[], int]
) -> None:
    """The pool has ten; an account may keep sixty streams open."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Job, User

    uid, job_id = str(uuid4()), str(uuid4())
    async with get_sessionmaker()() as session:
        session.add(User(id=uid, email=f"{uid}@m.local", preferred_username=uid, name=uid))
        await session.flush()
        session.add(Job(id=job_id, user_id=uid, type="x", title="t", payload_json={}))
        await session.commit()
    sent: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    path = f"/api/v1/jobs/{job_id}/stream"
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"authorization", bearer(uid)["Authorization"].encode())],
        "client": ("127.0.0.1", 1),
        "server": ("testserver", 80),
    }

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()  # the client stays
        return {}

    borrowed_connections()
    request = asyncio.create_task(app(scope, receive, sent.put))
    try:
        async with asyncio.timeout(10):
            assert (await sent.get())["status"] == 200
            while b"job.snapshot" not in (await sent.get())["body"]:
                pass

        async def _given_back() -> bool:  # the start-up tasks borrow one now and then
            return borrowed_connections() == 0

        await wait_until(_given_back, timeout=5, what="the stream's connection")
    finally:
        request.cancel()
        await asyncio.gather(request, return_exceptions=True)


async def test_a_request_that_waits_holds_no_database_connection(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    borrowed_connections: Callable[[], int],
) -> None:
    """For a place to query a log, for another edit of it, or for an AI server whose address the user chose. Ten such
    requests of one account would otherwise stop the platform for all."""
    from mate.api.jobs.slots import QUERY_SLOTS, query_slots
    from mate.api.modules.event_editing import log_write_lock
    from mate.api.routes import ai, ai_guidance

    created = await client.post(
        "/api/v1/event-logs", files={"file": ("sample.csv", SAMPLE.read_bytes())}
    )
    log = f"/api/v1/event-logs/{created.json()['log_id']}"

    async def _ready() -> bool:
        return (await client.get(log)).json()["status"] == "ready"

    await wait_until(_ready, timeout=10, what="the import")
    saved = {
        "openai": {"api_key": "sk-x"},
        "selected_provider": "openai",
        "selected_model": "gpt-x",
    }
    assert (await client.put("/api/v1/ai/config", json=saved)).status_code == 200

    answer = asyncio.Event()
    asked: list[int] = []

    async def _slow(*_: Any, **__: Any) -> None:
        asked.append(1)
        await answer.wait()

    monkeypatch.setattr(ai, "fetch_provider_models", _slow)
    monkeypatch.setattr(ai, "route_intent", _slow)
    monkeypatch.setattr(ai_guidance, "structured_completion", _slow)
    monkeypatch.setattr(ai_guidance, "generate_guidance", _slow)
    write_lock = await log_write_lock(created.json()["log_id"])
    await write_lock.acquire()
    borrowed_connections()
    places = [await query_slots().acquire(f"other-{n}") for n in range(QUERY_SLOTS)]
    guidance = "/api/v1/ai/guidance"
    log_id = created.json()["log_id"]
    waiting = [
        asyncio.create_task(request)
        for request in (
            client.get(f"{log}/variants"),
            client.get(f"{log}/events"),
            client.patch(f"{log}/events/0", json={"field": "activity", "value": "x"}),
            client.post("/api/v1/ai/models/openai"),
            client.post("/api/v1/ai/route", json={"message": "hello"}),
            client.post(f"{guidance}/import/column-mapping", json={"headers": ["a"]}),
            client.post(f"{guidance}/import/quality/{log_id}", json={}),
        )
    ]
    try:

        async def _all_wait() -> bool:
            return query_slots().waiting == 2 and len(asked) == 4

        await wait_until(_all_wait, timeout=5, what="the requests")

        async def _given_back() -> bool:
            return borrowed_connections() == 0

        await wait_until(_given_back, timeout=5, what="the connections")
    finally:
        write_lock.release()
        for place in places:
            query_slots().release(place)
        for task in waiting:
            task.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
