from __future__ import annotations

import uuid

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from fastapiobserver import ObservabilitySettings, install_observability
from fastapiobserver.middleware import _extract_route_template  # type: ignore[attr-defined]
from fastapiobserver.middleware.events import UNMATCHED_ROUTE


def test_request_line_contains_the_full_route_template(caplog):
    import logging
    app = FastAPI()
    router = APIRouter(prefix="/items")

    @router.get("/{item_id}")
    async def item(item_id: str):
        return {"id": item_id}

    app.include_router(router, prefix="/v1")
    install_observability(app, metrics_enabled=False, configure_logging=False)
    with caplog.at_level(logging.INFO), TestClient(app) as client:
        assert client.get("/v1/items/42").status_code == 200
        assert client.get("/scanner-private-path").status_code == 404
    records = [r.event for r in caplog.records if r.msg.startswith("request.")]
    assert records[0]["http.route"] == "/v1/items/{item_id}"
    assert records[0]["path"] == "/v1/items/42"
    assert "http.route" not in records[1]


def test_mounted_files_are_labelled_with_their_mount(caplog, tmp_path):
    import logging

    from starlette.staticfiles import StaticFiles

    (tmp_path / "app.css").touch()
    app = FastAPI()
    app.mount("/static", StaticFiles(directory=tmp_path))

    @app.get("/{page}")
    async def page(page: str):
        return {}

    install_observability(app, metrics_enabled=False, configure_logging=False)
    with caplog.at_level(logging.INFO, logger="fastapiobserver.middleware"):
        assert TestClient(app).get("/static/app.css").status_code == 200

    [record] = [r for r in caplog.records if r.msg == "request.completed"]
    assert record.event["http.route"] == "/static"


def test_numbers_in_a_template_are_kept():
    pytest.importorskip("prometheus_client")
    app = FastAPI()
    for version in (1, 2):
        app.add_api_route(f"/api/{version}/users", lambda: {})
    install_observability(app, ObservabilitySettings(service="numbers"), metrics_enabled=True)
    client = TestClient(app)
    client.get("/api/1/users")
    client.get("/api/2/users")

    counts = [
        line for line in client.get("/metrics").text.splitlines()
        if line.startswith("http_requests_total") and 'service="numbers"' in line
    ]
    assert ['path="/api/1/users"' in line for line in counts] == [True, False]
    assert ['path="/api/2/users"' in line for line in counts] == [False, True]


def test_plain_route_resolution_is_reused_after_response_completion():
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    calls = []

    class ObservedRoute(Route):
        def matches(self, scope):
            calls.append(scope["path"])
            return super().matches(scope)

    async def endpoint(request):
        calls.clear()  # Exclude the router's own lookup.
        return PlainTextResponse("ok")

    app = FastAPI()
    app.router.routes.append(ObservedRoute("/plain/{name}", endpoint))
    install_observability(app, metrics_enabled=False, configure_logging=False)
    with TestClient(app) as client:
        assert client.get("/plain/example").status_code == 200
    assert calls == ["/plain/example"]


def test_rejected_scope_does_not_scan_routes():
    from types import SimpleNamespace

    class UnreachedRoute:
        path = "/secret/{name}"
        def matches(self, scope):
            raise AssertionError("Routing was never reached")

    scope = {"app": SimpleNamespace(routes=[UnreachedRoute()]), "path": "/secret/alice"}
    assert _extract_route_template(scope) == UNMATCHED_ROUTE


@pytest.mark.parametrize(
    ("scope", "template"),
    [
        ({"route": type("Route", (), {"path": "/orgs/{org_id}/teams/{team_id}"})()},
         "/orgs/{org_id}/teams/{team_id}"),
        ({}, UNMATCHED_ROUTE),
        ({"route": None}, UNMATCHED_ROUTE),
        ({"route": object()}, UNMATCHED_ROUTE),  # a mounted sub-app's route has no path
    ],
)
def test_route_template_comes_only_from_a_matched_route(scope: dict, template: str) -> None:
    assert _extract_route_template(scope) == template


def test_plain_starlette_route_is_labelled_by_its_path() -> None:
    from starlette.responses import PlainTextResponse

    router = APIRouter()
    router.add_route("/nested/{name}", lambda request: PlainTextResponse("ok"))
    app = FastAPI()
    app.add_route("/plain/{name}", lambda request: PlainTextResponse("ok"))
    app.include_router(router, prefix="/v1")
    install_observability(app, ObservabilitySettings(metrics_enabled=True))
    client = TestClient(app)
    for path in ("/plain/abc", "/v1/nested/abc"):
        assert client.get(path).status_code == 200

    metrics = client.get("/metrics").text
    assert 'path="/plain/{name}"' in metrics
    assert 'path="/v1/nested/{name}"' in metrics


def test_scanner_404s_share_one_metrics_label() -> None:
    app = FastAPI()

    @app.get("/orders/{order_id}")
    def order(order_id: int) -> dict[str, int]:
        return {"order_id": order_id}

    install_observability(app, ObservabilitySettings(metrics_enabled=True))
    client = TestClient(app)  # no lifespan: exclusions must still apply

    def unmatched_requests() -> float:
        return sum(
            float(line.rsplit(" ", 1)[1])
            for line in client.get("/metrics").text.splitlines()
            if line.startswith("http_requests_total{") and f'path="{UNMATCHED_ROUTE}"' in line
        )

    before = unmatched_requests()
    probes = [f"/probe-{uuid.uuid4().hex[:8]}.php" for _ in range(20)]
    for path in probes:
        assert client.get(path).status_code == 404
    after_probes = unmatched_requests()
    client.get("/healthz")  # excluded by default, though no route serves it

    assert after_probes - before == 20
    assert unmatched_requests() == after_probes
    assert not any(path in client.get("/metrics").text for path in probes)


def test_routers_included_with_a_prefix_keep_it_in_the_label() -> None:
    # Since FastAPI 0.137, scope["route"].path leaves out prefixes given to
    # include_router() and those of outer routers (fastapi/fastapi#16051).
    app = FastAPI()
    v1, v2, inner = APIRouter(), APIRouter(), APIRouter()

    @v1.get("/items/{item_id}")
    def v1_item(item_id: str) -> dict[str, str]:
        return {}

    @v2.get("/items/{item_id}")
    def v2_item(item_id: str) -> dict[str, str]:
        return {}

    @inner.get("/ping")
    def ping() -> dict[str, str]:
        return {}

    v2.include_router(inner, prefix="/admin")
    app.include_router(v1, prefix="/v1")
    app.include_router(v2, prefix="/v2")
    install_observability(app, ObservabilitySettings(metrics_enabled=True))
    client = TestClient(app)
    for path in ("/v1/items/1", "/v2/items/1", "/v2/admin/ping"):
        assert client.get(path).status_code == 200

    labels = {
        line.split('path="', 1)[1].split('"', 1)[0]
        for line in client.get("/metrics").text.splitlines()
        if line.startswith("http_requests_total{")
    }
    assert {"/v1/items/{item_id}", "/v2/items/{item_id}", "/v2/admin/ping"} <= labels
    assert "/items/{item_id}" not in labels


def test_preflights_rejections_and_made_up_methods_add_no_series() -> None:
    from fastapi.middleware.cors import CORSMiddleware

    app = FastAPI()
    app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"])

    @app.get("/orders/{order_id}")
    def order(order_id: int) -> dict[str, int]:
        return {"order_id": order_id}

    install_observability(app, ObservabilitySettings(metrics_enabled=True))
    client = TestClient(app)
    preflight = {"Origin": "https://a.example", "Access-Control-Request-Method": "GET"}
    for i in range(3):
        assert client.options(f"/random-{i}", headers=preflight).status_code == 200
        client.request(f"MADEUP{i}", "/orders/1")

    labels = {
        line.split("{", 1)[1].rsplit("}", 1)[0]
        for line in client.get("/metrics").text.splitlines()
        if line.startswith("http_requests_total{")
    }
    assert not any("random-" in label or "MADEUP" in label for label in labels)
    unmatched_preflight = f'method="OPTIONS",path="{UNMATCHED_ROUTE}"'
    assert any(unmatched_preflight in label for label in labels)
    assert any('method="_OTHER",path="/orders/{order_id}"' in label for label in labels)
