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


