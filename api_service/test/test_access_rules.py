"""Who may do what: each case pins one rule of the multi-user setup."""
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g, jsonify

from api_service.api.v1 import blueprint as v1
from api_service.auth import middleware
from api_service.auth.limiter import limiter
from api_service.blueprints.ai_search import routes as ai_routes
from api_service.blueprints.auth import routes as auth_routes
from api_service.blueprints.integrations import routes as integration_routes
from api_service.blueprints.jobs import routes as job_routes
from api_service.db import database_manager as dm_mod
from api_service.db.database_manager import DatabaseManager

ADMIN = {"id": "1", "username": "admin", "role": "admin"}
NO_PAGES = {"id": "2", "username": "bob", "role": "user", "visible_tabs": "requests"}


def _app(blueprint=None, prefix=None, user=None):
    app = Flask(__name__)
    if user:
        @app.before_request
        def _user():
            g.current_user = user
            g.api_key_id = 1
    if blueprint:
        app.register_blueprint(blueprint, url_prefix=prefix)
    return app


@pytest.fixture
def db(tmp_path):
    with (patch.object(dm_mod, "DB_PATH", str(tmp_path / "rules.db")),
          patch("api_service.db.database_manager.load_env_vars", return_value={"DB_TYPE": "sqlite"})):
        DatabaseManager._instance = None
        yield DatabaseManager()
    DatabaseManager._instance = None


def _status(db, tmdb_id):
    with db.get_connection() as conn:
        return conn.execute("SELECT status FROM pending_requests WHERE tmdb_id=?", (tmdb_id,)).fetchone()[0]


def test_only_admins_lift_a_blacklist_set_by_someone_else(db):
    for tmdb_id, blacklisted_by in (("10", 1), ("20", 2)):
        db.enqueue_request(tmdb_id, "movie", None, {}, status="awaiting_approval", owner_id=2)
        with db.get_connection() as conn:
            row_id = conn.execute("SELECT id FROM pending_requests WHERE tmdb_id=?", (tmdb_id,)).fetchone()[0]
        db.decide_suggestions([row_id], None, blacklisted_by, False, True)
    with db.get_connection() as conn:
        ids = [row[0] for row in conn.execute("SELECT id FROM pending_requests")]

    assert db.request_rejected(ids, 2, True, user_id=2) == 1
    assert (_status(db, "10"), _status(db, "20")) == ("rejected", "queued")
    assert db.is_suggestion_blacklisted("10", "movie") and not db.is_suggestion_blacklisted("20", "movie")

    assert db.request_rejected(ids, None, True) == 1
    assert not db.is_suggestion_blacklisted("10", "movie")


@pytest.mark.parametrize("mode", ["disabled", "local_bypass", "trusted_header"])
def test_browser_form_posts_from_other_origins_get_no_implicit_identity(mode):
    app = _app()
    app.before_request(middleware.enforce_authentication)
    app.add_url_rule("/api/thing", "thing", lambda: jsonify(ok=True), methods=["GET", "POST"])
    client = app.test_client()
    other = {"Origin": "http://elsewhere.example"}
    with patch.object(middleware, "_resolve_auth_mode", return_value=mode), \
            patch.object(middleware, "_local_bypass_allowed", return_value=True), \
            patch.object(middleware, "_is_trusted_header_peer", return_value=True), \
            patch.object(middleware, "_resolve_trusted_header_user", return_value=ADMIN), \
            patch.object(middleware, "_load_bypass_user_context", return_value=ADMIN):
        assert client.post("/api/thing", headers=other).status_code == 403
        assert client.post("/api/thing", headers={"Origin": "null"}, data={"a": "1"}).status_code == 403
        # Scripts, the web UI (also behind a proxy that rewrites Host) and reads keep working.
        assert client.post("/api/thing").status_code == 200
        assert client.post("/api/thing", headers={"Origin": "http://localhost"}).status_code == 200
        assert client.post("/api/thing", headers=other, json={}).status_code == 200
        assert client.post("/api/thing", headers={**other, "X-Requested-With": "XMLHttpRequest"}).status_code == 200
        assert client.get("/api/thing", headers=other).status_code == 200


@pytest.mark.parametrize("mode, expected", [("trusted_header", 403), ("enabled", 200)])
def test_usernames_are_fixed_when_the_proxy_names_the_account(db, mode, expected):
    with db.get_connection() as conn:
        conn.execute("INSERT INTO auth_users(id,username,password_hash,role) VALUES (2,'bob','h','user')")
        conn.commit()
    client = _app(auth_routes.auth_bp, "/api/auth", NO_PAGES).test_client()
    with patch.object(auth_routes, "DatabaseManager", return_value=db), \
            patch.object(auth_routes, "_resolve_auth_mode", return_value=mode):
        assert client.patch("/api/auth/me", json={"username": "alice"}).status_code == expected
        assert client.patch("/api/auth/me", json={"username": "bob" if expected == 403 else "alice"}).status_code == 200


@pytest.mark.parametrize("mode, offered", [("trusted_header", False), ("enabled", True)])
def test_self_registration_is_closed_when_the_proxy_names_the_account(db, monkeypatch, mode, offered):
    monkeypatch.setattr(limiter, "enabled", False)
    client = _app(auth_routes.auth_bp, "/api/auth").test_client()
    with patch.object(auth_routes, "DatabaseManager", return_value=db), \
            patch.object(auth_routes, "_resolve_auth_mode", return_value=mode), \
            patch.object(auth_routes.ConfigService, "get_runtime_config",
                         return_value={"ALLOW_REGISTRATION": True}):
        assert client.get("/api/auth/status").get_json()["allow_registration"] is offered
        response = client.post("/api/auth/register", json={"username": "alice", "password": "long-enough-password"})
    assert response.status_code == (201 if offered else 403), response.get_json()
    assert bool(db.get_auth_user_by_username("alice")) is offered


@pytest.mark.parametrize("action", ["preview", "runs"])
def test_public_api_job_actions_need_the_jobs_page(action):
    client = _app(v1.public_api_v1_bp, "/api/v1", NO_PAGES).test_client()
    with patch.object(v1, "JobRepository") as repository, patch.object(v1, "JobManager") as manager:
        response = client.post(f"/api/v1/jobs/1/{action}")
    assert response.status_code == 403
    repository.assert_not_called()
    manager.get_instance.assert_not_called()


def test_clients_cannot_create_system_jobs():
    client = _app(job_routes.jobs_bp, "/api/jobs", ADMIN).test_client()
    body = {"name": "n", "job_type": "discover", "media_type": "movie", "filters": {},
            "schedule_type": "preset", "schedule_value": "daily", "enabled": False, "is_system": True}
    with patch.object(job_routes, "JobRepository") as repository, patch.object(job_routes, "get_job_manager"):
        repository.return_value.create_job.return_value = 1
        response = client.post("/api/jobs", json=body)
    assert response.status_code == 201, response.get_json()
    assert not repository.return_value.create_job.call_args.args[0].get("is_system")


def test_clearing_the_shared_seen_history_needs_the_ai_search_page():
    client = _app(ai_routes.ai_search_bp, "/api/ai-search", NO_PAGES).test_client()
    with patch.object(ai_routes, "DatabaseManager") as database:
        assert client.delete("/api/ai-search/seen", json={}).status_code == 403
    database.assert_not_called()


def test_account_link_attempts_are_limited_like_sign_ins():
    app = _app(integration_routes.integrations_bp, "/api/integrations", NO_PAGES)
    limiter.init_app(app)
    limiter.reset()
    client = app.test_client()
    with patch.object(integration_routes, "_read_credentials", side_effect=ValueError("no")):
        for provider in ("jellyfin", "emby", "plex"):
            codes = [client.post(f"/api/integrations/{provider}/link", json={}).status_code for _ in range(11)]
            assert codes[-1] == 429, provider
    limiter.reset()
