"""Tests for the account-id mapping applied when a user links Plex.

The boot-time repair in test_plex_account_resolver covers profiles created
before the mapping existed. This covers the other entry point: the OAuth poll,
which maps the id at the moment the profile is written.
"""
import logging
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

logging.disable(logging.CRITICAL)

from api_service.blueprints.users.routes import _reconcile_plex_account_id

OWNER_ID = "14621895"


@pytest.fixture
def app_context():
    app = Flask(__name__)
    with app.test_request_context():
        g.current_user = {"id": "7", "username": "wire", "role": "admin"}
        yield


def make_db(plex_profiles=()):
    db = MagicMock()
    db.get_media_profiles_by_provider.return_value = list(plex_profiles)
    db.move_media_user_identity.return_value = True
    return db


@patch("api_service.blueprints.users.routes.get_plex_owner_account_id", return_value=OWNER_ID)
def test_the_owners_plex_tv_id_is_mapped_to_the_server_id(_owner, app_context):
    db = make_db()
    assert _reconcile_plex_account_id(db, "14621895") == "1"
    # The caller's profile moves in the same transaction as the identity.
    db.move_media_user_identity.assert_called_once_with("plex", "14621895", "1", user_id=7)


@patch("api_service.blueprints.users.routes.get_plex_owner_account_id", return_value=OWNER_ID)
def test_any_other_account_keeps_its_plex_tv_id(_owner, app_context):
    db = make_db()
    assert _reconcile_plex_account_id(db, "3502706") == "3502706"
    db.move_media_user_identity.assert_not_called()


@patch("api_service.blueprints.users.routes.get_plex_owner_account_id", return_value=None)
def test_an_unknown_owner_falls_back_to_the_plex_tv_id(_owner, app_context):
    db = make_db()
    assert _reconcile_plex_account_id(db, "14621895") == "14621895"


@patch("api_service.blueprints.users.routes.get_plex_owner_account_id", return_value=OWNER_ID)
def test_an_id_another_account_already_holds_is_refused(_owner, app_context):
    """The server id may already be held by a link saved earlier.

    Handing this caller an id another SuggestArr account is linked to would
    merge two people's requests and watch history. The unmapped id resolves to
    nothing, which is the safer outcome.
    """
    db = make_db([{"user_id": 3, "external_user_id": "1", "external_username": "Wirewraith"}])

    assert _reconcile_plex_account_id(db, "14621895") == "14621895"
    db.move_media_user_identity.assert_not_called()


@patch("api_service.blueprints.users.routes.get_plex_owner_account_id", return_value=OWNER_ID)
def test_a_destination_with_linked_data_keeps_the_plex_tv_id(_owner, app_context):
    """Existing identities may own links even when no media profile claims them."""
    db = make_db()
    db.move_media_user_identity.return_value = False

    assert _reconcile_plex_account_id(db, "14621895") == "14621895"


@patch("api_service.blueprints.users.routes.get_plex_owner_account_id", return_value=OWNER_ID)
def test_a_retried_oauth_link_after_a_failed_profile_write_is_repaired(_owner, app_context, tmp_path):
    """The identity moved, then the profile write failed; linking again must finish the job."""
    import api_service.db.database_manager as dm_mod
    from api_service.db.database_manager import DatabaseManager

    with patch.object(dm_mod, "DB_PATH", str(tmp_path / "plex.db")), \
         patch("api_service.db.database_manager.load_env_vars", return_value={"DB_TYPE": "sqlite"}):
        DatabaseManager._instance = None
        db = DatabaseManager()
        try:
            uid = db.create_auth_user("wire", "dummy_hash", role="admin")
            g.current_user = {"id": str(uid), "username": "wire", "role": "admin"}
            db.create_user_media_profile(uid, "plex", "14621895", "Wirewraith", access_token="tok")
            identity = db.upsert_media_user_identity("plex", "14621895", "Wirewraith")
            db.upsert_simkl_account_link(identity["id"], "s1", "wire_simkl", status="connected")

            # First attempt: the move succeeds, the later full profile write fails.
            assert _reconcile_plex_account_id(db, "14621895") == "1"
            assert db.get_user_media_profiles(uid)[0]["external_user_id"] == "1"

            # Retry: nothing left to move, the server id is still returned.
            assert _reconcile_plex_account_id(db, "14621895") == "1"
            moved = db.get_media_user_identity("plex", "1")
            assert moved["id"] == identity["id"]
            assert db.get_simkl_account_link(moved["id"])["connected"]
        finally:
            DatabaseManager._instance = None
