"""Floppy HTTP routes: AC2 (no token in responses), AC3 (rejected token), AC4 (roles)."""
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

from api_service.blueprints.floppy.routes import floppy_bp
from api_service.services.floppy.floppy_client import FloppyAuthError, FloppyError

ENV = {"SELECTED_SERVICE": "jellyfin", "SELECTED_USERS": [{"id": "jf-1", "name": "alice"}],
       "FLOPPY_URL": "http://floppy.lan:8000"}
TOKEN = "super-secret-token"


class FakeClient:
    error = None

    def __init__(self, url, token):
        self.url, self.token = url, token

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def verify(self):
        if FakeClient.error:
            raise FakeClient.error


@pytest.fixture(autouse=True)
def reset():
    FakeClient.error = None


def make_db(link=None):
    db = MagicMock()
    db.upsert_media_user_identity.return_value = {"id": 1}
    db.get_media_user_identity.return_value = {"id": 1}
    db.get_user_media_profiles.return_value = [
        {"provider": "jellyfin", "external_user_id": "jf-1", "external_username": "alice"}]
    db.get_floppy_account_link.return_value = link
    return db


def run(db, method, path, role="admin", env=ENV, **kw):
    app = Flask(__name__)
    app.register_blueprint(floppy_bp, url_prefix="/api/floppy")

    @app.before_request
    def caller():
        g.current_user = {"id": "1", "username": "u", "role": role}

    with patch("api_service.blueprints.floppy.routes.DatabaseManager", return_value=db), \
         patch("api_service.blueprints.floppy.routes.FloppyClient", FakeClient), \
         patch("api_service.blueprints.floppy.routes.load_env_vars", return_value=env):
        return getattr(app.test_client(), method)(path, **kw)


ADMIN_PUT = "/api/floppy/media-users/jellyfin/jf-1"


def test_valid_token_is_saved_and_never_echoed():
    link = {"connected": True, "status": "connected", "last_synced_at": None, "last_error": None,
            "access_token": TOKEN, "floppy_url": "http://floppy.lan:8000"}
    db = make_db(link)
    resp = run(db, "put", ADMIN_PUT, json={"token": f" {TOKEN} "})
    assert resp.status_code == 200
    db.upsert_floppy_account_link.assert_called_once_with(1, TOKEN, "http://floppy.lan:8000")
    assert TOKEN not in resp.get_data(as_text=True)


def test_status_lists_never_contain_the_token():
    link = {"connected": True, "status": "connected", "last_synced_at": "t", "last_error": None,
            "access_token": TOKEN, "floppy_url": "http://floppy.lan:8000"}
    for path in ("/api/floppy/media-users", "/api/floppy/me"):
        resp = run(make_db(link), "get", path)
        assert resp.status_code == 200 and TOKEN not in resp.get_data(as_text=True)
        assert "connected" in resp.get_data(as_text=True)


@pytest.mark.parametrize("error,code", [(FloppyAuthError("x"), 400), (FloppyError("x"), 502)])
def test_failed_verification_saves_nothing(error, code):
    FakeClient.error = error
    db = make_db()
    assert run(db, "put", ADMIN_PUT, json={"token": TOKEN}).status_code == code
    db.upsert_floppy_account_link.assert_not_called()


def test_missing_url_and_missing_token():
    db = make_db()
    assert run(db, "put", ADMIN_PUT, json={"token": TOKEN}, env={**ENV, "FLOPPY_URL": ""}).status_code == 409
    assert run(db, "put", ADMIN_PUT, json={}).status_code == 400
    db.upsert_floppy_account_link.assert_not_called()


def test_non_admin_cannot_use_admin_routes_but_manages_own_link():
    db = make_db()
    for method, kw in (("get", {}), ("put", {"json": {"token": TOKEN}}), ("delete", {})):
        path = "/api/floppy/media-users" + ("" if method == "get" else "/jellyfin/jf-1")
        assert run(db, method, path, role="user", **kw).status_code == 403
    assert run(db, "put", "/api/floppy/me", role="user", json={"token": TOKEN}).status_code == 200
    db.upsert_media_user_identity.assert_called_with("jellyfin", "jf-1", "alice")
    assert run(db, "delete", "/api/floppy/me", role="user").status_code == 200
    db.unlink_floppy_account.assert_called_once_with(1)


def test_unknown_media_user_is_404_and_delete_unlinks():
    db = make_db()
    assert run(db, "put", "/api/floppy/media-users/jellyfin/other", json={"token": TOKEN}).status_code == 404
    assert run(db, "delete", ADMIN_PUT).status_code == 200
    db.unlink_floppy_account.assert_called_once_with(1)


def test_a_link_made_for_another_floppy_url_shows_as_needing_a_new_link():
    link = {"connected": True, "status": "connected", "last_synced_at": "t", "last_error": None,
            "access_token": TOKEN, "floppy_url": "http://old-floppy.lan:8000"}
    body = run(make_db(link), "get", "/api/floppy/me").get_json()["floppy"]
    assert body["connected"] is False and body["status"] == "needs_reauth"
    assert "URL changed" in body["last_error"]


def test_admin_link_targets_only_the_chosen_media_user():
    env = {**ENV, "SELECTED_USERS": [{"id": "jf-1", "name": "alice"}, {"id": "jf-2", "name": "bob"}]}
    db = make_db()
    db.upsert_media_user_identity.side_effect = lambda provider, ext, name=None: {"id": {"jf-1": 1, "jf-2": 2}[ext]}
    assert run(db, "put", "/api/floppy/media-users/jellyfin/jf-2", env=env, json={"token": TOKEN}).status_code == 200
    db.upsert_floppy_account_link.assert_called_once_with(2, TOKEN, "http://floppy.lan:8000")
