"""Nobody reaches another account's data: every route and every MCP tool, tried by a second user.

The victim owns one of everything, and each private name, cell and file carries ``MARK``. The
attacker (an ordinary account) then calls every route the app serves with the victim's ids. A
call that names something of the victim's must be refused, no answer may contain ``MARK``, and
the victim's rows and files must be the same afterwards.

Routes and tools are discovered, not listed. A new route is covered at once; one that needs a
body fails the test until ``_bodies`` has one.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from httpx import ASGITransport, AsyncClient, Response

from mate.api.config import get_settings
from mate.api.modules.install_jobs import JOB_TYPE_UPLOAD

from .conftest import act_as, multi_user_client
from .hub_support import card, tree_digest
from .route_walk import ApiRoute, api_routes
from .test_mcp_processes import _FakeCtx, _principal, _set_consent
from .test_module_processing import wait_until
from .test_modules_per_user import _module_zip

pytestmark = pytest.mark.asyncio

MARK = "TOPSECRET"
MOD = "sample_mod"
CSV = (
    "case_id,activity,timestamp,resource\n"
    f"c1,{MARK} start,2024-01-01T08:00:00Z,{MARK} person\n"
    f"c1,{MARK} end,2024-01-01T09:00:00Z,{MARK} person\n"
    f"c2,{MARK} start,2024-01-02T08:00:00Z,{MARK} person\n"
)
REFUSED = {403, 404}
PUBLIC = {
    "/health",
    "/health/ready",  # ready or not, nothing else
    "/.well-known/oauth-protected-resource",
    "/api/v1/legal",  # what the operator publishes about itself, readable before signing in
    # A link that works once, for a minute; test_account.py covers foreign and used ones.
    "/api/v1/account/export/{ticket}",
}
# Says only whether the caller is an admin, so the page can explain itself.
ADMIN_PATH_FOR_EVERYONE = {"/api/v1/admin/export-info"}
# Never ends; ``test_the_event_stream_carries_only_the_callers_events`` covers it.
ENDLESS = {"/api/v1/events"}
# Not asked as the owner: a stream that never ends.
NOT_FOR_OWNER = {"/api/v1/jobs/{job_id}/stream"}
# Deletes the caller's own account and takes no id; test_account.py covers that the others stay.
DELETES_THE_CALLER = ("DELETE", "/api/v1/account")
# Says "gone" for any token, so that throwing an upload away twice works. The files stay.
SILENT = {("DELETE", "/api/v1/event-logs/stage/{token}")}
# Need results, a module or an object-centric log the victim does not have; the attacker's
# refusal must then name the log, not what is missing.
NOT_FOR_THIS_LOG = {
    "get_module_output",
    "get_module_output_data",
    "get_bottlenecks",
    "get_conformance",
    "get_process_model",
    "get_drifts",
    "get_ocel_overview",
    "get_ocel_object_types",
}
# Path parameters that name something owned by one account.
OWNED = {
    "log_id", "folder_id", "job_id", "watch_id", "dashboard_id", "share_id",
    "token_id", "token", "namespace", "variant_id",
}  # fmt: skip


@dataclass
class World:
    client: AsyncClient
    app: Any
    state: dict[str, Any]
    victim: str
    attacker: str
    private_module: str
    ids: dict[str, str]  # the victim's, by path parameter name
    own: dict[str, str]  # the attacker's
    prompts: list[str] = field(default_factory=list)

    async def send(self, call: Call) -> Response:
        async with asyncio.timeout(20):  # a stream that never ends fails, it does not hang
            return await self.client.request(
                call.method, call.url, params=call.query, **call.kwargs
            )

    def be(self, uid: str, *roles: str) -> None:
        act_as(self.state, uid, ("user", *roles))


@dataclass(frozen=True)
class Call:
    """One request the attacker sends. ``names_victim`` = it must be refused."""

    method: str
    template: str
    url: str
    names_victim: bool
    query: dict[str, Any] = field(default_factory=dict)
    kwargs: dict[str, Any] = field(default_factory=dict)


async def _ok(reply: Any) -> Any:
    r: Response = await reply
    assert r.is_success, r.text
    return r.json() if r.content else None


async def _import(c: AsyncClient, text: str, **data: str) -> dict[str, Any]:
    started = await _ok(
        c.post("/api/v1/event-logs", files={"file": (f"{data['name']}.csv", text)}, data=data)
    )

    async def _ready() -> bool:
        log = (await c.get(f"/api/v1/event-logs/{started['log_id']}")).json()
        assert log["status"] != "failed", log
        return log["status"] == "ready"

    await wait_until(_ready, what="the import")
    return started


async def _belongings(c: AsyncClient, tmp: Path, name: str, text: str) -> dict[str, str]:
    """One of everything an account can own, as the current user. Returns the ids."""
    folder = await _ok(c.post("/api/v1/folders", json={"name": name}))
    log = await _import(c, text, name=name, folder_id=folder["id"])
    log_id = log["log_id"]
    variants = await _ok(c.get(f"/api/v1/event-logs/{log_id}/variants"))
    staged = await _ok(c.post("/api/v1/event-logs/stage", files={"file": (f"{name}.csv", text)}))
    watched = tmp / name.replace(" ", "-")
    watched.mkdir()
    watch = await _ok(
        c.post(
            "/api/v1/watched-folders",
            json={"name": name, "source_path": str(watched), "mode": "manual"},
        )
    )
    board = await _ok(
        c.post("/api/v1/dashboards", json={"name": name, "event_log_id": log_id, "items": []})
    )
    token = await _ok(
        c.post("/api/v1/api-tokens", json={"name": name, "scopes": ["processes:read"]})
    )
    return {
        "folder_id": folder["id"],
        "log_id": log_id,
        "job_id": log["job_id"],
        "variant_id": variants["rows"][0]["variant_id"],
        "token": staged["staging_token"],
        "watch_id": watch["id"],
        "dashboard_id": board["id"],
        "token_id": token["id"],
    }


@pytest.fixture
async def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    victim, attacker = str(uuid4()), str(uuid4())
    async with multi_user_client(
        (victim, attacker), mods=(MOD, "precompute_mod"), tmp_path=tmp_path
    ) as (c, state):
        app = c._transport.app  # type: ignore[attr-defined]
        act_as(state, attacker, ("user", "admin"))  # admin only to choose a folder to watch
        own = await _belongings(c, tmp_path, "mine", CSV.replace(MARK, "my"))

        act_as(state, victim, ("user", "admin"))
        ids = await _belongings(c, tmp_path, f"{MARK} thing", CSV)
        team = await _ok(c.post("/api/v1/admin/teams", json={"name": f"{MARK} team"}))
        ids["team_id"] = team["id"]
        await _ok(c.post(f"/api/v1/admin/teams/{team['id']}/members", json={"user_id": victim}))
        share = await _ok(
            c.post(
                f"/api/v1/dashboards/{ids['dashboard_id']}/shares",
                json={"target_team_id": team["id"]},
            )
        )
        ids["share_id"] = share["id"]
        dataset = {
            **card(title=f"{MARK} data", summary=MARK, visibility="private"),
            "source_log_id": ids["log_id"],
            "namespace": f"n{uuid4().hex[:8]}",
            "name": "log",
        }
        await _ok(c.post("/api/v1/hub/datasets", json=dataset))
        ids |= {"namespace": dataset["namespace"], "name": "log"}
        await _ok(
            c.post(
                f"/api/v1/modules/{MOD}/feedback",
                json={"text": MARK, "module_version": "0.1.0", "filter_active": False},
            )
        )
        await _ok(c.put("/api/v1/preferences/ui", json={"v": MARK}))
        private = f"priv_{uuid4().hex[:8]}"
        archive = _module_zip(private, body_marker=MARK)
        job = await _ok(c.post("/api/v1/modules/install", files={"file": ("m.zip", archive)}))

        async def _installed() -> bool:
            state_ = (await c.get(f"/api/v1/jobs/{job['job_id']}")).json()
            assert state_["status"] != "failed", state_
            return state_["status"] == "completed"

        await wait_until(_installed, what="the private module")
        bundle = get_settings().uploaded_modules_dir / private / ".dist" / "a"
        bundle.parent.mkdir()
        bundle.write_text(f"// {MARK}")
        await _ok(c.post(f"/api/v1/modules/{private}/review/request", json={"note": MARK}))

        # Errors become the answer a browser would get, instead of an exception here.
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as browser:
            w = World(browser, app, state, victim, attacker, private, ids, own)
            _answer_for_the_ai_provider(monkeypatch, w.prompts)
            await _set_consent(attacker)
            await _set_consent(victim)
            w.be(attacker)
            yield w


def _answer_for_the_ai_provider(monkeypatch: pytest.MonkeyPatch, prompts: list[str]) -> None:
    """Every AI route finds a configured provider; what it would have been sent is kept."""
    from mate.api import ai_guidance, ai_nav
    from mate.api.ai_config import AiConfigPayload, ProviderConfig
    from mate.api.routes import ai
    from mate.api.routes import ai_guidance as guidance_routes

    cfg = AiConfigPayload(
        anthropic=ProviderConfig(api_key="k"),
        allow_process_data=True,
        selected_provider="anthropic",
        selected_model="m",
    )

    async def config(*_a: Any, **_k: Any) -> AiConfigPayload:
        return cfg

    async def chat(sent: AiConfigPayload, _messages: Any) -> AsyncIterator[str]:
        prompts.append(sent.system_prompt)
        yield "data: {}\n\n"

    async def completion(_cfg: Any, **kwargs: Any) -> dict[str, Any]:
        prompts.append(repr(kwargs))
        return {"mapping": {}, "interpretation": "", "route": None}

    for module in (ai, guidance_routes):
        monkeypatch.setattr(module, "load_ai_config", config)
        if hasattr(module, "structured_completion"):
            monkeypatch.setattr(module, "structured_completion", completion)
    monkeypatch.setattr(ai, "_stream_chat", chat)
    monkeypatch.setattr(ai_guidance, "structured_completion", completion)
    monkeypatch.setattr(ai_nav, "structured_completion", completion)
    monkeypatch.setattr(ai, "_pricing_cache", {})  # the price list comes from the internet
    monkeypatch.setattr(ai, "_pricing_cache_at", time.time())


def _bodies(w: World) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """Bodies for the routes that need one. ``refused`` marks a body that names something of
    the victim's; ``own`` sends the call to the attacker's own resource instead."""
    v = w.ids
    log, folder = v["log_id"], v["folder_id"]
    own_file = {"file": ("x.csv", CSV.replace(MARK, "my"))}
    roles = {"case_id": "case_id", "activity": "activity", "timestamp": "timestamp"}
    board = {"name": "b", "items": []}
    text = {"text": "t", "module_version": "0.1.0", "filter_active": False}
    dataset = {**card(), "source_log_id": log, "namespace": "mine", "name": "x"}
    context = {"log_id": log, "module_ids": [MOD, w.private_module]}
    api = "/api/v1"
    return {
        ("POST", f"{api}/event-logs/stage"): [{"files": own_file}],
        ("POST", f"{api}/event-logs/stage/{{token}}/extract"): [{"json": {"member": "a"}}],
        ("POST", f"{api}/event-logs"): [
            {"files": own_file, "data": {"folder_id": folder}, "refused": True},
            {"data": {"staging_token": v["token"]}, "refused": True},
        ],
        ("POST", f"{api}/event-logs/from-url"): [{"json": {"url": "http://127.0.0.1/a.csv"}}],
        ("POST", f"{api}/event-logs/probe-xml"): [{"files": {"file": ("x.xml", "<a/>")}}],
        ("POST", f"{api}/event-logs/probe-json"): [{"files": {"file": ("x.json", "[]")}}],
        ("PATCH", f"{api}/event-logs/{{log_id}}"): [
            {"json": {"name": "stolen"}},
            {"json": {"folder_id": folder}, "own": True, "refused": True},
        ],
        ("POST", f"{api}/event-logs/{{log_id}}/remap"): [{"json": roles}],
        ("POST", f"{api}/watched-folders"): [
            {
                "json": {"name": "w", "dest_folder_id": folder, "create_dest_folder": False},
                "refused": True,
            },
            {"json": {"name": "w", "source_path": str(_victim_dir(w))}, "refused": True},
        ],
        ("PATCH", f"{api}/watched-folders/{{watch_id}}"): [{"json": {"name": "stolen"}}],
        ("PUT", f"{api}/event-logs/{{log_id}}/active-filter"): [{"json": {"filter": []}}],
        ("PATCH", f"{api}/event-logs/{{log_id}}/events/{{row_index}}"): [
            {"json": {"field": "resource", "value": "stolen"}}
        ],
        ("POST", f"{api}/event-logs/{{log_id}}/events/bulk-fill"): [
            {"json": {"row_indices": [0], "field": "resource", "value": "stolen"}}
        ],
        ("POST", f"{api}/folders"): [{"json": {"name": "f", "parent_id": folder}, "refused": True}],
        ("PATCH", f"{api}/folders/{{folder_id}}"): [
            {"json": {"name": "stolen"}},
            {"json": {"parent_id": folder}, "own": True, "refused": True},
        ],
        ("POST", f"{api}/folders/reorder"): [  # skips what is not the caller's
            {"json": {"items": [{"kind": kind, "id": id_, "parent_id": None, "position": 7}]}}
            for kind, id_ in (("folder", folder), ("log", log))
        ],
        ("PUT", f"{api}/modules/{{module_id}}/config"): [{"json": {"config": {"a": 1}}}],
        ("PUT", f"{api}/modules/{{module_id}}/datasets/{{log_id}}/config"): [
            {"json": {"config": {"a": 1}}}
        ],
        ("POST", f"{api}/modules/install"): [
            {"files": {"file": ("m.zip", _module_zip(w.private_module, body_marker="stolen"))}}
        ],
        ("POST", f"{api}/modules/{{module_id}}/feedback"): [{"json": text}],
        ("POST", f"{api}/modules/{{module_id}}/review/request"): [{"json": {"note": "n"}}],
        ("PUT", f"{api}/modules/{{module_id}}/layout"): [{"json": {"layout": {"version": 1}}}],
        ("PUT", f"{api}/ai/config"): [{"json": {}}],
        ("POST", f"{api}/ai/route"): [{"json": {"message": "open it", "context": context}}],
        ("POST", f"{api}/ai/chat"): [
            {"json": {"messages": [{"role": "user", "content": "all"}], "context": context}}
        ],
        ("POST", f"{api}/ai/guidance/module/{{module_id}}"): [{"json": {}}],
        ("POST", f"{api}/ai/guidance/process/{{log_id}}"): [{"json": {}}],
        ("POST", f"{api}/ai/guidance/import/column-mapping"): [{"json": {"headers": ["a"]}}],
        ("POST", f"{api}/ai/guidance/import/quality/{{log_id}}"): [{"json": {}}],
        ("PUT", f"{api}/usage/config"): [{"json": {}}],
        ("POST", f"{api}/usage/sync"): [
            {
                "json": {
                    "session": {
                        "id": "s",
                        "anon_user_id": "a",
                        "started_at": "2026-01-01T00:00:00Z",
                    },
                    "events": [],
                }
            }
        ],
        ("POST", f"{api}/api-tokens"): [{"json": {"name": "t", "scopes": ["processes:read"]}}],
        ("PUT", f"{api}/api-tokens/consent"): [{"json": {"consented": True}}],
        ("PUT", f"{api}/onboarding"): [{"json": {}}],
        ("PUT", f"{api}/preferences/{{key}}"): [{"json": {"v": 1}}],
        ("POST", f"{api}/dashboards"): [{"json": {**board, "event_log_id": log}, "refused": True}],
        ("PATCH", f"{api}/dashboards/{{dashboard_id}}"): [
            {"json": {"name": "stolen"}},
            {"json": {"event_log_id": log}, "own": True, "refused": True},
        ],
        ("POST", f"{api}/dashboards/import"): [{"json": board}],
        ("POST", f"{api}/dashboards/{{dashboard_id}}/shares"): [
            {"json": {"target_user_id": w.attacker}},
            {"json": {"target_user_id": w.victim}, "own": True, "refused": True},
            {"json": {"target_team_id": v["team_id"]}, "own": True, "refused": True},
        ],
        ("DELETE", f"{api}/dashboards/{{dashboard_id}}/shares/{{share_id}}"): [
            {},
            {"own": True, "refused": True},
        ],
        ("POST", f"{api}/module-outputs/{{module_id}}/{{output_id}}/transform"): [
            {"json": {"log_id": log, "transforms": []}, "refused": True}
        ],
        ("POST", f"{api}/hub/datasets"): [{"json": dataset, "refused": True}],
        ("PATCH", f"{api}/hub/datasets/{{namespace}}/{{name}}"): [{"json": {"title": "stolen"}}],
        ("POST", f"{api}/hub/datasets/{{namespace}}/{{name}}/disable"): [{"json": {"reason": "r"}}],
        ("POST", f"{api}/hub/datasets/{{namespace}}/{{name}}/purge"): [
            {"json": {"confirm": f"{v['namespace']}/log"}}
        ],
    }


def _victim_dir(w: World) -> Path:
    return get_settings().event_logs_dir_for(w.victim) / w.ids["log_id"]


def _calls(w: World, route: ApiRoute) -> Iterator[Call]:
    bodies = _bodies(w)
    for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
        if (method, route.path) == DELETES_THE_CALLER:
            continue
        needs_body = any(p.field_info.is_required() for p in route.body_params)
        variants = bodies.get((method, route.path))
        assert variants or not needs_body, f"_bodies has nothing for {method} {route.path}"
        names = {p.name for p in route.path_params}
        required = {p.name for p in route.query_params if p.field_info.is_required()}
        takes_log = "log_id" in {p.name for p in route.query_params}
        by_module = "module_id" in names
        for module in (MOD, w.private_module) if by_module else (MOD,):
            for variant in variants or [{}]:
                kwargs = {k: x for k, x in variant.items() if k not in ("refused", "own")}
                own = variant.get("own", False)
                values = {
                    "module_id": module, "output_id": "count", "row_index": "0", "field": "activity",
                    "user_id": w.victim, "key": "ui", "provider": "anthropic",
                    "scope": "module", "path": "a", "asset_path": "a",
                    "feedback_id": "1", **w.ids, **({k: v for k, v in w.own.items() if k != "share_id"} if own else {}),
                }  # fmt: skip
                query = {name: f"{MARK} start" if name == "name" else "x" for name in required}
                if takes_log:
                    query["log_id"] = values["log_id"]
                yield Call(
                    method,
                    route.path,
                    _fill(route.path, **{n: values[n] for n in names}),
                    variant.get("refused", False)
                    or (not own and (bool(names & OWNED) or takes_log))
                    or (by_module and module == w.private_module)
                    or w.private_module in route.path,
                    query,
                    kwargs,
                )


def _fill(template: str, **values: str) -> str:
    return template.replace(":path}", "}").format(**values)


async def _snapshot(w: World) -> dict[str, Any]:
    """Every database row that mentions the victim or something of theirs, and their files."""
    from sqlalchemy import select

    from mate.api.db.engine import get_sessionmaker
    from mate.api.db.models import Base

    theirs = {w.victim, w.private_module} | {v for k, v in w.ids.items() if k != "name"}
    rows: set[str] = set()
    async with get_sessionmaker()() as session:
        for table in Base.metadata.sorted_tables:
            if table.name.startswith("analytics_"):
                continue  # the usage log records the attacker's own requests
            for row in (await session.execute(select(table))).mappings():
                if (row.get("type"), row.get("user_id")) == (JOB_TYPE_UPLOAD, w.attacker):
                    continue  # their refused attempt to replace the private module
                text = json.dumps(dict(row), default=str)
                if any(value in text for value in theirs):
                    rows.add(f"{table.name}: {text}")
    settings = get_settings()
    files = {
        str(root): tree_digest(root)
        for root in (
            settings.event_logs_dir_for(w.victim).parent,
            settings.uploaded_modules_dir / w.private_module,
            settings.datasets_dir,
            settings.staging_dir / w.victim,
        )
    }
    return {"rows": rows, "files": files}


async def test_a_second_user_gets_nothing_from_any_route(world: World) -> None:
    from mate.api.auth.dependencies import get_current_user, require_admin

    w = world
    routes = api_routes(w.app)
    assert len(routes) > 150
    problems: list[str] = []
    calls: list[Call] = []
    for route in routes:
        if route.path in PUBLIC:
            continue
        if get_current_user not in route.dependencies:
            problems.append(f"{route.path}: works without a login")
        admin = require_admin in route.dependencies
        for_admins = route.path.startswith("/api/v1/admin/")
        if for_admins and not admin and route.path not in ADMIN_PATH_FOR_EVERYONE:
            problems.append(f"{route.path}: not limited to admins")
        if admin:
            for method in route.methods - {"HEAD", "OPTIONS"}:
                url = _fill(route.path, **{p.name: "1" for p in route.path_params})
                r = await w.client.request(method, url)
                if r.status_code != 403:
                    problems.append(f"{method} {route.path}: {r.status_code}, not 403")
        elif route.path not in ENDLESS:
            calls += _calls(w, route)

    # The ids are real: their owner is let in wherever the attacker will knock.
    w.be(w.victim, "admin")  # reading a private dataset takes the curator's role
    for call in calls:
        if call.method == "GET" and call.names_victim and call.template not in NOT_FOR_OWNER:
            r = await w.send(call)
            if r.status_code in REFUSED and "has no output" not in r.text:
                problems.append(f"owner: GET {call.template}: {r.status_code} {r.text[:200]}")
            if str(get_settings().data_dir) in r.text:
                problems.append(f"names a server path: GET {call.template}: {r.text[:200]}")

    before = await _snapshot(w)
    w.be(w.attacker)
    # Deleting last, or a removed module would answer for the routes after it.
    for call in sorted(calls, key=lambda call: call.method == "DELETE"):
        r = await w.send(call)
        where = f"{call.method} {call.url} {call.query or ''}: {r.status_code} {r.text[:200]}"
        if MARK in r.text:
            problems.append(f"LEAK {where}")
        if str(get_settings().data_dir) in r.text:
            problems.append(f"names a server path: {where}")
        if (
            call.names_victim
            and r.status_code not in REFUSED
            and (call.method, call.template) not in SILENT
        ):
            problems.append(f"not refused: {where}")
        if r.status_code in (422, 500):
            problems.append(f"the call itself is wrong: {where}")
    assert not problems, "\n" + "\n".join(problems)
    assert MARK not in "".join(w.prompts)
    after = await _snapshot(w)
    assert after["files"] == before["files"]
    assert after["rows"] ^ before["rows"] == set()


def _tool_arguments(w: World, fn: Any) -> list[dict[str, Any]]:
    """Arguments that point a tool at the victim, for each module it could be asked about."""
    values: dict[str, Any] = {
        **w.ids,
        "watched_folder_id": w.ids["watch_id"],
        "target_team_id": w.ids["team_id"],
        "event_log_id": w.ids["log_id"],
        "parent_id": w.ids["folder_id"],
        "dest_folder_id": w.ids["folder_id"],
        "create_dest_folder": False,
        "slug": f"{w.ids['namespace']}/log",
        "output_id": "count",
        "url": "http://127.0.0.1/a.csv",
        "name": f"{MARK} start",
        "q": "",
        "case_id": "case_id",
        "activity": "activity",
        "timestamp": "timestamp",
        "filter": [],
        "config": {"a": 1},
        "enabled": True,
        "snapshot": {"name": "b", "items": []},
        "timeout_seconds": 1,
        "section": "overview",
        "concurrency": 1,
        "user_id": w.victim,
        "confirm": True,
    }
    names = [n for n in inspect.signature(fn).parameters if n != "ctx"]
    skipped = {"token": "a staged upload is no tool argument"}
    modules = (MOD, w.private_module) if "module_id" in names else (None,)
    return [
        {n: {**values, "module_id": m}[n] for n in names if n in values or n == "module_id"}
        for m in modules
        if not skipped.keys() & set(names)
    ]


async def _tool_answer(fn: Any, ctx: Any, arguments: dict[str, Any]) -> tuple[bool, str]:
    """``(refused, text)`` of one tool call. Any other error ("still computing", "bad
    argument") means the caller got past the check, so it does not count as refused."""
    from mate.api.mcp.errors import MCPToolError

    try:
        return False, json.dumps(await fn(ctx, **arguments), default=str)
    except MCPToolError as exc:
        assert exc.code != "internal", exc
        return exc.code in ("not_found", "forbidden", "scope_missing"), str(exc)


async def test_a_second_user_gets_nothing_from_any_tool(world: World) -> None:
    from mate.api.mcp import limits
    from mate.api.mcp.registry import all_tool_specs

    w = world
    specs = all_tool_specs()
    assert len(specs) > 90
    problems: list[str] = []
    for spec in specs:  # the arguments are real: they work for the victim
        if spec.write or spec.toolset in ("meta", "admin") or spec.name in NOT_FOR_THIS_LOG:
            continue
        for arguments in _tool_arguments(w, spec.fn):
            limits.reset_for_tests()
            owner = _principal(w.victim)
            owner = replace(owner, user=replace(owner.user, roles=("user", "admin")))
            refused, text = await _tool_answer(spec.fn, _FakeCtx(owner), arguments)
            if refused:
                problems.append(f"owner: {spec.name} {arguments}: {text[:200]}")
    before = await _snapshot(w)
    theirs = OWNED | {"watched_folder_id", "slug", "event_log_id", "parent_id", "dest_folder_id"}
    for spec in sorted(specs, key=lambda spec: spec.destructive):
        for arguments in _tool_arguments(w, spec.fn):
            limits.reset_for_tests()
            caller = _principal(w.attacker)
            if spec.toolset == "admin":  # an admin tool refuses every API token anyway
                caller = replace(caller, auth_type="oauth", token_id=None)
            refused, text = await _tool_answer(spec.fn, _FakeCtx(caller), arguments)
            where = f"{spec.name} {arguments}: {text[:200]}"
            if MARK in text.replace(f"{MARK} start", ""):
                problems.append(f"LEAK {where}")
            named = theirs & arguments.keys() or arguments.get("module_id") == w.private_module
            if (named or spec.toolset == "admin") and not refused:
                problems.append(f"not refused: {where}")
            if spec.name in NOT_FOR_THIS_LOG and "Event log" not in text:
                problems.append(f"refused for another reason: {where}")
    assert not problems, "\n" + "\n".join(problems)
    after = await _snapshot(w)
    assert after["files"] == before["files"]
    assert after["rows"] ^ before["rows"] == set()


async def test_a_token_reaches_only_the_tools_of_its_scopes(world: World) -> None:
    from mate.api.mcp import limits
    from mate.api.mcp.registry import all_tool_specs
    from mate.api.mcp.scopes import ALL_SCOPES

    read_only = tuple(s for s in ALL_SCOPES if s.endswith(":read"))
    problems: list[str] = []
    for spec in all_tool_specs():
        for scopes in ((), read_only) if spec.write else ((),):
            limits.reset_for_tests()
            ctx = _FakeCtx(_principal(world.attacker, scopes))
            refused, text = await _tool_answer(spec.fn, ctx, _tool_arguments(world, spec.fn)[0])
            if spec.toolset not in ("meta", "admin") and not (
                refused and "[scope_missing]" in text
            ):
                problems.append(f"{spec.name} with {scopes}: {text[:200]}")
    assert not problems, "\n" + "\n".join(problems)


async def test_the_event_stream_carries_only_the_callers_events(world: World) -> None:
    from mate.api.events import get_event_bus
    from mate.api.routes.events_sse import stream_events

    from .conftest import make_user

    reply = await stream_events(make_user(world.attacker), ["probe.*"])
    stream = aiter(reply.body_iterator)
    first = asyncio.ensure_future(anext(stream))
    bus = get_event_bus()
    async with asyncio.timeout(10):
        while not first.done():  # until the subscription is up
            await bus.publish("probe.theirs", {"user_id": world.victim, "v": MARK})
            await bus.publish("probe.nobodys", {"v": MARK})
            await bus.publish("probe.mine", {"user_id": world.attacker})
            await asyncio.wait({first}, timeout=0.05)
    assert "probe.mine" in first.result()
    await stream.aclose()
