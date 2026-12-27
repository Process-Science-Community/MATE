"""A shared dashboard exposes only the modules it actually places, not every
module's outputs for the whole log (security fix for the share over-grant).

Unit-level: seeds a log, a dashboard bound to it that shows ONE module, and a
share to a recipient, then checks the module-scoped read gate directly.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mate.api.config import get_settings

from .conftest import TEST_USER_ID, act_as, multi_user_client  # TEST_USER_ID is the owner
from .hub_support import tree_digest
from .test_module_processing import wait_until

RECIPIENT = "share-scope-recipient"
STRANGER = "share-scope-stranger"
WRITES = ("note", "note-job")  # of sample_mod


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def _seed(shared_module: str, log_id: str | None = None) -> str:
    """Owner uploads a log (or has ``log_id``); a dashboard bound to it shows only ``shared_module`` (a
    widget card) and ``conformance`` (a viz card that names its module only through
    ``output_ref``, as MCP ``create_dashboard`` may save it); the board is shared
    with RECIPIENT. Returns the log id."""
    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Dashboard, DashboardShare, EventLog, User

    existing, log_id = log_id is not None, log_id or str(uuid.uuid4())
    sm = get_sessionmaker()
    async with sm() as s:
        for uid in (RECIPIENT, STRANGER):
            if await s.get(User, uid) is None:
                s.add(User(id=uid, email=f"{uid}@m.local", preferred_username=uid, name=uid))
        if not existing:
            s.add(
                EventLog(
                    id=log_id,
                    user_id=TEST_USER_ID,
                    name="shared-log",
                    status="ready",
                    source_format="csv",
                    created_at=_now(),
                )
            )
        await s.flush()  # the dashboard's event_log_id FK needs the log row first
        dash_id = str(uuid.uuid4())
        s.add(
            Dashboard(
                id=dash_id,
                user_id=TEST_USER_ID,
                name="one-module board",
                event_log_id=log_id,
                layout_json={
                    "items": [
                        {"i": "c1", "kind": "widget", "module_id": shared_module},
                        {
                            "i": "c2",
                            "kind": "viz",
                            "viz_id": "table",
                            "output_ref": {"module_id": "conformance", "output_id": "rows"},
                        },
                    ]
                },
            )
        )
        s.add(
            DashboardShare(
                id=str(uuid.uuid4()),
                dashboard_id=dash_id,
                target_user_id=RECIPIENT,
                created_by=TEST_USER_ID,
                created_at=_now(),
            )
        )
        await s.commit()
    return log_id


@pytest.mark.asyncio
async def test_share_grants_only_the_shared_board_module() -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.sharing import user_can_access_log_module

    log_id = await _seed(shared_module="discovery")
    sm = get_sessionmaker()
    async with sm() as s:
        # Owner reads any module on their own log.
        assert await user_can_access_log_module(s, log_id, TEST_USER_ID, "discovery") is True
        assert await user_can_access_log_module(s, log_id, TEST_USER_ID, "performance") is True
        # Recipient reads ONLY the module the shared board places.
        assert await user_can_access_log_module(s, log_id, RECIPIENT, "discovery") is True
        # A viz card's module counts even without a top-level module_id.
        assert await user_can_access_log_module(s, log_id, RECIPIENT, "conformance") is True
        assert await user_can_access_log_module(s, log_id, RECIPIENT, "performance") is False
        # A stranger reads nothing.
        assert await user_can_access_log_module(s, log_id, STRANGER, "discovery") is False


@pytest.mark.asyncio
async def test_who_views_a_shared_board_changes_nothing_of_the_owner(tmp_path: Path) -> None:
    """Reads and read-only questions work for the viewer; every other module route is refused,
    immediate or as a job, and leaves the owner's files as they were."""
    csv = "case_id,activity,timestamp\nc1,a,2024-01-01T08:00:00Z\nc1,b,2024-01-01T09:00:00Z\n"
    async with multi_user_client(
        (RECIPIENT, STRANGER), mods=("sample_mod",), tmp_path=tmp_path
    ) as (c, state):
        started = await c.post(
            "/api/v1/event-logs", files={"file": ("a.csv", csv)}, data={"name": "a"}
        )
        log_id = started.json()["log_id"]

        async def _ready() -> bool:
            return (await c.get(f"/api/v1/event-logs/{log_id}")).json()["status"] == "ready"

        await wait_until(_ready, what="the import")
        await _seed("sample_mod", log_id=log_id)
        owned = get_settings().event_logs_dir_for(TEST_USER_ID).parent
        url, params = "/api/v1/modules/sample_mod", {"log_id": log_id}

        act_as(state, RECIPIENT)
        assert (await c.get(f"{url}/count", params=params)).json() == {"events": 2}
        assert (await c.post(f"{url}/preview", params=params)).json() == {"events": 2}
        before = tree_digest(owned)
        got = [(await c.post(f"{url}/{r}", params=params)).status_code for r in WRITES]
        assert got == [403, 403]
        act_as(state, STRANGER)
        got = [
            (await c.post(f"{url}/{r}", params=params)).status_code for r in ("preview", *WRITES)
        ]
        assert got == [404, 404, 404]
        assert tree_digest(owned) == before

        act_as(state, TEST_USER_ID)
        assert (await c.post(f"{url}/note", params=params)).json() == {"stored": True}
