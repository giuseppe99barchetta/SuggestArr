"""One suggestion per title and media user (#601), on a real SQLite database."""
import sqlite3
import threading
from unittest.mock import patch

import pytest

from api_service.db import database_manager as dm_mod
from api_service.db.components import request_queue_mixin
from api_service.db.database_manager import DatabaseManager


def _open(path):
    with (
        patch.object(dm_mod, "DB_PATH", str(path)),
        patch("api_service.db.database_manager.load_env_vars", return_value={"DB_TYPE": "sqlite"}),
    ):
        DatabaseManager._instance = None
        return DatabaseManager()


@pytest.fixture
def db(tmp_path):
    """A fresh SQLite DatabaseManager on a temp file, with the real schema."""
    with patch.object(dm_mod, "DB_PATH", str(tmp_path / "per_user.db")):
        yield _open(tmp_path / "per_user.db")
    DatabaseManager._instance = None


@pytest.fixture
def mode():
    """Set REQUEST_VISIBILITY for the queue: ``mode.set('own')``."""
    env = {"REQUEST_VISIBILITY": "own"}
    with patch.object(request_queue_mixin, "load_env_vars", side_effect=lambda: dict(env)):
        yield env


def _enqueue(db, tmdb_id, user_id, status="awaiting_approval"):
    return db.enqueue_request(tmdb_id, "movie", user_id, {}, status=status, job_id=None)


def _rows(db, tmdb_id="1"):
    with db.get_connection() as conn:
        return {row[0]: row[1] for row in conn.execute(
            "SELECT COALESCE(user_id, ''), status FROM pending_requests WHERE tmdb_id=? ORDER BY id", (tmdb_id,))}


def _id(db, user_id, tmdb_id="1"):
    with db.get_connection() as conn:
        return conn.execute("SELECT id FROM pending_requests WHERE tmdb_id=? AND COALESCE(user_id,'')=?",
                            (tmdb_id, user_id or '')).fetchone()[0]


def test_a_rejection_blocks_only_that_user(db, mode):  # AC8
    assert _enqueue(db, "1", "A")
    db.decide_suggestions([_id(db, "A")], None, 1, False)
    assert _enqueue(db, "1", "B")
    assert not _enqueue(db, "1", "A")
    assert _rows(db) == {"A": "rejected", "B": "awaiting_approval"}


def test_a_title_awaiting_for_one_user_is_suggested_to_another(db, mode):  # AC9
    assert _enqueue(db, "1", "A")
    assert _enqueue(db, "1", "B")
    assert _rows(db) == {"A": "awaiting_approval", "B": "awaiting_approval"}


def test_approval_closes_the_other_users_suggestion_and_queues_one_delivery(db, mode):  # AC10
    _enqueue(db, "1", "A")
    _enqueue(db, "1", "B")
    assert db.decide_suggestions([_id(db, "B")], None, 5, True) == 1
    assert _rows(db) == {"A": "already_requested", "B": "queued"}
    with db.get_connection() as conn:
        assert tuple(conn.execute("SELECT decided_by, last_error FROM pending_requests WHERE user_id='A'").fetchone()) == \
            (5, "Requested for another user")
    assert [row["id"] for row in db.get_due_requests()] == [_id(db, "B")]


def test_bulk_approval_of_one_title_queues_the_first_row_only(db, mode):  # AC11
    _enqueue(db, "1", "A")
    _enqueue(db, "1", "B")
    assert db.decide_suggestions([_id(db, "B"), _id(db, "A")], None, 5, True) == 1
    assert _rows(db) == {"A": "queued", "B": "already_requested"}


@pytest.mark.parametrize("status", ["queued", "submitting", "submitted", "failed"])
def test_a_title_being_delivered_is_not_suggested_again(db, mode, status):  # AC12
    _enqueue(db, "1", "A", status="queued")
    with db.get_connection() as conn:
        conn.execute("UPDATE pending_requests SET status=?", (status,))
        conn.commit()
    assert not _enqueue(db, "1", "B")


def test_direct_delivery_closes_suggestions_awaiting_for_others(db, mode):
    _enqueue(db, "1", "A")
    assert _enqueue(db, "1", "B", status="queued")
    assert _rows(db) == {"A": "already_requested", "B": "queued"}


def test_auto_rejection_does_not_block_other_users(db, mode):  # AC13
    _enqueue(db, "1", "A")
    with db.get_connection() as conn:
        conn.execute("UPDATE pending_requests SET created_at=datetime('now','-10 days')")
        conn.commit()
    assert db.expire_pending_approvals(3) == 1
    assert _enqueue(db, "1", "B")


def test_admin_blacklist_rejects_the_others_and_a_user_blacklist_does_not(db, mode):  # AC14
    for title in ("1", "2"):
        for user in ("A", "B"):
            _enqueue(db, title, user)
    db.decide_suggestions([_id(db, "A", "1")], None, 9, False, blacklist=True, is_admin=False)
    assert _rows(db, "1") == {"A": "rejected", "B": "awaiting_approval"}
    db.decide_suggestions([_id(db, "A", "2")], None, 1, False, blacklist=True, is_admin=True)
    assert _rows(db, "2") == {"A": "rejected", "B": "rejected"}
    for title in ("1", "2"):
        assert not _enqueue(db, title, "C")


def test_request_again_closes_the_other_users_suggestions(db, mode):  # AC15
    _enqueue(db, "1", "A")
    db.decide_suggestions([_id(db, "A")], None, 1, False)
    _enqueue(db, "1", "B")
    assert db.request_rejected([_id(db, "A")], None) == 1
    assert _rows(db) == {"A": "queued", "B": "already_requested"}


def test_request_again_never_queues_a_title_already_delivered(db, mode):
    _enqueue(db, "1", "A")
    db.decide_suggestions([_id(db, "A")], None, 1, False)
    _enqueue(db, "1", "B")
    db.decide_suggestions([_id(db, "B")], None, 1, True)
    assert db.request_rejected([_id(db, "A")], None) == 0
    assert _rows(db) == {"A": "rejected", "B": "queued"}


def test_request_again_of_two_rejected_rows_of_one_title_queues_one(db, mode):
    _enqueue(db, "1", "A")
    _enqueue(db, "1", "B")
    db.decide_suggestions([_id(db, "A"), _id(db, "B")], None, 1, False)
    assert db.request_rejected([_id(db, "B"), _id(db, "A")], None) == 1
    assert _rows(db) == {"A": "queued", "B": "rejected"}


def test_approval_of_a_title_already_delivered_closes_the_row(db, mode):
    _enqueue(db, "1", "A")
    _enqueue(db, "1", "B")
    with db.get_connection() as conn:  # e.g. left over from before the migration
        conn.execute("UPDATE pending_requests SET status='failed' WHERE user_id='B'")
        conn.commit()
    assert db.decide_suggestions([_id(db, "A")], None, 5, True) == 0
    assert _rows(db) == {"A": "already_requested", "B": "failed"}


def test_concurrent_requests_again_of_one_title_queue_one(db, mode):
    """Two users request their rejected rows again at once: only one delivery may result."""
    _enqueue(db, "1", "A")
    _enqueue(db, "1", "B")
    db.decide_suggestions([_id(db, "A"), _id(db, "B")], None, 1, False)
    barrier = threading.Barrier(2, timeout=1)
    pick = db._first_undelivered_per_title

    def pick_then_wait(*args):
        result = pick(*args)
        try:
            barrier.wait()  # with the title lock the other caller never gets here in time
        except threading.BrokenBarrierError:
            pass
        return result

    results = []
    with patch.object(db, "_first_undelivered_per_title", side_effect=pick_then_wait):
        threads = [threading.Thread(target=lambda u=u: results.append(db.request_rejected([_id(db, u)], None)))
                   for u in "AB"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert sorted(results) == [0, 1]
    assert sorted(_rows(db).values()) == ["queued", "rejected"]


def test_visibility_all_keeps_one_row_per_title(db, mode):  # AC16
    mode["REQUEST_VISIBILITY"] = "all"
    assert _enqueue(db, "1", "A")
    db.decide_suggestions([_id(db, "A")], None, 1, False)
    assert not _enqueue(db, "1", "B")
    assert _rows(db) == {"A": "rejected"}


@pytest.mark.parametrize("visibility", ["all", "own", "own_all"])
def test_rows_without_a_media_user_stay_one_per_title(db, mode, visibility):  # AC17
    mode["REQUEST_VISIBILITY"] = visibility
    assert _enqueue(db, "1", None)
    assert not _enqueue(db, "1", None)
    assert _enqueue(db, "2", "A")
    assert not _enqueue(db, "2", None)


def test_list_sorts_already_requested_after_rejected(db, mode):
    _enqueue(db, "1", "A")
    _enqueue(db, "1", "B")
    _enqueue(db, "2", "C")
    db.decide_suggestions([_id(db, "C", "2")], None, 1, False)
    db.decide_suggestions([_id(db, "B")], None, 1, True)
    items, total = db.list_suggestions(status="already_requested")
    assert (total, items[0]["id"]) == (1, _id(db, "A"))


def test_concurrent_enqueues_of_one_title_leave_one_row(db, mode):
    """Both callers pass the title check before either inserts; only one row may land."""
    mode["REQUEST_VISIBILITY"] = "all"
    barrier = threading.Barrier(2, timeout=1)
    check = db._title_taken_locked

    def check_then_wait(*args):
        result = check(*args)
        try:
            barrier.wait()  # with the title lock the other caller never gets here in time
        except threading.BrokenBarrierError:
            pass
        return result

    results = []
    with patch.object(db, "_title_taken_locked", side_effect=check_then_wait):
        threads = [threading.Thread(target=lambda u=u: results.append(_enqueue(db, "1", u))) for u in "AB"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    assert sorted(results) == [False, True]
    assert len(_rows(db)) == 1


OLD_PENDING = """
    CREATE TABLE pending_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT, tmdb_id TEXT NOT NULL, media_type TEXT NOT NULL,
        user_id TEXT, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'queued',
        retry_count INTEGER DEFAULT 0, last_attempt_at TIMESTAMP, next_attempt_at TIMESTAMP,
        job_id INTEGER, execution_id INTEGER, owner_id INTEGER, decided_at TIMESTAMP, decided_by INTEGER,
        last_error TEXT, created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP, seer_request_id INTEGER,
        seer_created_at TIMESTAMP NULL, seer_instance TEXT, unavailable_since TIMESTAMP NULL,
        UNIQUE(tmdb_id, media_type)
    );
    CREATE INDEX idx_pending_requests_execution ON pending_requests (execution_id);
    INSERT INTO pending_requests (tmdb_id, media_type, user_id, payload, status, execution_id)
        VALUES ('1', 'movie', 'A', '{"_user_id": "A"}', 'awaiting_approval', 3),
               ('2', 'tv', NULL, '{}', 'submitted', 4),
               ('3', 'movie', 'B', '{}', 'rejected', NULL),
               ('4', 'movie', 'B', '{}', 'queued', NULL);
    DELETE FROM pending_requests WHERE tmdb_id = '4';
"""


def _snapshot(path):
    conn = sqlite3.connect(path)
    try:
        return {
            "rows": conn.execute("SELECT id, tmdb_id, media_type, user_id, payload, status, execution_id, "
                                 "user_key FROM pending_requests ORDER BY id").fetchall(),
            "seq": conn.execute("SELECT seq FROM sqlite_sequence WHERE name='pending_requests'").fetchall(),
            "indexes": sorted(row[1] for row in conn.execute("PRAGMA index_list(pending_requests)")),
            "sql": conn.execute("SELECT sql FROM sqlite_master WHERE name='pending_requests'").fetchone()[0],
        }
    finally:
        conn.close()


@pytest.mark.parametrize("half_migrated", [False, True])
def test_sqlite_migration_keeps_ids_sequence_and_indexes(tmp_path, half_migrated):  # AC18
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(OLD_PENDING)
    if half_migrated:  # the column exists but holds no values and the old key is still there
        conn.execute("ALTER TABLE pending_requests ADD COLUMN user_key TEXT NOT NULL DEFAULT ''")
    conn.commit()
    conn.close()

    with patch.object(dm_mod, "DB_PATH", str(path)):
        _open(path)
        first = _snapshot(path)
        assert first["rows"] == [
            (1, "1", "movie", "A", '{"_user_id": "A"}', "awaiting_approval", 3, "A"),
            (2, "2", "tv", None, "{}", "submitted", 4, ""),
            (3, "3", "movie", "B", "{}", "rejected", None, "B"),
        ]
        assert first["seq"] == [(4,)]
        assert "idx_pending_requests_execution" in first["indexes"]
        assert "AUTOINCREMENT" in first["sql"] and "UNIQUE(tmdb_id, media_type, user_key)" in first["sql"]

        db = _open(path)  # second start: nothing to do
        assert _snapshot(path) == first
        assert db.enqueue_request("9", "movie", "A", {}) is True
        assert _id(db, "A", "9") == 5  # the deleted id 4 is never reused
    DatabaseManager._instance = None


def test_fresh_schema_already_has_the_per_user_key(db):
    with db.get_connection() as conn:
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='pending_requests'").fetchone()[0]
    assert "UNIQUE(tmdb_id, media_type, user_key)" in sql


class ScriptedCursor:
    """Returns canned rows for each SELECT/SHOW, in order, and records every statement."""

    def __init__(self, results, rowcount=0):
        self.results, self.statements, self.rowcount = list(results), [], rowcount

    def execute(self, query, params=()):
        self.statements.append(" ".join(query.split()))
        self.rows = self.results.pop(0) if query.lstrip().upper().startswith(("SELECT", "SHOW")) else []

    def fetchall(self):
        return self.rows


def _migrate(db_type, results, rowcount=0):
    from unittest.mock import MagicMock
    from api_service.db.components.schema_manager import SchemaManager

    cursor, conn = ScriptedCursor(results, rowcount), MagicMock()
    conn.cursor.return_value = cursor
    database = MagicMock(db_type=db_type)
    database.get_connection.return_value.__enter__.return_value = conn
    try:
        SchemaManager(database)._migrate_pending_user_key()
    finally:
        _migrate.statements = cursor.statements
    return cursor.statements, conn


def _show_index(*keys):
    """SHOW INDEX rows: (Table, Non_unique, Key_name, Seq_in_index, Column_name)."""
    return [("pending_requests", 0, name, seq, column) for name, columns in keys
            for seq, column in enumerate(columns, 1)]


def _merge_select(same):
    from api_service.db.components.schema_manager import SchemaManager
    rp, rq = SchemaManager._PENDING_KEEP_RANK.format("p"), SchemaManager._PENDING_KEEP_RANK.format("q")
    return (f"SELECT p.id FROM pending_requests p WHERE EXISTS (SELECT 1 FROM pending_requests q WHERE {same} "
            f"AND ({rq} < {rp} OR ({rq} = {rp} AND q.id < p.id)))")


PG_MERGE = _merge_select("q.tmdb_id = p.tmdb_id AND q.media_type = p.media_type AND q.user_key = p.user_key")
# MySQL compares with the key's prefixes and the column collation, as the UNIQUE key will.
MY_MERGE = _merge_select("LEFT(q.tmdb_id, 191) = LEFT(p.tmdb_id, 191) AND LEFT(q.media_type, 64) = "
                         "LEFT(p.media_type, 64) AND q.user_key = p.user_key")
PG_OLD_KEY = [("pending_requests_tmdb_id_media_type_key", "tmdb_id"),
              ("pending_requests_tmdb_id_media_type_key", "media_type")]


@pytest.mark.parametrize(("db_type", "columns", "keys", "expected"), [
    ("postgres", [("id",), ("user_id",)], PG_OLD_KEY,
     ["ALTER TABLE pending_requests ADD COLUMN user_key TEXT NOT NULL DEFAULT ''",
      "UPDATE pending_requests SET user_key=COALESCE(user_id, '')", PG_MERGE,
      'ALTER TABLE pending_requests DROP CONSTRAINT "pending_requests_tmdb_id_media_type_key"',
      "ALTER TABLE pending_requests ADD CONSTRAINT uniq_pending_identity UNIQUE (tmdb_id, media_type, user_key)"]),
    ("mysql", [("id",), ("user_id",)], _show_index(("uniq_pending_tmdb_media_type", ("tmdb_id", "media_type"))),
     ["ALTER TABLE pending_requests ADD COLUMN user_key VARCHAR(191) NOT NULL DEFAULT ''",
      "UPDATE pending_requests SET user_key=COALESCE(user_id, '')", MY_MERGE,
      "ALTER TABLE pending_requests DROP INDEX `uniq_pending_tmdb_media_type`, "
      "ADD UNIQUE KEY uniq_pending_identity (tmdb_id(191), media_type(64), user_key)"]),
    # Legacy tables without any per-title key: user_key is still backfilled (it was not, so every
    # row kept user_key '' and the new key failed on two users' rows of one title).
    ("postgres", [("id",), ("user_id",)], [],
     ["ALTER TABLE pending_requests ADD COLUMN user_key TEXT NOT NULL DEFAULT ''",
      "UPDATE pending_requests SET user_key=COALESCE(user_id, '')", PG_MERGE,
      "ALTER TABLE pending_requests ADD CONSTRAINT uniq_pending_identity UNIQUE (tmdb_id, media_type, user_key)"]),
    ("mysql", [("id",), ("user_key",)], [],  # stopped before the backfill: user_key is all ''
     ["UPDATE pending_requests SET user_key=COALESCE(user_id, '')", MY_MERGE,
      "ALTER TABLE pending_requests ADD UNIQUE KEY uniq_pending_identity (tmdb_id(191), media_type(64), user_key)"]),
    # Stopped after the new key was added: only the old key is left to drop.
    ("mysql", [("id",), ("user_key",)], _show_index(("uniq_pending_tmdb_media_type", ("tmdb_id", "media_type")),
                                                    ("uniq_pending_identity", ("tmdb_id", "media_type", "user_key"))),
     ["ALTER TABLE pending_requests DROP INDEX `uniq_pending_tmdb_media_type`"]),
    ("postgres", [("user_key",)], [("uniq_pending_identity", c) for c in ("tmdb_id", "media_type", "user_key")], []),
    ("mysql", [("user_key",)], _show_index(("uniq_pending_identity", ("tmdb_id", "media_type", "user_key"))), []),
])
def test_server_migration_statements(db_type, columns, keys, expected):  # AC19
    statements, conn = _migrate(db_type, [columns, keys, []])
    assert statements[2:] == expected
    assert conn.commit.called == bool(expected)


MY_BACKUP_COLUMNS = ("SELECT column_name FROM information_schema.columns WHERE table_name = %s "
                     "AND table_schema = DATABASE()")


def test_mysql_duplicates_are_backed_up_before_the_key_swap():
    statements, conn = _migrate("mysql", [[("id",), ("user_key",)], [], [(7,), (9,)],
                                          [("id",), ("status",)], []], rowcount=2)
    assert statements[2:] == [
        "UPDATE pending_requests SET user_key=COALESCE(user_id, '')", MY_MERGE,
        MY_BACKUP_COLUMNS, MY_BACKUP_COLUMNS,
        "CREATE TABLE IF NOT EXISTS pending_requests_duplicates_backup AS SELECT pending_requests.*, "
        "CURRENT_TIMESTAMP AS backed_up_at FROM pending_requests WHERE 1 = 0",
        "INSERT INTO pending_requests_duplicates_backup (id, status, backed_up_at) "
        "SELECT id, status, CURRENT_TIMESTAMP FROM pending_requests WHERE id IN (%s, %s)",
        "DELETE FROM pending_requests WHERE id IN (%s, %s)",
        "ALTER TABLE pending_requests ADD UNIQUE KEY uniq_pending_identity (tmdb_id(191), media_type(64), user_key)",
    ]
    # Backfill, then backup + delete together, both committed before the (auto-committing) ALTER.
    assert conn.commit.call_count >= 3


def test_nothing_is_deleted_when_the_backup_misses_rows():
    from api_service.exceptions.database_exceptions import DatabaseError

    with pytest.raises(DatabaseError, match="copied 1 of 2 duplicate rows"):
        _migrate("mysql", [[("id",), ("user_key",)], [], [(7,), (9,)], [("id",), ("status",)], []], rowcount=1)
    assert not [s for s in _migrate.statements if s.startswith(("DELETE", "ALTER"))]


def test_no_window_functions_for_mysql_5_7():
    _migrate("mysql", [[("id",), ("user_id",)], [], [(7,), (9,)], [("id",)], []], rowcount=2)
    assert not [s for s in _migrate.statements if " OVER " in s.upper()]


LEGACY_DUPLICATES = OLD_PENDING.replace("UNIQUE(tmdb_id, media_type)", "CHECK(1)").replace(
    "('4', 'movie', 'B', '{}', 'queued', NULL);",
    """('4', 'movie', 'B', '{}', 'queued', NULL),
               ('73107', 'tv', NULL, '{}', 'rejected', NULL),
               ('73107', 'tv', NULL, '{}', 'submitted', NULL),
               ('73107', 'tv', NULL, '{}', 'failed', NULL),
               ('5', 'movie', 'A', '{}', 'rejected', NULL),
               ('5', 'movie', 'A', '{}', 'awaiting_approval', NULL),
               ('5', 'movie', 'A', '{}', 'failed', NULL),
               ('5', 'movie', 'B', '{}', 'rejected', NULL),
               ('6', 'movie', 'A', '{}', 'failed', NULL),
               ('6', 'movie', 'A', '{}', 'failed', NULL);""")


@pytest.mark.parametrize("state", ["no_key", "column_not_backfilled", "column_backfilled"])
def test_sqlite_migration_merges_legacy_duplicates(tmp_path, caplog, state):
    """A legacy table without the per-title key, possibly left halfway, still migrates."""
    path = tmp_path / "dupes.db"
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_DUPLICATES)
    if state != "no_key":
        conn.execute("ALTER TABLE pending_requests ADD COLUMN user_key TEXT NOT NULL DEFAULT ''")
    if state == "column_backfilled":
        conn.execute("UPDATE pending_requests SET user_key=COALESCE(user_id, '')")
    conn.commit()
    conn.close()

    with patch.object(dm_mod, "DB_PATH", str(path)):
        _open(path)
        conn = sqlite3.connect(path)
        kept = conn.execute("SELECT id, status, user_key FROM pending_requests WHERE id > 4 ORDER BY id").fetchall()
        backup = conn.execute("SELECT id, tmdb_id, status, backed_up_at IS NOT NULL "
                              "FROM pending_requests_duplicates_backup ORDER BY id").fetchall()
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='pending_requests'").fetchone()[0]
        conn.close()
        # Delivery beats awaiting approval beats failed beats rejected; on a tie the oldest row stays.
        assert kept == [(6, "submitted", ""), (9, "awaiting_approval", "A"), (11, "rejected", "B"),
                        (12, "failed", "A")]
        assert backup == [(5, "73107", "rejected", 1), (7, "73107", "failed", 1), (8, "5", "rejected", 1),
                          (10, "5", "failed", 1), (13, "6", "failed", 1)]
        assert "UNIQUE(tmdb_id, media_type, user_key)" in sql
        assert "moved the others to pending_requests_duplicates_backup" in caplog.text

        _open(path)  # second start: nothing left to do, the backup is not duplicated
        conn = sqlite3.connect(path)
        assert conn.execute("SELECT COUNT(*) FROM pending_requests_duplicates_backup").fetchone() == (5,)
        conn.close()
    DatabaseManager._instance = None


def test_a_failed_pending_migration_does_not_stop_startup(tmp_path, caplog):
    """The app, and the job scheduler that needs DatabaseManager, still start; the error is logged."""
    from api_service.db.components.schema_manager import SchemaManager
    from api_service.exceptions.database_exceptions import DatabaseError

    failing = DatabaseError(error="pending_requests user key migration failed: boom", db_type="sqlite")
    with patch.object(dm_mod, "DB_PATH", str(tmp_path / "f.db")), \
            patch.object(SchemaManager, "_migrate_pending_user_key", side_effect=failing), \
            patch.object(SchemaManager, "_create_submission_locks_table") as last_step:
        db = _open(tmp_path / "f.db")
    DatabaseManager._instance = None
    assert db._initialized and last_step.called  # the later migrations ran too
    assert "pending_requests was NOT migrated" in caplog.text and "boom" in caplog.text


def _legacy_db(path, rows):
    """A pre-#601 SQLite table without the per-title key, holding ``rows`` (tmdb_id, user_id, status)."""
    conn = sqlite3.connect(path)
    conn.executescript(OLD_PENDING.replace("UNIQUE(tmdb_id, media_type)", "CHECK(1)"))
    conn.executemany("INSERT INTO pending_requests (tmdb_id, media_type, user_id, payload, status) "
                     "VALUES (?, 'movie', ?, '{}', ?)", rows)
    conn.commit()
    conn.close()


RANKED = ["submitted", "submitting", "queued", "awaiting_approval", "failed", "rejected", "already_requested"]


@pytest.mark.parametrize(("better", "worse"), [(RANKED[i], RANKED[j]) for i in range(len(RANKED))
                                               for j in range(i + 1, len(RANKED))])
def test_the_most_advanced_duplicate_survives(tmp_path, better, worse):
    """The worse row is older, so only the status ranking can keep the better one."""
    path = tmp_path / "rank.db"
    _legacy_db(path, [("50", "A", worse), ("50", "A", better)])
    with patch.object(dm_mod, "DB_PATH", str(path)):
        _open(path)
    DatabaseManager._instance = None
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT status FROM pending_requests WHERE tmdb_id='50'").fetchall() == [(better,)]
    assert conn.execute("SELECT status FROM pending_requests_duplicates_backup").fetchall() == [(worse,)]
    conn.close()


def test_a_backup_table_with_other_columns_is_not_reused(tmp_path):
    path = tmp_path / "old_backup.db"
    _legacy_db(path, [("50", "A", "failed"), ("50", "A", "queued")])
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE pending_requests_duplicates_backup (id INTEGER, status TEXT, backed_up_at TEXT)")
    conn.execute("INSERT INTO pending_requests_duplicates_backup VALUES (99, 'rejected', '2026-01-01')")
    conn.commit()
    conn.close()
    with patch.object(dm_mod, "DB_PATH", str(path)):
        _open(path)
    DatabaseManager._instance = None
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT * FROM pending_requests_duplicates_backup").fetchall() == [
        (99, "rejected", "2026-01-01")]
    assert conn.execute("SELECT id, tmdb_id, user_id, payload, status FROM pending_requests_duplicates_backup_2"
                        ).fetchall() == [(5, "50", "A", "{}", "failed")]
    conn.close()
