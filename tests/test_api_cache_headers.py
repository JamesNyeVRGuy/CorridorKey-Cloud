"""Default Cache-Control on API responses."""

from __future__ import annotations

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.testclient import TestClient

from web.api.cache_headers import APICacheControlMiddleware, install_api_error_cache_control


def _client() -> TestClient:
    app = FastAPI()
    app.add_middleware(APICacheControlMiddleware)

    @app.get("/api/plain")
    def plain():
        return {"ok": True}

    @app.get("/api/stream")
    def stream():
        return StreamingResponse(iter([b"data"]), media_type="application/x-tar")

    @app.get("/api/own")
    def own():
        return PlainTextResponse("ok", headers={"Cache-Control": "private, max-age=60"})

    @app.get("/metrics")
    @app.get("/apix")
    def outside():
        return PlainTextResponse("ok")

    @app.get("/api/raises")
    def raises():
        raise RuntimeError("boom")

    install_api_error_cache_control(app)
    return TestClient(app, raise_server_exceptions=False)


def test_default_added_to_api_responses():
    client = _client()
    for path in ("/api/plain", "/api/stream", "/api/missing"):
        assert client.get(path).headers["cache-control"] == "private, no-store", path


def test_unhandled_api_error_gets_no_store():
    response = _client().get("/api/raises")
    assert response.status_code == 500
    assert response.headers["cache-control"] == "private, no-store"


def test_route_header_kept():
    r = _client().get("/api/own")
    assert r.headers.get_list("cache-control") == ["private, max-age=60"]


def test_non_api_paths_untouched():
    client = _client()
    for path in ("/metrics", "/apix", "/missing"):
        assert "cache-control" not in client.get(path).headers, path


def test_create_app_remains_fastapi_and_wraps_errors():
    from web.api.app import create_app

    app = create_app()
    assert isinstance(app, FastAPI)

    @app.get("/api/test-raises")
    def raises():
        raise RuntimeError("boom")

    response = TestClient(app, raise_server_exceptions=False).get("/api/test-raises")
    assert response.status_code == 500
    assert response.headers["cache-control"] == "private, no-store"
