"""Requests carrying the saved Seer key stay on the configured address."""
import asyncio
from unittest.mock import patch

from aiohttp import web
from flask import Flask, g

from api_service.blueprints.ai_search import routes as ai_routes
from api_service.blueprints.health.routes import _check_seer


async def _with_server(handler, call):
    """Run ``call(base_url, seen)`` against a local server answering every path with ``handler``."""
    seen = []

    async def record(request):
        seen.append((request.path, dict(request.cookies), request.headers.get("X-Api-Key")))
        return handler(request)

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", record)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        return await call(f"http://127.0.0.1:{runner.addresses[0][1]}", seen), seen
    finally:
        await runner.cleanup()


def _redirect(request):
    if request.path == "/elsewhere":
        return web.json_response({})
    return web.Response(status=307, headers={"Location": "/elsewhere"})


def test_health_check_does_not_follow_redirects():
    async def call(base, _seen):
        return await _check_seer(base, "key")

    result, seen = asyncio.run(_with_server(_redirect, call))
    assert result == "error"
    assert [path for path, _, _ in seen] == ["/api/v1/status"]


def _ai_request(base):
    app = Flask(__name__)
    app.register_blueprint(ai_routes.ai_search_bp, url_prefix="/api/ai-search")

    @app.before_request
    def _user():
        g.current_user = {"id": "1", "role": "admin"}

    config = {"SEER_API_URL": base, "SEER_TOKEN": "key", "SEER_SESSION_TOKEN": "sess"}
    with (patch.object(ai_routes.ConfigService, "get_runtime_config", return_value=config),
          patch.object(ai_routes, "_record_local_request")):
        return app.test_client().post("/api/ai-search/request", json={"tmdb_id": 5, "media_type": "movie"})


def test_ai_search_request_does_not_follow_redirects():
    async def call(base, _seen):
        return await asyncio.to_thread(_ai_request, base)

    response, seen = asyncio.run(_with_server(_redirect, call))
    assert response.status_code == 500
    assert [path for path, _, _ in seen] == ["/api/v1/request"]


def test_ai_search_request_still_retries_with_the_api_key():
    def forbid_session(request):
        return web.json_response({}, status=201 if request.headers.get("X-Api-Key") else 403)

    async def call(base, _seen):
        return await asyncio.to_thread(_ai_request, base.replace("127.0.0.1", "localhost"))

    response, seen = asyncio.run(_with_server(forbid_session, call))
    assert response.status_code == 200
    assert [(cookies.get("connect.sid"), key) for _, cookies, key in seen] == [("sess", None), (None, "key")]
