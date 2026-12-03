"""The request session commits before the response is sent (db/session.py).

With FastAPI's default yield-dependency scope the commit ran after the
response: a commit that failed (a database failover) reached the client as a
2xx for a write that never happened. Seen as the flaky
`pg/test_harness_smoke.py::test_instance_recovers_after_db_outage`.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from mate.api.db.session import SessionDep


async def test_failed_request_commit_is_a_500_not_a_2xx(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()

    @app.post("/write")
    async def write(session: SessionDep) -> dict[str, bool]:
        return {"ok": True}

    async def _fail(self: AsyncSession) -> None:
        raise ConnectionResetError("primary went away")

    monkeypatch.setattr(AsyncSession, "commit", _fail)
    transport = ASGITransport(app=app, raise_app_exceptions=False)
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        resp = await c.post("/write")
    assert resp.status_code == 500
