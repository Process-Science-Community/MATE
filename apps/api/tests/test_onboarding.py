"""Per-user onboarding state - drives whether the welcome overlay shows."""

from __future__ import annotations

import asyncio

import pytest
from httpx import AsyncClient
from sqlalchemy import delete

from mate.api.db.engine import get_sessionmaker
from mate.api.db.models import UserSetting


async def _forget_settings() -> None:
    """The account as it is before its first page: the database outlives a test."""
    async with get_sessionmaker()() as session:
        await session.execute(
            delete(UserSetting).where(UserSetting.key.in_(("onboarding", "pref.ui")))
        )
        await session.commit()


@pytest.mark.asyncio
async def test_onboarding_lifecycle(client: AsyncClient) -> None:
    # A user with no saved state is treated as not-yet-onboarded, so the
    # overlay shows on first open.
    resp = await client.get("/api/v1/onboarding")
    assert resp.status_code == 200
    assert resp.json() == {
        "completed": False,
        "experience_level": None,
        "tour_completed": False,
    }

    # Finishing persists completion (and the chosen experience level) per-user.
    put = await client.put(
        "/api/v1/onboarding",
        json={"completed": True, "experience_level": "beginner"},
    )
    assert put.status_code == 200
    assert (await client.get("/api/v1/onboarding")).json() == {
        "completed": True,
        "experience_level": "beginner",
        "tour_completed": False,
    }

    # "Restart onboarding" flips it back; the overlay returns.
    await client.put(
        "/api/v1/onboarding",
        json={"completed": False, "experience_level": None},
    )
    assert (await client.get("/api/v1/onboarding")).json()["completed"] is False


@pytest.mark.asyncio
async def test_onboarding_partial_merge(client: AsyncClient) -> None:
    # The PUT merges (exclude_unset) rather than replacing, so independent
    # writers don't clobber each other's fields.
    await client.put(
        "/api/v1/onboarding",
        json={"completed": True, "experience_level": "expert"},
    )

    # Finishing the product tour patches only `tour_completed`; the wizard's
    # completion + experience level must survive.
    put = await client.put("/api/v1/onboarding", json={"tour_completed": True})
    assert put.json() == {
        "completed": True,
        "experience_level": "expert",
        "tour_completed": True,
    }

    # Re-tuning the experience level later must not reset the tour flag.
    await client.put(
        "/api/v1/onboarding",
        json={"completed": True, "experience_level": "beginner"},
    )
    assert (await client.get("/api/v1/onboarding")).json() == {
        "completed": True,
        "experience_level": "beginner",
        "tour_completed": True,
    }


@pytest.mark.asyncio
async def test_first_requests_in_parallel_all_count(client: AsyncClient) -> None:
    """A new account's first page finishes the wizard and the tour at the same time."""
    await _forget_settings()
    # Signed in and warm, so that the writes themselves meet.
    assert (await client.get("/api/v1/onboarding")).json()["completed"] is False
    fields = ({"completed": True}, {"tour_completed": True}, {"experience_level": "expert"})
    replies = await asyncio.gather(*(client.put("/api/v1/onboarding", json=f) for f in fields * 4))
    replies += await asyncio.gather(
        *(client.put("/api/v1/preferences/ui", json={"sidebar": "open"}) for _ in range(6))
    )
    for path, body in (("ai/config", {}), ("api-tokens/consent", {"consented": True})):
        replies += await asyncio.gather(
            *(client.put(f"/api/v1/{path}", json=body) for _ in range(6))
        )
    assert {r.status_code for r in replies} == {200}
    assert (await client.get("/api/v1/onboarding")).json() == {
        "completed": True,
        "experience_level": "expert",
        "tour_completed": True,
    }
    await _forget_settings()
