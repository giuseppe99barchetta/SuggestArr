"""DB side of tools/upgrade_check.sh: reset | seed | verify. Connection from DB_TYPE/DB_HOST/DB_PORT/DB_USER/DB_PASSWORD/DB_NAME
(sqlite: DB_NAME is the file path). Needs the project's drivers (psycopg2, mysql-connector)."""
import os
import re
import sqlite3
import sys

t, name = os.environ["DB_TYPE"], os.environ["DB_NAME"]
args = dict(host=os.environ.get("DB_HOST", "127.0.0.1"), port=os.environ.get("DB_PORT"),
            user=os.environ.get("DB_USER"), password=os.environ.get("DB_PASSWORD"))


def conn(database=name):
    if t == "sqlite":
        return sqlite3.connect(name)
    if t == "postgres":
        import psycopg2
        c = psycopg2.connect(dbname=database, **args)
        c.autocommit = True  # DROP/CREATE DATABASE cannot run in a transaction
        return c
    import mysql.connector
    return mysql.connector.connect(database=database, autocommit=True, **args)


def run(sql, params=(), database=name):
    c = conn(database)
    try:
        cur = c.cursor()
        cur.execute(sql, params)
        rows = cur.fetchall() if cur.description else None
        c.commit()
        return rows
    finally:
        c.close()


mark = "?" if t == "sqlite" else "%s"
# Same title, different states, empty and set users: what installs without the per-title key really hold.
ROWS = [("73107", "tv", None, "rejected"), ("73107", "tv", None, "submitted"), ("73107", "tv", "", "failed"),
        ("500", "movie", "A", "rejected"), ("500", "movie", "A", "awaiting_approval"),
        ("500", "movie", "B", "already_requested"), ("600", "movie", "A", "failed"), ("600", "movie", "A", "failed"),
        ("42", "movie", "A", "queued")]


def ids():
    return sorted(r[0] for r in run("SELECT id FROM pending_requests"))


def key_columns():
    """Column tuples of every UNIQUE key on pending_requests."""
    if t == "sqlite":
        c = conn()
        keys = [tuple(r[2] for r in c.execute(f'PRAGMA index_info("{i[1]}")'))
                for i in c.execute("PRAGMA index_list(pending_requests)") if i[2] and i[3] != "pk"]
        c.close()
        return sorted(keys)
    if t == "postgres":
        rows = run("SELECT tc.constraint_name, k.column_name FROM information_schema.table_constraints tc "
                   "JOIN information_schema.key_column_usage k ON k.constraint_name=tc.constraint_name "
                   "AND k.table_name=tc.table_name WHERE tc.table_name='pending_requests' "
                   "AND tc.table_schema=current_schema() AND tc.constraint_type='UNIQUE' ORDER BY k.ordinal_position")
    else:
        rows = [(r[2], r[4]) for r in sorted(run("SHOW INDEX FROM pending_requests"), key=lambda r: (r[2], r[3]))
                if not int(r[1]) and r[2] != "PRIMARY"]
    keys = {}
    for n, col in rows:
        keys.setdefault(n, []).append(col)
    return sorted(tuple(v) for v in keys.values())


def reset():
    if t == "sqlite":
        for suffix in ("", "-wal", "-shm"):
            if os.path.exists(name + suffix):
                os.remove(name + suffix)
    elif t == "postgres":
        run(f'DROP DATABASE IF EXISTS "{name}"', database="postgres")  # the image only has "postgres"
        run(f'CREATE DATABASE "{name}"', database="postgres")
    else:
        run(f"DROP DATABASE IF EXISTS `{name}`", database=None)
        run(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4", database=None)


def seed():
    """Drop whatever unique key the release creates, then insert the dirty rows."""
    if t == "sqlite":  # no DROP CONSTRAINT: rebuild the table without the key
        c = conn()
        sql = c.execute("SELECT sql FROM sqlite_master WHERE name='pending_requests'").fetchone()[0]
        bare, dropped = re.subn(r"UNIQUE\s*\([^)]*\)", "CHECK(1)", sql)
        assert dropped == 1, sql
        c.executescript("ALTER TABLE pending_requests RENAME TO p_old;" + bare
                        + "; INSERT INTO pending_requests SELECT * FROM p_old; DROP TABLE p_old;")
        c.close()
    elif t == "postgres":
        n = run("SELECT constraint_name FROM information_schema.table_constraints WHERE table_name='pending_requests' "
                "AND constraint_type='UNIQUE'")[0][0]
        run(f'ALTER TABLE pending_requests DROP CONSTRAINT "{n}"')
    else:
        for n in {r[2] for r in run("SHOW INDEX FROM pending_requests") if not int(r[1]) and r[2] != "PRIMARY"}:
            run(f"ALTER TABLE pending_requests DROP INDEX `{n}`")
    assert key_columns() == [], key_columns()
    for row in ROWS:
        run(f"INSERT INTO pending_requests (tmdb_id, media_type, user_id, payload, status) "
            f"VALUES ({mark},{mark},{mark},'{{}}',{mark})", row)
    open(os.environ["SEED_IDS"], "w").write(" ".join(map(str, ids())))
    print(f"seeded {len(ROWS)} rows with duplicates, no unique key")


def verify():
    seeded = set(map(int, open(os.environ["SEED_IDS"]).read().split()))
    kept = set(ids())
    backup = {r[0] for r in run("SELECT id FROM pending_requests_duplicates_backup")}
    bad = []
    if key_columns() != [("tmdb_id", "media_type", "user_key")]:
        bad.append(f"unique keys {key_columns()}")
    if kept | backup != seeded or kept & backup:
        bad.append(f"rows lost or duplicated: seeded={sorted(seeded)} kept={sorted(kept)} backup={sorted(backup)}")
    if not backup:
        bad.append("backup table empty although the seed holds duplicates")
    print(f"kept {sorted(kept)} backup {sorted(backup)}")
    if bad:
        sys.exit("FAIL data: " + "; ".join(bad))


{"reset": reset, "seed": seed, "verify": verify}[sys.argv[1]]()
