"""The web UI's request header must be allowed for a frontend on another origin."""
from api_service.app import create_app
from api_service.auth.limiter import limiter


def test_the_web_ui_header_passes_the_cors_preflight(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", limiter.enabled)  # create_app() switches it on; restore after
    response = create_app().test_client().options("/api/config/save", headers={
        "Origin": "http://localhost:5173", "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "x-requested-with"})
    assert "x-requested-with" in response.headers.get("Access-Control-Allow-Headers", "").lower()
