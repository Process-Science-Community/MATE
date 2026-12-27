"""What an agent gets when a result is too large: valid JSON, whole items and the way to the
rest. And the tool list: a tool asks for exactly the scope it is listed under."""

from __future__ import annotations

import inspect
import json
from types import SimpleNamespace
from typing import Any

import pytest

from mate.api.auth import ADMIN_ROLE
from mate.api.auth.dependencies import CurrentUser
from mate.api.mcp.auth import MCPPrincipal
from mate.api.mcp.errors import CODE_SCOPE_MISSING, MCPToolError
from mate.api.mcp.output import CONTINUE, MAX_OUTPUT_BYTES, cap, dumps
from mate.api.mcp.pagination import decode_cursor, page_envelope
from mate.api.mcp.registry import ToolSpec, all_tool_specs
from mate.api.mcp.scopes import ALL_SCOPES
from mate.api.mcp.server import mcp

ROWS = [{"id": i, "name": f"Prüfung {i}", "share": i / 7} for i in range(5000)]


def _read_all(full: dict[str, Any], path: str) -> Any:
    """Follow `omitted` for *path* the way an agent does."""
    part = cap(full, hint=CONTINUE)
    value: Any = part
    for key in path.split("/"):
        value = value[key]
    seen = value
    for _ in range(100):
        left = next((o for o in part.get("omitted", []) if o["path"] == path), None)
        if left is None:
            return seen
        part = cap(full, path=path, offset=left["next_offset"])
        assert len(dumps(part).encode()) <= MAX_OUTPUT_BYTES
        value = part["value"]
        seen = {**seen, **value} if isinstance(seen, dict) else seen + value
    raise AssertionError("never finished")


@pytest.mark.parametrize(
    "value",
    [
        ROWS,
        {str(i): [i, i + 1] for i in range(9000)},  # a map with very many keys
        'ä"\n\\' * 30_000,  # characters JSON escapes, of more than one byte
        [["x" * 60_000, 1], "end"],  # one item alone is too large
    ],
    ids=["rows", "map", "text", "large-item"],
)
def test_a_large_result_is_valid_json_and_can_be_read_to_the_end(value: Any) -> None:
    full = {"log_id": "l", "output": {"summary": {"cases": 3}, "big": value}}
    first = cap(full, hint=CONTINUE)
    text = dumps(first)
    assert len(text.encode()) <= MAX_OUTPUT_BYTES
    assert json.loads(text)["truncated"] is True
    assert first["output"]["summary"] == {"cases": 3}  # what is small stays whole
    seen = _read_all(full, "output/big")
    if isinstance(value, list) and isinstance(value[0], list):
        assert (len(seen), seen[-1]) == (2, "end")
    else:
        assert seen == value


def test_every_large_field_gets_a_share() -> None:
    out = cap({"nodes": ROWS, "edges": ROWS, "n": 1})
    assert len(out["nodes"]) > 100 and len(out["edges"]) > 100
    assert {o["path"]: o["total"] for o in out["omitted"]} == {"nodes": 5000, "edges": 5000}


def test_a_path_reads_one_part_and_a_wrong_one_names_the_choices() -> None:
    full = {"output": {"a/b": [1, 2, 3], "c": 4}}
    assert cap(full, path="output/a~1b", offset=1)["value"] == [2, 3]
    assert cap(full, path="/output/c")["value"] == 4
    for path in ("output/x", "output/a~1b/9", "output/c/0"):
        with pytest.raises(MCPToolError, match="invalid"):
            cap(full, path=path)
    with pytest.raises(MCPToolError, match="Known here: a/b, c"):
        cap(full, path="output/x")


def test_a_page_of_large_items_ends_early_and_goes_on_there() -> None:
    items = [{"id": i, "text": "x" * 3000} for i in range(50)]
    seen: list[Any] = []
    offset = 0
    while True:
        page = page_envelope(items[offset : offset + 20], offset=offset, limit=20, total=50)
        assert len(dumps(page).encode()) <= MAX_OUTPUT_BYTES
        seen += page["items"]
        if page["next_cursor"] is None:
            break
        offset = decode_cursor(page["next_cursor"])
    assert seen == items


def _ctx(scopes: tuple[str, ...], auth_type: str = "oauth", *, admin: bool = True) -> Any:
    user = CurrentUser(
        id="scope-probe",
        email=None,
        preferred_username=None,
        name=None,
        roles=(ADMIN_ROLE,) if admin else (),
    )
    caller = MCPPrincipal(user=user, token_id=None, scopes=scopes, auth_type=auth_type)
    request = SimpleNamespace(scope={"mate_principal": caller})
    return SimpleNamespace(request_context=SimpleNamespace(request=request))


@pytest.mark.parametrize("spec", all_tool_specs(), ids=lambda s: s.name)
async def test_a_tool_asks_for_the_scope_it_is_listed_under(spec: ToolSpec) -> None:
    """`tools/list` hides by the declared scope, `authz` decides by the one in the body. If
    they differ, a token sees tools it cannot call or misses some it could."""
    if spec.scope is None:
        assert spec.toolset == "meta"
        return
    required = {
        name: {} if "dict" in str(p.annotation) else "x"
        for name, p in list(inspect.signature(spec.fn).parameters.items())[1:]
        if p.default is inspect.Parameter.empty
    }
    others = tuple(s for s in ALL_SCOPES if s != spec.scope)
    with pytest.raises(MCPToolError) as ei:
        await spec.fn(_ctx(others), **required)
    assert ei.value.code == CODE_SCOPE_MISSING
    assert spec.scope in str(ei.value)


@pytest.mark.parametrize(
    ("ctx", "sees_admin"),
    [
        (_ctx(ALL_SCOPES), True),
        (_ctx(ALL_SCOPES, "pat"), False),
        (_ctx(ALL_SCOPES, admin=False), False),
    ],
)
def test_admin_tools_are_listed_for_administrators_only(ctx: Any, sees_admin: bool) -> None:
    from mate.api.mcp.server import _may_use

    caller = ctx.request_context.request.scope["mate_principal"]
    admin = [s for s in all_tool_specs() if s.toolset == "admin"]
    assert {_may_use(s, caller, read_only=False) for s in admin} == {sees_admin}
    writes = [s for s in all_tool_specs() if s.write]
    assert not any(_may_use(s, caller, read_only=True) for s in writes)


async def test_the_tool_list_stays_small() -> None:
    """Every client loads it into its context before the first question."""
    tools = await mcp.list_tools()
    size = sum(len(t.model_dump_json(exclude_none=True, by_alias=True)) for t in tools)
    assert size / len(tools) < 480
