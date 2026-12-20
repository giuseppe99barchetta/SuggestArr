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

    db.upsert_floppy_account_link(ident, "tok-1", "http://a")
    link = db.get_floppy_account_link(ident)
    assert link["floppy_url"] == "http://a" and link["access_token"] == "tok-1" and link["connected"] and link["last_synced_at"] is None

    db.mark_floppy_account_link(ident, "needs_reauth", "rejected")
    assert db.get_floppy_account_link(ident)["status"] == "needs_reauth"

    # Re-linking replaces the token and clears the failure.
    db.upsert_floppy_account_link(ident, "tok-2", "http://b")
    link = db.get_floppy_account_link(ident)
    assert (link["access_token"], link["floppy_url"], link["status"], link["last_error"]) == ("tok-2", "http://b", "connected", None)

    db.mark_floppy_account_link(ident, "connected", None, synced=True)
    assert db.get_floppy_account_link(ident)["last_synced_at"] is not None
    assert len(db.get_all_floppy_account_link_statuses()) == 1

    assert db.unlink_floppy_account(ident) is True
    assert db.get_floppy_account_link(ident) is None
    assert db.unlink_floppy_account(ident) is False


def test_migration_adds_floppy_url_to_an_older_table_and_is_idempotent(db):
    with db.get_connection() as conn:
        cur = conn.cursor()
        cur.execute("DROP TABLE floppy_account_links")
        cur.execute("CREATE TABLE floppy_account_links (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "media_user_identity_id INTEGER NOT NULL UNIQUE, access_token TEXT NOT NULL, "
                    "status TEXT NOT NULL DEFAULT 'connected', last_synced_at TIMESTAMP, last_error TEXT, "
                    "created_at TIMESTAMP, updated_at TIMESTAMP)")
        cur.execute("INSERT INTO floppy_account_links (media_user_identity_id, access_token) VALUES (1, 'old')")
        conn.commit()
    from api_service.db.components.schema_manager import SchemaManager
    manager = SchemaManager.__new__(SchemaManager)
    manager.db_type, manager.get_connection = "sqlite", db.get_connection
    manager._migrate_floppy_links()
    manager._migrate_floppy_links()
    # Pre-existing links have no URL, so they can never be used until linked again.
    assert db.get_floppy_account_link(1)["floppy_url"] is None
