"""Regression guards for API route surface and dependency-override identity."""

from collections.abc import Callable, Iterable, Iterator
from typing import Any

from api.app import app, get_redis
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute

EXPECTED_ROUTES: set[tuple[str, str]] = {
    ("GET", "/healthz"),
    ("POST", "/v1/runs"),
    ("GET", "/v1/runs"),
    ("GET", "/v1/runs/{run_id}"),
    ("POST", "/v1/runs/{run_id}/cancel"),
    ("GET", "/v1/runs/{run_id}/events"),
    ("GET", "/v1/runs/{run_id}/stream"),
    ("POST", "/v1/runs/{run_id}/replay"),
    ("POST", "/v1/customers/{tenant_id}/runs"),
    ("GET", "/v1/customers/{tenant_id}/runs"),
    ("GET", "/v1/customers/{tenant_id}/runs/{run_id}"),
    ("POST", "/v1/customers/{tenant_id}/runs/{run_id}/cancel"),
    ("GET", "/v1/run"),
}


def _iter_api_routes(routes: Iterable[Any]) -> Iterator[APIRoute]:
    for item in routes:
        if isinstance(item, APIRoute):
            yield item
        else:
            nested = getattr(item, "original_router", None)
            if nested is not None:
                yield from _iter_api_routes(nested.routes)


def _collect_dependency_calls(dependant: Dependant) -> list[Callable[..., Any]]:
    calls: list[Callable[..., Any]] = []
    if dependant.call is not None:
        calls.append(dependant.call)
    for sub in dependant.dependencies:
        calls.extend(_collect_dependency_calls(sub))
    return calls


def test_route_surface_matches_contract() -> None:
    actual: set[tuple[str, str]] = set()
    for route in _iter_api_routes(app.routes):
        for method in route.methods or set():
            if method in {"HEAD", "OPTIONS"}:
                continue
            actual.add((method, route.path))
    assert EXPECTED_ROUTES <= actual


def test_all_routes_share_get_redis_identity_with_api_app() -> None:
    matched_routes = 0
    for route in _iter_api_routes(app.routes):
        methods = (route.methods or set()) - {"HEAD", "OPTIONS"}
        if not any((m, route.path) in EXPECTED_ROUTES for m in methods):
            continue
        matched_routes += 1
        redis_deps = [
            call
            for call in _collect_dependency_calls(route.dependant)
            if getattr(call, "__name__", None) == "get_redis"
        ]
        assert redis_deps, f"expected get_redis dependency on {route.path}"
        assert all(dep is get_redis for dep in redis_deps), (
            f"{route.path} depends on a different get_redis object than api.app.get_redis"
        )
    assert matched_routes == len(EXPECTED_ROUTES)
