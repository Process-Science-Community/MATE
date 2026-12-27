"""Dashboard sharing + teams - access control across users.

Drives several identities through one app by swapping the ``get_current_user``
override mid-test, so we can assert owner / recipient / admin / stranger each see
exactly what they should.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from .conftest import TEST_USER_ID, act_as, multi_user_client

OWNER_ID = TEST_USER_ID
RECIPIENT_ID = "00000000-0000-7000-8000-0000000000a2"
ADMIN_ID = "00000000-0000-7000-8000-0000000000a3"
STRANGER_ID = "00000000-0000-7000-8000-0000000000a4"


def _now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _multi_user_client():
    return multi_user_client((RECIPIENT_ID, ADMIN_ID, STRANGER_ID))


_act_as = act_as


@pytest.mark.asyncio
async def test_team_share_grants_view_not_edit() -> None:
    async with _multi_user_client() as (c, state):
        _act_as(state, OWNER_ID)
        r = await c.post("/api/v1/dashboards", json={"name": "Shared board"})
        assert r.status_code == 201, r.text
        dash_id = r.json()["id"]

        # Admin builds a team containing owner + recipient.
        _act_as(state, ADMIN_ID, roles=("admin",))
        r = await c.post("/api/v1/admin/teams", json={"name": "Analysts"})
        assert r.status_code == 201, r.text
        team_id = r.json()["id"]
        for uid in (OWNER_ID, RECIPIENT_ID):
            r = await c.post(f"/api/v1/admin/teams/{team_id}/members", json={"user_id": uid})
            assert r.status_code == 201, r.text

        # Owner shares with the whole team.
        _act_as(state, OWNER_ID)
        r = await c.post(f"/api/v1/dashboards/{dash_id}/shares", json={"target_team_id": team_id})
        assert r.status_code == 201, r.text

        # Recipient: appears in their inbox, viewable read-only, not editable.
        _act_as(state, RECIPIENT_ID)
        r = await c.get("/api/v1/sharing/shared-with-me")
        assert r.status_code == 200
        assert dash_id in [d["id"] for d in r.json()]
        r = await c.get(f"/api/v1/dashboards/{dash_id}")
        assert r.status_code == 200, r.text
        assert r.json()["is_owner"] is False
        assert (
            await c.patch(f"/api/v1/dashboards/{dash_id}", json={"name": "x"})
        ).status_code == 404
        assert (await c.delete(f"/api/v1/dashboards/{dash_id}")).status_code == 404

        # The recipient can now see the team as a share target (co-membership).
        r = await c.get("/api/v1/sharing/targets")
        assert r.status_code == 200
        assert any(t["kind"] == "team" and t["id"] == team_id for t in r.json())

        # Stranger: nothing.
        _act_as(state, STRANGER_ID)
        assert (await c.get("/api/v1/sharing/shared-with-me")).json() == []
        assert (await c.get(f"/api/v1/dashboards/{dash_id}")).status_code == 404


@pytest.mark.asyncio
async def test_direct_share_dedup_and_revoke() -> None:
    async with _multi_user_client() as (c, state):
        _act_as(state, OWNER_ID)
        dash_id = (await c.post("/api/v1/dashboards", json={"name": "Direct"})).json()["id"]

        # A direct share is only allowed with a teammate - set up a shared team.
        _act_as(state, ADMIN_ID, roles=("admin",))
        team_id = (await c.post("/api/v1/admin/teams", json={"name": "T"})).json()["id"]
        for uid in (OWNER_ID, RECIPIENT_ID):
            await c.post(f"/api/v1/admin/teams/{team_id}/members", json={"user_id": uid})

        _act_as(state, OWNER_ID)
        # Sharing with a non-teammate is refused.
        r = await c.post(
            f"/api/v1/dashboards/{dash_id}/shares", json={"target_user_id": STRANGER_ID}
        )
        assert r.status_code == 403, r.text

        r = await c.post(
            f"/api/v1/dashboards/{dash_id}/shares", json={"target_user_id": RECIPIENT_ID}
        )
        assert r.status_code == 201, r.text
        share_id = r.json()["id"]
        # Duplicate target rejected.
        r = await c.post(
            f"/api/v1/dashboards/{dash_id}/shares", json={"target_user_id": RECIPIENT_ID}
        )
        assert r.status_code == 409
        # Sharing with yourself rejected.
        r = await c.post(f"/api/v1/dashboards/{dash_id}/shares", json={"target_user_id": OWNER_ID})
        assert r.status_code == 400

        _act_as(state, RECIPIENT_ID)
        assert (await c.get(f"/api/v1/dashboards/{dash_id}")).status_code == 200

        _act_as(state, OWNER_ID)
        assert (
            await c.delete(f"/api/v1/dashboards/{dash_id}/shares/{share_id}")
        ).status_code == 204

        _act_as(state, RECIPIENT_ID)
        assert (await c.get(f"/api/v1/dashboards/{dash_id}")).status_code == 404


@pytest.mark.asyncio
async def test_share_carries_owner_filters_and_time_range() -> None:
    """A shared board opens on the owner's committed column filters + time range.

    The board's live filter view is persisted in ``settings`` (column_filters +
    time_filters), which rides ``layout_json``. Because a recipient reads the
    owner's board row through ``get_accessible_dashboard``, those filters flow to
    them verbatim on the detail response - so their board opens filtered exactly
    like the owner's. Recipient-side tweaks stay client-side ephemeral (no
    per-recipient server state), and the board stays read-only (PATCH still 404s).
    """
    owner_column_filters = [
        {"field": "activity", "op": "equals", "value": "Invoice received"},
    ]
    owner_time_filters = [
        {"field": "timestamp", "op": "gte", "value": "2024-01-01 00:00:00"},
        {"field": "timestamp", "op": "lte", "value": "2024-06-30 23:59:59"},
    ]

    async with _multi_user_client() as (c, state):
        _act_as(state, OWNER_ID)
        dash_id = (await c.post("/api/v1/dashboards", json={"name": "Filtered"})).json()["id"]
        # Owner commits their live filter view onto the board (what autosave does).
        r = await c.patch(
            f"/api/v1/dashboards/{dash_id}",
            json={
                "settings": {
                    "column_filters": owner_column_filters,
                    "time_filters": owner_time_filters,
                }
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["settings"]["column_filters"] == owner_column_filters

        # Admin puts owner + recipient on a team; owner shares with it.
        _act_as(state, ADMIN_ID, roles=("admin",))
        team_id = (await c.post("/api/v1/admin/teams", json={"name": "Analysts"})).json()["id"]
        for uid in (OWNER_ID, RECIPIENT_ID):
            await c.post(f"/api/v1/admin/teams/{team_id}/members", json={"user_id": uid})
        _act_as(state, OWNER_ID)
        r = await c.post(f"/api/v1/dashboards/{dash_id}/shares", json={"target_team_id": team_id})
        assert r.status_code == 201, r.text

        # Recipient opens the shared board: same filters + time range, read-only.
        _act_as(state, RECIPIENT_ID)
        r = await c.get(f"/api/v1/dashboards/{dash_id}")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["is_owner"] is False
        assert body["settings"]["column_filters"] == owner_column_filters
        assert body["settings"]["time_filters"] == owner_time_filters


@pytest.mark.asyncio
async def test_admin_routes_require_admin_role() -> None:
    async with _multi_user_client() as (c, state):
        _act_as(state, OWNER_ID)  # plain user
        assert (await c.get("/api/v1/admin/teams")).status_code == 403
        assert (await c.post("/api/v1/admin/teams", json={"name": "X"})).status_code == 403
        assert (await c.get("/api/v1/admin/dashboard-shares")).status_code == 403


@pytest.mark.asyncio
async def test_user_can_read_log_follows_share() -> None:
    """The loader's cross-account data gate: reading a log via a shared dashboard."""
    async with _multi_user_client() as (c, state):
        from mate.api.db.engine import get_sessionmaker
        from mate.api.db.models import Dashboard, DashboardShare, EventLog
        from mate.api.sharing import user_can_read_log
        from mate.api.uuid7 import uuid7_str

        log_id, dash_id = uuid7_str(), uuid7_str()
        sm = get_sessionmaker()
        async with sm() as s:
            # A real log row - the dashboard's event_log_id FK is enforced.
            # Flush it before the dashboard so the parent INSERT lands first.
            applied = [{"field": "activity", "op": "equals", "value": "A"}]
            s.add(
                EventLog(
                    id=log_id,
                    user_id=OWNER_ID,
                    name="L",
                    active_filter=applied,
                    created_at=_now(),
                )
            )
            await s.flush()
            s.add(
                Dashboard(
                    id=dash_id,
                    user_id=OWNER_ID,
                    name="bound",
                    event_log_id=log_id,
                    log_model="case_centric",
                    layout_json={},
                    created_at=_now(),
                    updated_at=_now(),
                )
            )
            await s.commit()

        async with sm() as s:
            assert await user_can_read_log(s, log_id, RECIPIENT_ID) is False
            s.add(
                DashboardShare(
                    id=uuid7_str(),
                    dashboard_id=dash_id,
                    target_user_id=RECIPIENT_ID,
                    created_by=OWNER_ID,
                    created_at=_now(),
                )
            )
            await s.commit()

        async with sm() as s:
            assert await user_can_read_log(s, log_id, RECIPIENT_ID) is True
            assert await user_can_read_log(s, log_id, STRANGER_ID) is False
            # The owner isn't a "share recipient" - the predicate is cross-account only.
            assert await user_can_read_log(s, log_id, OWNER_ID) is False

        # The recipient cannot open the log itself, so the board has to say what it shows.
        _act_as(state, RECIPIENT_ID)
        board = (await c.get(f"/api/v1/dashboards/{dash_id}")).json()
        inbox = (await c.get("/api/v1/sharing/shared-with-me")).json()
        entry = next(d for d in inbox if d["id"] == dash_id)
        assert board["event_log_name"] == entry["event_log_name"] == "L"
        assert board["owner_label"] == entry["owner_label"]
        assert board["owner_label"]
        assert board["event_log_filtered"] is True
