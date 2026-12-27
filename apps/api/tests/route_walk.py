"""Every HTTP route the running app serves, module routes included.

Tests that must hold for *all* routes (takedown gates, tenant isolation) discover them
here instead of listing them, so a new route is covered the day it is added.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute, iter_route_contexts


@dataclass(frozen=True)
class ApiRoute:
    methods: frozenset[str]
    path: str
    path_params: list[Any]
    query_params: list[Any]
    body_params: list[Any]
    dependencies: frozenset[Callable[..., Any]]


def _flatten(dependant: Dependant) -> Iterator[Dependant]:
    yield dependant
    for child in dependant.dependencies:
        yield from _flatten(child)


def _unique(fields: list[Any]) -> list[Any]:
    """A parameter two dependencies share is still one parameter."""
    return list({field.name: field for field in fields}.values())


def api_routes(app: FastAPI) -> list[ApiRoute]:
    out: list[ApiRoute] = []
    for route in iter_route_contexts(app.routes):
        if not isinstance(route.original_route, APIRoute):
            continue
        nodes = list(_flatten(route.dependant))
        out.append(
            ApiRoute(
                methods=frozenset(route.methods or ()),
                path=route.path or "",
                path_params=_unique([p for n in nodes for p in n.path_params]),
                query_params=_unique([p for n in nodes for p in n.query_params]),
                body_params=_unique([p for n in nodes for p in n.body_params]),
                dependencies=frozenset(n.call for n in nodes if n.call is not None),
            )
        )
    return out
