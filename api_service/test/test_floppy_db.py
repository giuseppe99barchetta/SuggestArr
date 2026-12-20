"""Floppy link storage against a real SQLite schema."""
from unittest.mock import patch

import pytest

import api_service.db.database_manager as dm_mod
from api_service.db.database_manager import DatabaseManager


@pytest.fixture
def db(tmp_path):
    with patch.object(dm_mod, "DB_PATH", str(tmp_path / "floppy.db")), \
         patch("api_service.db.database_manager.load_env_vars", return_value={"DB_TYPE": "sqlite"}):
        DatabaseManager._instance = None
        yield DatabaseManager()
        DatabaseManager._instance = None


def test_upsert_get_mark_unlink(db):
    ident = db.upsert_media_user_identity("plex", "u1", "Wire")["id"]
    assert db.get_floppy_account_link(ident) is None

    db.upsert_floppy_account_link(ident, "tok-1")
    link = db.get_floppy_account_link(ident)
    assert link["access_token"] == "tok-1" and link["connected"] and link["last_synced_at"] is None

    db.mark_floppy_account_link(ident, "needs_reauth", "rejected")
    assert db.get_floppy_account_link(ident)["status"] == "needs_reauth"

    # Re-linking replaces the token and clears the failure.
    db.upsert_floppy_account_link(ident, "tok-2")
    link = db.get_floppy_account_link(ident)
    assert (link["access_token"], link["status"], link["last_error"]) == ("tok-2", "connected", None)

    db.mark_floppy_account_link(ident, "connected", None, synced=True)
    assert db.get_floppy_account_link(ident)["last_synced_at"] is not None
    assert len(db.get_all_floppy_account_link_statuses()) == 1

    assert db.unlink_floppy_account(ident) is True
    assert db.get_floppy_account_link(ident) is None
    assert db.unlink_floppy_account(ident) is False
