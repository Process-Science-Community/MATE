"""The usage log never holds content: what a user typed, or business data they clicked on.

Each batch below is what a browser could send (older versions did send most of it). The
marker words stand for the content; none may reach any column of any usage table.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import AsyncClient

from .conftest import TEST_USER_ID
from .usage_helpers import accept_notice, batch, event, purge_usage, stored_events

SECRET = "Kuendigung Mustermann"
LOG_ID = "01a1c648-b005-7206-9eaa-b764228a3076"


@pytest.fixture(autouse=True)
async def _clean(client: AsyncClient) -> AsyncIterator[None]:
    await purge_usage(TEST_USER_ID)
    yield
    await purge_usage(TEST_USER_ID)


async def _everything_stored() -> str:
    """Every column of every usage table for the test user, as one text."""
    from sqlalchemy import select

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import (
        AnalyticsEvent,
        AnalyticsEventObject,
        AnalyticsObject,
        AnalyticsObjectRelation,
        AnalyticsSession,
    )

    out: list[Any] = []
    async with get_sessionmaker()() as session:
        for model in (
            AnalyticsEvent,
            AnalyticsEventObject,
            AnalyticsObject,
            AnalyticsObjectRelation,
            AnalyticsSession,
        ):
            rows = await session.execute(
                select(*model.__table__.columns).where(model.user_id == TEST_USER_ID)
            )
            out.extend([str(v) for v in row] for row in rows)
    return json.dumps(out)


def _loaded_target() -> dict[str, Any]:
    return {
        "tag": "button",
        "id": SECRET,
        "testid": f"rf__node-{SECRET}",
        "role": "button",
        "label": SECRET,
        "text": SECRET,
        "type": SECRET,
        "name": SECRET,
    }


# What each recorded action could carry, with content in every free field.
_LEAKY: dict[str, dict[str, Any]] = {
    "click on an activity": event(
        properties={
            "kind": "click",
            "activity": f'click button "{SECRET}"',
            "selector": f'div[data-testid="rf__node-{SECRET}"]>button',
            "target": _loaded_target(),
            "ui_groups": [{"kind": "dialog", "id": SECRET, "label": SECRET}, {"kind": SECRET}],
            "text": SECRET,
            "target_id": SECRET,
            "target_classes": SECRET,
            "href_host": SECRET,
            "href_path": f"/datasets/{SECRET}/x?q={SECRET}",
            SECRET: 1,
        }
    ),
    "chat draft": event(
        "input",
        "input_change",
        properties={
            "kind": "input",
            "target": _loaded_target(),
            "input_value": SECRET,
            "state": {"value": SECRET, "value_len": 21, "options": [SECRET], "checked": SECRET},
        },
    ),
    "typed with AltGr": event("key", "hotkey", properties={"kind": "key", "combo": "Alt+k"}),
    "search in the address": event("page", "page_view", path=f"/processes/{SECRET}?q={SECRET}"),
    "referrer": event("page", "page_view", referrer=f"https://x.example/{SECRET}"),
    "error text": event(
        "error",
        "client_error",
        properties={"message": f"no column {SECRET}", "source": f"https://x/{SECRET}"},
    ),
    "made-up event": event("custom", SECRET, properties={"model": SECRET, "settings": [SECRET]}),
    "clipboard": event(
        "clipboard", "clipboard", properties={"kind": "copy", "target": _loaded_target()}
    ),
}


@pytest.mark.parametrize("sent", _LEAKY.values(), ids=_LEAKY.keys())
async def test_content_from_a_browser_is_not_stored(
    client: AsyncClient, sent: dict[str, Any]
) -> None:
    seed = (await accept_notice(client))["anon_user_id_seed"]
    resp = await client.post(
        "/api/v1/usage/sync",
        json=batch(
            seed,
            sent,
            entry_path=f"/processes/{SECRET}",
            ua_class=SECRET,
            locale=SECRET,
            tz=SECRET,
        ),
    )
    assert resp.status_code == 202, resp.text
    # The action itself is recorded; only its content is gone.
    [row] = await stored_events(TEST_USER_ID)
    assert row.event_type == sent["event_type"]
    stored = await _everything_stored()
    for word in (*SECRET.split(), "rf__node", "Alt+k", "value_len"):
        assert word not in stored


async def test_a_click_keeps_what_the_usage_log_is_for(client: AsyncClient) -> None:
    seed = (await accept_notice(client))["anon_user_id_seed"]
    sent = event(
        path=f"/processes/{LOG_ID}/modules/discovery",
        properties={
            "kind": "dblclick",
            "selector": "main>div:nth-of-type(3)>button",
            "target": {"tag": "button", "role": "tab", "name": "import-log"},
            "state": {"selected": True},
            "ui_groups": [{"kind": "main"}],
            "href_path": f"/processes/{LOG_ID}",
            "x": 10,
            "y": 20.5,
        },
    )
    await client.post(
        "/api/v1/usage/sync", json=batch(seed, sent, locale="de-DE", tz="Europe/Berlin")
    )
    [row] = await stored_events(TEST_USER_ID)
    assert (row.event_name, row.path) == ("click", f"/processes/{LOG_ID}/modules/discovery")
    assert (row.locale, row.tz, row.ua_class) == ("de-DE", "Europe/Berlin", "desktop")
    assert row.properties == sent["properties"] | {"activity": 'dblclick tab "import-log"'}


async def test_server_events_keep_ids_only(client: AsyncClient) -> None:
    from mate.api.db.engine import get_sessionmaker
    from mate.api.mcp.audit import record_tool_call
    from mate.api.services.usage_recorder import record_server_event

    await accept_notice(client)
    async with get_sessionmaker()() as session:
        await record_server_event(
            session,
            user_id=TEST_USER_ID,
            event_type="job",
            event_name="import",
            properties={"job_id": LOG_ID, "status": "failed", "error": f"No column {SECRET}"},
        )
    await record_tool_call(
        user_id=TEST_USER_ID,
        tool="get_variant",
        status="ok",
        duration_ms=1,
        token_id=None,
        auth_type="pat",
        labels={"log_id": LOG_ID, "case_id": SECRET, "q": SECRET, "limit": 7, "confirm": True},
    )
    job, call = await stored_events(TEST_USER_ID)
    assert job.properties == {"job_id": LOG_ID, "status": "failed"}
    assert call.properties["args"] == {"log_id": LOG_ID, "confirm": True}
    assert SECRET not in await _everything_stored()


async def test_mcp_audit_log_line_keeps_ids_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """The log line is written for everyone, tracked or not, and leaves the platform."""
    from mate.api.mcp import audit

    lines: list[dict[str, Any]] = []
    monkeypatch.setattr(audit.log, "info", lambda _event, **kw: lines.append(kw), raising=False)
    await audit.record_tool_call(
        user_id="nobody",
        tool="search",
        status="ok",
        duration_ms=1,
        token_id=None,
        auth_type="pat",
        labels={"log_id": LOG_ID, "q": SECRET},
    )
    assert lines and lines[0]["args"] == {"log_id": LOG_ID}


@pytest.mark.parametrize(
    ("combo", "kept"),
    [
        ("Escape", True),
        ("Shift+Tab", True),
        ("Ctrl+K", True),
        ("Meta+Shift+P", True),
        ("Ctrl++", True),
        ("p", False),
        ("Shift+P", False),
        ("Alt+Q", False),  # AltGr on many keyboards: writes "@"
        ("Ctrl+Alt+E", False),  # how Windows reports AltGr: writes "€"
        ("Meta+passwort", False),
    ],
)
def test_only_keys_that_write_nothing_are_kept(combo: str, kept: bool) -> None:
    from mate.api.services.usage_sanitizer import safe_client_event

    _, props = safe_client_event("key", "hotkey", {"kind": "key", "combo": combo})
    assert props is not None
    assert props.get("combo") == (combo if kept else None)


def test_sanitizing_twice_changes_nothing() -> None:
    """The clean-up of stored rows runs over rows that are clean already."""
    from mate.api.services.usage_sanitizer import safe_client_event, safe_page_path

    for sent in _LEAKY.values():
        name, props = safe_client_event(sent["event_type"], sent["event_name"], sent["properties"])
        assert safe_client_event(sent["event_type"], name, props) == (name, props)
        path = safe_page_path(sent["path"])
        assert safe_page_path(path) == path
