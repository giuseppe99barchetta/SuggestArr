import itertools
import json
import re

from api_service.exceptions.database_exceptions import DatabaseError

# Columns that hold free text or JSON and must not be cut by the generic TEXT -> VARCHAR(512) mapping MySQL
# needs for indexable columns. MySQL rejects a longer value in strict mode and silently truncates it
# (INSERT IGNORE) otherwise. A test lists every column that stays VARCHAR(512), so a new long column is noticed.
MYSQL_LONG_TEXT_COLUMNS = {
    'ai_search_feedback': ('rationale',),
    'ai_search_history': ('query',),
    'ai_search_requests': ('rationale',),
    'cleanup_settings': ('last_run_summary',),
    'discover_jobs': ('user_ids', 'request_profiles', 'filters', 'schedule_value'),
    'integrations': ('config_json',),
    'job_execution_history': ('error_message',),
    'list_import_runs': ('config_json', 'last_error'),
    'media_availability': ('url',),
    'pending_requests': ('payload', 'last_error'),
    'requests': ('rationale',),
    'simkl_account_links': ('activities_json', 'last_error'),
    'floppy_account_links': ('access_token', 'last_error'),
    'trakt_account_links': ('last_error',),
    'suggestion_feedback': ('reason_text',),
    'simkl_oauth_tokens': ('access_token', 'refresh_token'),
    'trakt_oauth_tokens': ('access_token', 'refresh_token'),
    'user_media_profiles': ('access_token',),
}


class SchemaManager:
    def __init__(self, database):
        self._database = database

    def __getattr__(self, name):
        return getattr(self._database, name)
    def initialize_db(self):
        """Initialize the database and create tables if they don't exist."""
        self.logger.debug(f"Initializing {self.db_type} database with connection pooling")
        
        queries = {
            # auth_users MUST come before refresh_tokens (foreign key dependency).
            'auth_users': """
                CREATE TABLE IF NOT EXISTS auth_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'user',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_login TIMESTAMP,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    can_manage_ai INTEGER DEFAULT 0,
                    visible_tabs TEXT DEFAULT 'requests,jobs,profile'
                    , seer_user_id INTEGER
                    , language TEXT
                )
            """,
            'refresh_tokens': """
                CREATE TABLE IF NOT EXISTS refresh_tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    token_hash TEXT UNIQUE NOT NULL,
                    expires_at TIMESTAMP NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE
                )
            """,
            'user_media_profiles': """
                CREATE TABLE IF NOT EXISTS user_media_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    provider TEXT NOT NULL,
                    external_user_id TEXT NOT NULL,
                    external_username TEXT NOT NULL,
                    access_token TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    verified INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE,
                    UNIQUE (user_id, provider)
                )
            """,
            'users': """
                CREATE TABLE IF NOT EXISTS users (
                    user_id TEXT PRIMARY KEY,
                    user_name TEXT
                )
            """,
            'requests': """
                CREATE TABLE IF NOT EXISTS requests (
                    tmdb_request_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    tmdb_source_id TEXT,
                    source_origin TEXT,
                    requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    requested_by TEXT,
                    user_id TEXT,
                    rationale TEXT,
                    PRIMARY KEY (media_type, tmdb_request_id),
                    UNIQUE(media_type, tmdb_request_id, tmdb_source_id),
                    FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE
                )
            """,
            'metadata': """
                CREATE TABLE IF NOT EXISTS metadata (
                    media_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    title TEXT,
                    overview TEXT,
                    release_date TEXT,
                    poster_path TEXT,
                    rating REAL,
                    votes INTEGER,
                    origin_country TEXT,
                    genre_ids TEXT,
                    logo_path TEXT,
                    backdrop_path TEXT,
                    PRIMARY KEY (media_id, media_type),
                    UNIQUE(media_id, media_type)
                )
            """,
            'discover_jobs': """
                CREATE TABLE IF NOT EXISTS discover_jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    job_type TEXT NOT NULL DEFAULT 'discover',
                    enabled INTEGER DEFAULT 1,
                    media_type TEXT NOT NULL,
                    filters TEXT NOT NULL,
                    schedule_type TEXT NOT NULL,
                    schedule_value TEXT NOT NULL,
                    max_results INTEGER DEFAULT 20,
                    user_ids TEXT,
                    owner_id INTEGER,
                    pause_if_pending_requests INTEGER DEFAULT 0,
                    prevent_suggestions_if_unwatched INTEGER DEFAULT 0,
                    unwatched_suggestion_days INTEGER DEFAULT 7,
                    delivery_mode TEXT NOT NULL DEFAULT 'inherit',
                    seer_identity_mode TEXT NOT NULL DEFAULT 'technical_user',
                    request_profiles TEXT,
                    approval_pause_mode TEXT NOT NULL DEFAULT 'inherit',
                    max_requests_per_user INTEGER NOT NULL DEFAULT 0,
                    request_limit_window_hours INTEGER NOT NULL DEFAULT 24,
                    max_pending_approvals_per_user INTEGER NOT NULL DEFAULT 0,
                    is_system INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """,
            'list_import_runs': """
                CREATE TABLE IF NOT EXISTS list_import_runs (
                    id TEXT PRIMARY KEY,
                    owner_id INTEGER UNIQUE NOT NULL,
                    config_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    scan_offset INTEGER NOT NULL DEFAULT 0,
                    scanned_count INTEGER NOT NULL DEFAULT 0,
                    requested_count INTEGER NOT NULL DEFAULT 0,
                    lease_token TEXT,
                    lease_until TIMESTAMP NULL,
                    last_error TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """,
            'job_list_state': """
                CREATE TABLE IF NOT EXISTS job_list_state (
                    job_id INTEGER PRIMARY KEY,
                    source_key TEXT NOT NULL,
                    scan_offset INTEGER NOT NULL DEFAULT 0,
                    lease_token TEXT,
                    lease_until TIMESTAMP NULL,
                    FOREIGN KEY (job_id) REFERENCES discover_jobs(id) ON DELETE CASCADE
                )
            """,
            'job_execution_history': """
                CREATE TABLE IF NOT EXISTS job_execution_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id INTEGER NOT NULL,
                    started_at TIMESTAMP NOT NULL,
                    finished_at TIMESTAMP,
                    status TEXT NOT NULL,
                    results_count INTEGER DEFAULT 0,
                    requested_count INTEGER DEFAULT 0,
                    error_message TEXT,
                    FOREIGN KEY (job_id) REFERENCES discover_jobs(id) ON DELETE CASCADE
                )
            """,
            'unwatched_suggestion_cycles': """
                CREATE TABLE IF NOT EXISTS unwatched_suggestion_cycles (
                    job_id INTEGER NOT NULL,
                    user_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    reset_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (job_id, user_id, media_type),
                    FOREIGN KEY (job_id) REFERENCES discover_jobs(id) ON DELETE CASCADE
                )
            """,
            'pending_requests': """
                CREATE TABLE IF NOT EXISTS pending_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    user_id TEXT,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    retry_count INTEGER DEFAULT 0,
                    last_attempt_at TIMESTAMP,
                    next_attempt_at TIMESTAMP,
                    job_id INTEGER,
                    execution_id INTEGER,
                    owner_id INTEGER,
                    decided_at TIMESTAMP,
                    decided_by INTEGER,
                    last_error TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    seer_request_id INTEGER,
                    seer_created_at TIMESTAMP NULL,
                    seer_instance TEXT,
                    unavailable_since TIMESTAMP NULL,
                    user_key TEXT NOT NULL DEFAULT '',
                    UNIQUE(tmdb_id, media_type, user_key)
                )
            """,
            'request_replacements': """
                CREATE TABLE IF NOT EXISTS request_replacements (
                    delivery_id INTEGER PRIMARY KEY,
                    remote_status INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    replacement_delivery_id INTEGER,
                    checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """,
            'request_expiry_log': """
                CREATE TABLE IF NOT EXISTS request_expiry_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    delivery_id INTEGER NOT NULL,
                    seer_request_id INTEGER NOT NULL,
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    action TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    dry_run INTEGER NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """,
            'api_keys': """
                CREATE TABLE IF NOT EXISTS api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    key_id TEXT UNIQUE NOT NULL,
                    secret_hash TEXT UNIQUE NOT NULL,
                    prefix TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP,
                    expires_at TIMESTAMP,
                    revoked_at TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE
                )
            """,
            'suggestion_blacklist': """
                CREATE TABLE IF NOT EXISTS suggestion_blacklist (
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    created_by INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tmdb_id, media_type)
                )
            """,
            'cleanup_settings': """
                CREATE TABLE IF NOT EXISTS cleanup_settings (
                    id INTEGER PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 1,
                    grace_days INTEGER NOT NULL DEFAULT 7,
                    last_run_at TIMESTAMP,
                    last_run_status TEXT,
                    last_run_summary TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """,
            'cleanup_log': """
                CREATE TABLE IF NOT EXISTS cleanup_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ran_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    tmdb_id TEXT,
                    media_type TEXT,
                    title TEXT,
                    action TEXT NOT NULL,
                    was_dry_run INTEGER NOT NULL DEFAULT 0,
                    user_rating REAL,
                    reason TEXT
                )
            """,
            'ai_search_seen': """
                CREATE TABLE IF NOT EXISTS ai_search_seen (
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tmdb_id, media_type)
                )
            """,
            'ai_search_feedback': """
                CREATE TABLE IF NOT EXISTS ai_search_feedback (
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    feedback TEXT NOT NULL,
                    title TEXT,
                    year INTEGER,
                    rationale TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tmdb_id, media_type)
                )
            """,
            'media_availability': """
                CREATE TABLE IF NOT EXISTS media_availability (
                    media_type VARCHAR(16) NOT NULL,
                    tmdb_id VARCHAR(64) NOT NULL,
                    status VARCHAR(16) NOT NULL,
                    url VARCHAR(512),
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (media_type, tmdb_id)
                )
            """,
            'ai_search_history': """
                CREATE TABLE IF NOT EXISTS ai_search_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    query TEXT NOT NULL,
                    searched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE
                )
            """,
            'integrations': """
                CREATE TABLE IF NOT EXISTS integrations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    service TEXT UNIQUE NOT NULL,
                    config_json TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """,
            'webhook_deliveries': """
                CREATE TABLE IF NOT EXISTS webhook_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    webhook_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    url TEXT NOT NULL,
                    secret TEXT NOT NULL,
                    allow_private INTEGER NOT NULL DEFAULT 0,
                    payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at TIMESTAMP,
                    last_error TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(webhook_id, event_id)
                )
            """,
            'metadata_translations': """
                CREATE TABLE IF NOT EXISTS metadata_translations (
                    media_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    language TEXT NOT NULL,
                    title TEXT,
                    overview TEXT,
                    fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (media_id, media_type, language)
                )
            """,
            'suggestion_feedback': """
                CREATE TABLE IF NOT EXISTS suggestion_feedback (
                    user_id INTEGER NOT NULL,
                    media_user_id TEXT NOT NULL DEFAULT '',
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    feedback TEXT NOT NULL,
                    reason_type TEXT,
                    reason_text TEXT,
                    title TEXT,
                    year INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (user_id, media_user_id, tmdb_id, media_type),
                    FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE
                )
            """,
            'media_user_identities': """
                CREATE TABLE IF NOT EXISTS media_user_identities (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    provider TEXT NOT NULL,
                    external_user_id TEXT NOT NULL,
                    external_username TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE (provider, external_user_id)
                )
            """,
            # Who asked for a title through AI Search. ``requests`` keeps one row per title, so it
            # cannot hold a second person asking for the same one.
            'ai_search_requests': """
                CREATE TABLE IF NOT EXISTS ai_search_requests (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_user_identity_id INTEGER NOT NULL,
                    media_type VARCHAR(16) NOT NULL,
                    tmdb_id VARCHAR(32) NOT NULL,
                    rationale TEXT,
                    requested_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (media_user_identity_id, media_type, tmdb_id)
                )
            """,
            'trakt_account_links': """
                CREATE TABLE IF NOT EXISTS trakt_account_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_user_identity_id INTEGER NOT NULL,
                    trakt_user_id TEXT,
                    trakt_username TEXT,
                    token_source TEXT NOT NULL DEFAULT 'manual_oauth',
                    status TEXT NOT NULL DEFAULT 'connected',
                    last_synced_at TIMESTAMP,
                    last_error TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (media_user_identity_id)
                )
            """,
            'trakt_oauth_tokens': """
                CREATE TABLE IF NOT EXISTS trakt_oauth_tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    link_id INTEGER NOT NULL UNIQUE,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT NOT NULL,
                    expires_at BIGINT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (link_id) REFERENCES trakt_account_links(id) ON DELETE CASCADE
                )
            """,
            'trakt_sources': """
                CREATE TABLE IF NOT EXISTS trakt_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_user_identity_id INTEGER NOT NULL,
                    source_type TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    list_id TEXT,
                    list_slug TEXT,
                    username TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    use_as_seed INTEGER NOT NULL DEFAULT 1,
                    use_as_exclusion INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (media_user_identity_id, source_type, source_key)
                )
            """,
            'watched_media': """
                CREATE TABLE IF NOT EXISTS watched_media (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_user_identity_id INTEGER NOT NULL,
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    year INTEGER,
                    rating REAL,
                    source TEXT NOT NULL DEFAULT 'manual',
                    excluded INTEGER NOT NULL DEFAULT 0,
                    watched_at TIMESTAMP NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (media_user_identity_id, tmdb_id, media_type)
                )
            """,
            # Next-season follow-up: furthest episode watched per show, per media server.
            'season_followups': """
                CREATE TABLE IF NOT EXISTS season_followups (
                    server_key CHAR(64) NOT NULL,
                    tmdb_id INTEGER NOT NULL,
                    season INTEGER NOT NULL,
                    episode INTEGER NOT NULL,
                    last_watched_at TIMESTAMP NULL,
                    requested_season INTEGER NULL,
                    updated_at TIMESTAMP NULL,
                    PRIMARY KEY (server_key, tmdb_id)
                )
            """,
            # Watermark of the follow-up history scan, per media server.
            'season_followup_scans': """
                CREATE TABLE IF NOT EXISTS season_followup_scans (
                    server_key CHAR(64) NOT NULL PRIMARY KEY,
                    scanned_through TIMESTAMP NULL
                )
            """,
            'rating_prompts': """
                CREATE TABLE IF NOT EXISTS rating_prompts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    media_user_identity_id INTEGER NOT NULL,
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    nonce TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    generation INTEGER NOT NULL DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    answered_at TIMESTAMP NULL,
                    FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (user_id, media_user_identity_id, tmdb_id, media_type)
                )
            """,
            'floppy_account_links': """
                CREATE TABLE IF NOT EXISTS floppy_account_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_user_identity_id INTEGER NOT NULL,
                    access_token TEXT NOT NULL,
                    floppy_url TEXT,
                    status TEXT NOT NULL DEFAULT 'connected',
                    last_synced_at TIMESTAMP,
                    last_error TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (media_user_identity_id)
                )
            """,
            'simkl_account_links': """
                CREATE TABLE IF NOT EXISTS simkl_account_links (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_user_identity_id INTEGER NOT NULL,
                    simkl_user_id TEXT,
                    simkl_username TEXT,
                    token_source TEXT NOT NULL DEFAULT 'manual_oauth',
                    status TEXT NOT NULL DEFAULT 'connected',
                    last_synced_at TIMESTAMP,
                    last_error TEXT,
                    activities_json TEXT,
                    last_full_sync_at BIGINT,
                    last_activities_check_at BIGINT,
                    pending_device_code TEXT,
                    pending_code_verifier TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (media_user_identity_id)
                )
            """,
            'simkl_oauth_tokens': """
                CREATE TABLE IF NOT EXISTS simkl_oauth_tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    link_id INTEGER NOT NULL UNIQUE,
                    access_token TEXT NOT NULL,
                    refresh_token TEXT,
                    expires_at BIGINT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (link_id) REFERENCES simkl_account_links(id) ON DELETE CASCADE
                )
            """,
            'simkl_sources': """
                CREATE TABLE IF NOT EXISTS simkl_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    media_user_identity_id INTEGER NOT NULL,
                    source_type TEXT NOT NULL,
                    source_key TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    use_as_seed INTEGER NOT NULL DEFAULT 1,
                    use_as_exclusion INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                    UNIQUE (media_user_identity_id, source_type, source_key)
                )
            """,
            'simkl_watched_cache': """
                CREATE TABLE IF NOT EXISTS simkl_watched_cache (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    link_id INTEGER NOT NULL,
                    simkl_id TEXT NOT NULL,
                    simkl_type TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    tmdb_id TEXT,
                    title TEXT,
                    year INTEGER,
                    last_watched_at BIGINT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (link_id) REFERENCES simkl_account_links(id) ON DELETE CASCADE,
                    UNIQUE (link_id, simkl_type, simkl_id)
                )
            """
        }
        
        # Create tables
        for table_name, query in queries.items():
            try:
                with self.get_connection() as conn:
                    cursor = conn.cursor()
                    
                    query = self._prepare_create_table_query_for_db(
                        table_name,
                        query,
                        self.db_type,
                    )

                    self.logger.info(f"Creating table '{table_name}'...")
                    cursor.execute(query)
                    
                    if self.db_type == 'sqlite':
                        # Enable foreign keys for SQLite
                        cursor.execute("PRAGMA foreign_keys = ON")
                    
                    conn.commit()
                    self.logger.debug(f"Table '{table_name}' created or verified successfully")
                    
            except Exception as e:
                self.logger.error(f"Failed to create table '{table_name}': {e}")
                raise DatabaseError(
                    error=f"Table creation failed: {str(e)}",
                    db_type=self.db_type
                )
        
        if self.db_type in ('mysql', 'mariadb'):
            try:
                corrections = [
                    ("ALTER TABLE trakt_account_links MODIFY media_user_identity_id INTEGER NOT NULL", ()),
                    ("ALTER TABLE trakt_account_links MODIFY token_source TEXT NOT NULL", ()),
                    ("ALTER TABLE trakt_sources MODIFY media_user_identity_id INTEGER NOT NULL", ()),
                    # The long text columns (activities_json, tokens, errors...) are LONGTEXT from
                    # MYSQL_LONG_TEXT_COLUMNS and widened by _widen_mysql_long_text_columns; a MODIFY to
                    # TEXT here would narrow them again on every start.
                    ("ALTER TABLE simkl_account_links MODIFY media_user_identity_id INTEGER NOT NULL", ()),
                    ("ALTER TABLE simkl_account_links MODIFY token_source TEXT NOT NULL", ()),
                ]
                with self.get_connection() as conn:
                    cursor = conn.cursor()
                    for stmt, params in corrections:
                        cursor.execute(stmt, params)
                    conn.commit()
                self.logger.debug("Applied MySQL column type corrections for new tables")
            except Exception as e:
                self.logger.error(f"Failed to apply MySQL column corrections: {e}")
                raise DatabaseError(
                    error=f"MySQL column correction failed: {str(e)}",
                    db_type=self.db_type
                )

        # Add missing columns
        self.add_missing_columns()
        self._migrate_composite_media_keys()
        from api_service.db.recap_repository import initialize_recap_schema
        initialize_recap_schema(self._database)
        self._migrate_execution_history()
        self._migrate_request_expiry()
        self._migrate_queue_outage()
        try:
            self._migrate_pending_user_key()
        except DatabaseError as exc:
            # The rest of the app and the job scheduler must not stop for this one table.
            self.logger.error(
                "pending_requests was NOT migrated to one suggestion per title and media user: %s. "
                "SuggestArr keeps running, but saving or delivering suggestions may fail until this is "
                "fixed; the migration is retried on every start.", exc)
        self._migrate_media_availability()
        self._migrate_watched_media()
        self._migrate_floppy_links()
        self._migrate_suggestion_feedback()
        self._widen_mysql_overview_columns()
        self._widen_mysql_long_text_columns()
        self._create_queue_indexes()
        self._create_api_key_indexes()

        # Create submission lock table (separate to control column types per DB engine)
        self._create_submission_locks_table()

    # Tables whose primary key was the bare TMDb id, so a movie and a show with the same id
    # could not both be stored. Value: (new primary key columns, MySQL sizes for those columns,
    # table constraints the SQLite rebuild must keep besides the primary key).
    _COMPOSITE_MEDIA_KEYS = {
        'requests': (
            ('media_type', 'tmdb_request_id'),
            {'media_type': 'VARCHAR(16)', 'tmdb_request_id': 'VARCHAR(32)'},
            ('UNIQUE(media_type, tmdb_request_id, tmdb_source_id)',
             'FOREIGN KEY (user_id) REFERENCES users(user_id) ON DELETE CASCADE'),
        ),
        'metadata': (
            ('media_id', 'media_type'),
            {'media_id': 'VARCHAR(32)', 'media_type': 'VARCHAR(16)'},
            ('UNIQUE(media_id, media_type)',),
        ),
    }

    def _migrate_composite_media_keys(self):
        """
        Give ``requests`` and ``metadata`` a (media type, TMDb id) primary key.

        Idempotent: a table whose primary key already has the new columns is left alone.
        SQLite cannot alter a primary key, so the table is rebuilt in one transaction;
        PostgreSQL and MySQL swap the key in place.

        Raises:
            DatabaseError: When the migration fails (the transaction is rolled back).
        """
        for table, (key, mysql_sizes, constraints) in self._COMPOSITE_MEDIA_KEYS.items():
            try:
                with self.get_connection() as conn:
                    cursor = conn.cursor()
                    if set(self._primary_key_columns(cursor, table)) == set(key):
                        continue
                    self.logger.info("Migrating %s to a (%s) primary key...", table, ", ".join(key))
                    try:
                        if self.db_type == 'sqlite':
                            self._rebuild_sqlite_table_with_key(cursor, table, key, constraints)
                        elif self.db_type == 'postgres':
                            cursor.execute(
                                "SELECT constraint_name FROM information_schema.table_constraints "
                                "WHERE table_name = %s AND table_schema = current_schema() "
                                "AND constraint_type = 'PRIMARY KEY'",
                                (table,),
                            )
                            for (name,) in cursor.fetchall():
                                cursor.execute(f'ALTER TABLE {table} DROP CONSTRAINT "{name}"')
                            cursor.execute(f"ALTER TABLE {table} ADD PRIMARY KEY ({', '.join(key)})")
                        else:
                            cursor.execute(self._mysql_composite_key_alter(cursor, table, key, mysql_sizes))
                        conn.commit()
                    except Exception:
                        conn.rollback()
                        raise
            except Exception as exc:
                raise DatabaseError(error=f"{table} primary key migration failed: {exc}", db_type=self.db_type) from exc

    def _primary_key_columns(self, cursor, table):
        """Return the primary key columns of ``table``, in key order."""
        if self.db_type == 'sqlite':
            cursor.execute(f'PRAGMA table_info({table})')
            return [row[1] for row in sorted(cursor.fetchall(), key=lambda row: row[5]) if row[5]]
        if self.db_type == 'postgres':
            cursor.execute(
                "SELECT kcu.column_name FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu ON kcu.constraint_name = tc.constraint_name "
                "AND kcu.table_schema = tc.table_schema AND kcu.table_name = tc.table_name "
                "WHERE tc.table_name = %s AND tc.table_schema = current_schema() "
                "AND tc.constraint_type = 'PRIMARY KEY' ORDER BY kcu.ordinal_position",
                (table,),
            )
            return [row[0] for row in cursor.fetchall()]
        cursor.execute(f"SHOW KEYS FROM {table} WHERE Key_name = 'PRIMARY'")
        return [row[4] for row in sorted(cursor.fetchall(), key=lambda row: row[3])]

    def _rebuild_sqlite_table_with_key(self, cursor, table, key, constraints):
        """
        Recreate a SQLite table with a new primary key, keeping every column and row.

        Columns come from the live table (``PRAGMA table_info``), so columns added by later
        migrations survive. Only explicit indexes are recreated: the ``sqlite_autoindex_*``
        ones have no SQL and come back from the new table's own constraints.
        """
        cursor.execute(f'PRAGMA table_info({table})')
        columns = cursor.fetchall()
        cursor.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ? AND sql IS NOT NULL",
                       (table,))
        indexes = [row[0] for row in cursor.fetchall()]

        definitions = []
        for _cid, name, kind, notnull, default, _pk in columns:
            column = f'"{name}" {kind}'.rstrip()
            if notnull or name in key:
                column += ' NOT NULL'
            if default is not None:
                column += f' DEFAULT {default}'
            definitions.append(column)
        definitions.append(f"PRIMARY KEY ({', '.join(key)})")
        definitions.extend(constraints)
        names = ', '.join(f'"{column[1]}"' for column in columns)

        cursor.execute('BEGIN')
        cursor.execute(f"CREATE TABLE {table}__new ({', '.join(definitions)})")
        cursor.execute(f"INSERT INTO {table}__new ({names}) SELECT {names} FROM {table}")
        cursor.execute(f"DROP TABLE {table}")
        cursor.execute(f"ALTER TABLE {table}__new RENAME TO {table}")
        for index_sql in indexes:
            cursor.execute(index_sql)

    def _mysql_composite_key_alter(self, cursor, table, key, sizes):
        """
        Build the single ALTER TABLE that moves a MySQL table to the new primary key.

        The key columns shrink to ``sizes`` so the key fits InnoDB's 3072-byte limit. Any
        other index on those columns is dropped and re-added in the same statement, without
        a prefix on the shrunk columns: MySQL rejects a prefix longer than its column.
        """
        cursor.execute(f"SHOW INDEX FROM {table}")
        indexes = {}
        for row in sorted(cursor.fetchall(), key=lambda row: (row[2], row[3])):
            non_unique, name, column, sub_part = row[1], row[2], row[4], row[7]
            if name != 'PRIMARY':
                indexes.setdefault(name, (non_unique, []))[1].append((column, sub_part))
        clauses = [f"MODIFY {column} {size} NOT NULL" for column, size in sizes.items()]
        readd = []
        for name, (non_unique, parts) in indexes.items():
            if not any(column in sizes for column, _ in parts):
                continue
            clauses.append(f"DROP INDEX {name}")
            columns = ', '.join(column if column in sizes or not sub_part else f"{column}({sub_part})"
                                for column, sub_part in parts)
            kind = 'KEY' if int(non_unique) else 'UNIQUE KEY'
            readd.append(f"ADD {kind} {name} ({columns})")
        clauses += ["DROP PRIMARY KEY", f"ADD PRIMARY KEY ({', '.join(key)})"] + readd
        return f"ALTER TABLE {table} " + ', '.join(clauses)

    _MYSQL_PENDING_IDENTITY = "UNIQUE KEY uniq_pending_identity (tmdb_id(191), media_type(64), user_key)"

    def _migrate_pending_user_key(self):
        """
        Move ``pending_requests`` from one row per title to one row per title and media user (#601).

        Adds ``user_key`` (``COALESCE(user_id, '')``: a UNIQUE over a NULL user would never match)
        and swaps ``UNIQUE(tmdb_id, media_type)`` for ``UNIQUE(tmdb_id, media_type, user_key)``.
        Legacy tables may have no per-title key at all and hold duplicate rows: those are merged by
        :meth:`_merge_pending_duplicates` before the new key is added.

        Idempotent and safe to resume: each step checks the live schema. SQLite rebuilds the table
        in one transaction, PostgreSQL alters it in one, MySQL (whose DDL commits on its own)
        backfills and merges before the key swap, so a run stopped halfway does both again next time.

        Raises:
            DatabaseError: When the migration fails (the transaction is rolled back).
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                columns = self._column_names(cursor, 'pending_requests')
                keys = self._unique_keys(cursor, 'pending_requests')
                old = [name for name, cols in keys.items() if sorted(cols) == ['media_type', 'tmdb_id']]
                has_new = any(sorted(cols) == ['media_type', 'tmdb_id', 'user_key'] for cols in keys.values())
                if 'user_key' in columns and not old and has_new:
                    return
                self.logger.info("Migrating pending_requests to one suggestion per title and media user...")
                try:
                    if self.db_type == 'sqlite':
                        self._rebuild_sqlite_pending_requests(cursor)
                    elif self.db_type == 'postgres':
                        if 'user_key' not in columns:
                            cursor.execute("ALTER TABLE pending_requests ADD COLUMN user_key TEXT NOT NULL DEFAULT ''")
                        if not has_new:
                            cursor.execute("UPDATE pending_requests SET user_key=COALESCE(user_id, '')")
                            self._merge_pending_duplicates(cursor, ("{}.tmdb_id", "{}.media_type", "{}.user_key"))
                        for name in old:
                            cursor.execute(f'ALTER TABLE pending_requests DROP CONSTRAINT "{name}"')
                        if not has_new:
                            cursor.execute("ALTER TABLE pending_requests ADD CONSTRAINT uniq_pending_identity "
                                           "UNIQUE (tmdb_id, media_type, user_key)")
                    else:
                        if 'user_key' not in columns:
                            cursor.execute("ALTER TABLE pending_requests ADD COLUMN user_key VARCHAR(191) "
                                           "NOT NULL DEFAULT ''")
                        if not has_new:
                            cursor.execute("UPDATE pending_requests SET user_key=COALESCE(user_id, '')")
                            conn.commit()
                            # Same prefixes as the key, so rows equal for it are equal here too.
                            self._merge_pending_duplicates(
                                cursor, ("LEFT({}.tmdb_id, 191)", "LEFT({}.media_type, 64)", "{}.user_key"))
                            conn.commit()
                        clauses = [f"DROP INDEX `{name}`" for name in old]
                        if not has_new:
                            clauses.append(f"ADD {self._MYSQL_PENDING_IDENTITY}")
                        cursor.execute("ALTER TABLE pending_requests " + ', '.join(clauses))
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
        except Exception as exc:
            raise DatabaseError(error=f"pending_requests user key migration failed: {exc}",
                                db_type=self.db_type) from exc

    # Which row of a duplicate group survives: the one furthest along in delivery, then the oldest.
    # ``{}`` is the table alias.
    _PENDING_KEEP_RANK = ("CASE {}.status WHEN 'submitted' THEN 0 WHEN 'submitting' THEN 1 WHEN 'queued' THEN 2 "
                          "WHEN 'awaiting_approval' THEN 3 WHEN 'failed' THEN 4 WHEN 'rejected' THEN 5 ELSE 6 END")
    _PENDING_BACKUP = 'pending_requests_duplicates_backup'

    def _merge_pending_duplicates(self, cursor, identity):
        """
        Keep one ``pending_requests`` row per new-key identity so the per-user UNIQUE key can be added.

        Legacy tables without a per-title key hold several rows for one title and user. The database
        compares them (``identity``: the key's expressions, ``{}`` being the table alias), so MySQL's case
        and trailing-space rules of the column collation apply exactly as they will for the key. A row is
        dropped when another one of its group ranks higher (:attr:`_PENDING_KEEP_RANK`, then lower id);
        plain EXISTS instead of a window function, which MySQL 5.7 lacks.

        Dropped rows are copied to ``pending_requests_duplicates_backup`` (all columns plus ``backed_up_at``)
        before being deleted; the caller commits both together. A backup table left with other columns is
        not reused: the next free ``_2``, ``_3``... name is.

        Args:
            cursor: Cursor of the migration's connection.
            identity: Templates of the expressions the new UNIQUE key compares.

        Raises:
            RuntimeError: When the backup did not receive every row; nothing is deleted then.
        """
        same = ' AND '.join(f"{part.format('q')} = {part.format('p')}" for part in identity)
        rank_p, rank_q = self._PENDING_KEEP_RANK.format('p'), self._PENDING_KEEP_RANK.format('q')
        cursor.execute(f"SELECT p.id FROM pending_requests p WHERE EXISTS (SELECT 1 FROM pending_requests q "
                       f"WHERE {same} AND ({rank_q} < {rank_p} OR ({rank_q} = {rank_p} AND q.id < p.id)))")
        ids = [row[0] for row in cursor.fetchall()]
        if not ids:
            return
        source = self._column_names(cursor, 'pending_requests')
        for suffix in itertools.count(1):
            backup = self._PENDING_BACKUP + (f'_{suffix}' if suffix > 1 else '')
            existing = self._column_names(cursor, backup)
            if not existing or existing >= source | {'backed_up_at'}:
                break
        cursor.execute(f"CREATE TABLE IF NOT EXISTS {backup} AS SELECT pending_requests.*, "
                       f"CURRENT_TIMESTAMP AS backed_up_at FROM pending_requests WHERE 1 = 0")
        names = ', '.join(sorted(source))
        marks = ', '.join(['?' if self.db_type == 'sqlite' else '%s'] * len(ids))
        cursor.execute(f"INSERT INTO {backup} ({names}, backed_up_at) "
                       f"SELECT {names}, CURRENT_TIMESTAMP FROM pending_requests WHERE id IN ({marks})", ids)
        if cursor.rowcount != len(ids):
            raise RuntimeError(f"copied {cursor.rowcount} of {len(ids)} duplicate rows to {backup}; nothing deleted")
        cursor.execute(f"DELETE FROM pending_requests WHERE id IN ({marks})", ids)
        self.logger.warning("pending_requests held %d duplicate suggestion row(s) for the same title and media user: "
                            "kept one per title and user, moved the others to %s", len(ids), backup)

    def _column_names(self, cursor, table):
        """Return the set of column names of ``table``."""
        if self.db_type == 'sqlite':
            cursor.execute(f'PRAGMA table_info({table})')
            return {row[1] for row in cursor.fetchall()}
        if self.db_type == 'postgres':
            cursor.execute("SELECT column_name FROM information_schema.columns "
                           "WHERE table_name = %s AND table_schema = current_schema()", (table,))
            return {row[0] for row in cursor.fetchall()}
        cursor.execute("SELECT column_name FROM information_schema.columns "
                       "WHERE table_name = %s AND table_schema = DATABASE()", (table,))
        return {row[0] for row in cursor.fetchall()}

    def _unique_keys(self, cursor, table):
        """Return ``{name: [columns]}`` for the UNIQUE keys of ``table``, primary key excluded."""
        keys = {}
        if self.db_type == 'sqlite':
            cursor.execute(f'PRAGMA index_list({table})')
            for name in [row[1] for row in cursor.fetchall() if row[2] and row[3] != 'pk']:
                cursor.execute(f'PRAGMA index_info("{name}")')
                keys[name] = [row[2] for row in sorted(cursor.fetchall(), key=lambda row: row[0])]
        elif self.db_type == 'postgres':
            cursor.execute(
                "SELECT tc.constraint_name, kcu.column_name FROM information_schema.table_constraints tc "
                "JOIN information_schema.key_column_usage kcu ON kcu.constraint_name = tc.constraint_name "
                "AND kcu.table_schema = tc.table_schema AND kcu.table_name = tc.table_name "
                "WHERE tc.table_name = %s AND tc.table_schema = current_schema() "
                "AND tc.constraint_type = 'UNIQUE' ORDER BY kcu.ordinal_position",
                (table,),
            )
            for name, column in cursor.fetchall():
                keys.setdefault(name, []).append(column)
        else:
            cursor.execute(f"SHOW INDEX FROM {table}")
            for row in sorted(cursor.fetchall(), key=lambda row: (row[2], row[3])):
                if not int(row[1]) and row[2] != 'PRIMARY':
                    keys.setdefault(row[2], []).append(row[4])
        return keys

    def _rebuild_sqlite_pending_requests(self, cursor):
        """
        Recreate SQLite's ``pending_requests`` with ``user_key`` and the per-user UNIQUE key.

        Unlike :meth:`_rebuild_sqlite_table_with_key` it keeps ``id`` AUTOINCREMENT and its
        ``sqlite_sequence`` value: ids are referenced by request_replacements and the public API,
        so a deleted id must never come back.
        """
        cursor.execute('PRAGMA table_info(pending_requests)')
        columns = [row for row in cursor.fetchall() if row[1] != 'user_key']
        cursor.execute("SELECT sql FROM sqlite_master WHERE type = 'index' AND tbl_name = 'pending_requests' "
                       "AND sql IS NOT NULL")
        indexes = [row[0] for row in cursor.fetchall()]
        definitions = []
        for _cid, name, kind, notnull, default, _pk in columns:
            column = f'"{name}" {kind}'.rstrip()
            if name == 'id':
                column += ' PRIMARY KEY AUTOINCREMENT'
            elif notnull:
                column += ' NOT NULL'
            if default is not None:
                column += f' DEFAULT {default}'
            definitions.append(column)
        definitions += ["\"user_key\" TEXT NOT NULL DEFAULT ''", 'UNIQUE(tmdb_id, media_type, user_key)']
        names = ', '.join(f'"{column[1]}"' for column in columns)

        cursor.execute('BEGIN')
        self._merge_pending_duplicates(cursor, ("{}.tmdb_id", "{}.media_type", "COALESCE({}.user_id, '')"))
        cursor.execute("SELECT seq FROM sqlite_sequence WHERE name = 'pending_requests'")
        row = cursor.fetchone()
        sequence = row[0] if row else 0
        cursor.execute(f"CREATE TABLE pending_requests__new ({', '.join(definitions)})")
        cursor.execute(f"INSERT INTO pending_requests__new ({names}, user_key) "
                       f"SELECT {names}, COALESCE(user_id, '') FROM pending_requests")
        cursor.execute("DROP TABLE pending_requests")
        cursor.execute("ALTER TABLE pending_requests__new RENAME TO pending_requests")
        for index_sql in indexes:
            cursor.execute(index_sql)
        cursor.execute("DELETE FROM sqlite_sequence WHERE name = 'pending_requests'")
        cursor.execute("INSERT INTO sqlite_sequence (name, seq) SELECT 'pending_requests', "
                       "MAX(?, COALESCE(MAX(id), 0)) FROM pending_requests", (sequence,))

    def _create_api_key_indexes(self):
        """Create API-key lookup indexes after the table exists."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                if self.db_type in ('mysql', 'mariadb'):
                    cursor.execute("SHOW INDEX FROM api_keys WHERE Key_name = 'idx_api_keys_key_id'")
                    if not cursor.fetchall():
                        cursor.execute("CREATE UNIQUE INDEX idx_api_keys_key_id ON api_keys(key_id)")
                    cursor.execute("SHOW INDEX FROM api_keys WHERE Key_name = 'idx_api_keys_user_active'")
                    if not cursor.fetchall():
                        cursor.execute("CREATE INDEX idx_api_keys_user_active ON api_keys(user_id, revoked_at)")
                else:
                    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_api_keys_key_id ON api_keys(key_id)")
                    cursor.execute("CREATE INDEX IF NOT EXISTS idx_api_keys_user_active ON api_keys(user_id, revoked_at)")
                conn.commit()
        except Exception as exc:
            raise DatabaseError(error=f"API-key index creation failed: {exc}", db_type=self.db_type) from exc

    def _migrate_execution_history(self):
        """Add public-run metadata without replacing the existing history table."""
        columns = {'trigger_source': 'TEXT', 'initiated_by_user_id': 'INTEGER', 'api_key_id': 'INTEGER', 'queued_at': 'TIMESTAMP'}
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                if self.db_type == 'sqlite':
                    cursor.execute('PRAGMA table_info(job_execution_history)')
                    existing = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'job_execution_history'")
                    existing = {row[0] for row in cursor.fetchall()}
                else:
                    cursor.execute('SHOW COLUMNS FROM job_execution_history')
                    existing = {row[0] for row in cursor.fetchall()}
                for name, kind in columns.items():
                    if name not in existing:
                        cursor.execute(f'ALTER TABLE job_execution_history ADD COLUMN {name} {kind}')
                conn.commit()
        except Exception as exc:
            raise DatabaseError(error=f"Execution-history migration failed: {exc}", db_type=self.db_type) from exc

    def _migrate_media_availability(self):
        """Add the play-link column to availability tables created before it existed."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if self.db_type == 'sqlite':
                cursor.execute('PRAGMA table_info(media_availability)')
                existing = {row[1] for row in cursor.fetchall()}
            elif self.db_type == 'postgres':
                cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='media_availability'")
                existing = {row[0] for row in cursor.fetchall()}
            else:
                cursor.execute('SHOW COLUMNS FROM media_availability')
                existing = {row[0] for row in cursor.fetchall()}
            if 'url' not in existing:
                cursor.execute('ALTER TABLE media_availability ADD COLUMN url VARCHAR(512)')
            conn.commit()

    def _migrate_watched_media(self):
        """Add the exclusion flag and play date to watched-history tables created before them."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if self.db_type == 'sqlite':
                cursor.execute('PRAGMA table_info(watched_media)')
                existing = {row[1] for row in cursor.fetchall()}
            elif self.db_type == 'postgres':
                cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='watched_media'")
                existing = {row[0] for row in cursor.fetchall()}
            else:
                cursor.execute('SHOW COLUMNS FROM watched_media')
                existing = {row[0] for row in cursor.fetchall()}
            if 'excluded' not in existing:
                cursor.execute('ALTER TABLE watched_media ADD COLUMN excluded INTEGER NOT NULL DEFAULT 0')
            if 'watched_at' not in existing:
                cursor.execute('ALTER TABLE watched_media ADD COLUMN watched_at TIMESTAMP NULL')
            conn.commit()

    def _migrate_floppy_links(self):
        """Add ``floppy_account_links.floppy_url``: the server a token was verified for.

        Rows without it are treated as needing a new link, so a token is never sent elsewhere.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if self.db_type == 'sqlite':
                cursor.execute('PRAGMA table_info(floppy_account_links)')
                existing = {row[1] for row in cursor.fetchall()}
            elif self.db_type == 'postgres':
                cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='floppy_account_links'")
                existing = {row[0] for row in cursor.fetchall()}
            else:
                cursor.execute('SHOW COLUMNS FROM floppy_account_links')
                existing = {row[0] for row in cursor.fetchall()}
            if 'floppy_url' not in existing:
                cursor.execute('ALTER TABLE floppy_account_links ADD COLUMN floppy_url VARCHAR(512) NULL')
            conn.commit()

    def _migrate_queue_outage(self):
        """Add ``pending_requests.unavailable_since``: when the delivery backend was first found unreachable."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if self.db_type == 'sqlite':
                cursor.execute('PRAGMA table_info(pending_requests)')
                existing = {row[1] for row in cursor.fetchall()}
            elif self.db_type == 'postgres':
                cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='pending_requests'")
                existing = {row[0] for row in cursor.fetchall()}
            else:
                cursor.execute('SHOW COLUMNS FROM pending_requests')
                existing = {row[0] for row in cursor.fetchall()}
            if 'unavailable_since' not in existing:
                cursor.execute('ALTER TABLE pending_requests ADD COLUMN unavailable_since TIMESTAMP NULL')
            conn.commit()

    def _migrate_request_expiry(self):
        """Older deliveries remain untracked; never infer their remote identity."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if self.db_type == 'sqlite':
                cursor.execute('PRAGMA table_info(pending_requests)')
                existing = {row[1] for row in cursor.fetchall()}
            elif self.db_type == 'postgres':
                cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='pending_requests'")
                existing = {row[0] for row in cursor.fetchall()}
            else:
                cursor.execute('SHOW COLUMNS FROM pending_requests')
                existing = {row[0] for row in cursor.fetchall()}
            for name, kind in {
                'seer_request_id': 'INTEGER',
                'seer_created_at': 'TIMESTAMP(6) NULL' if self.db_type in ('mysql', 'mariadb') else 'TIMESTAMP NULL',
                'seer_instance': 'TEXT',
            }.items():
                if name not in existing:
                    cursor.execute(f'ALTER TABLE pending_requests ADD COLUMN {name} {kind}')
            conn.commit()

    def _migrate_suggestion_feedback(self):
        """Add the title/year columns feedback needs to reach the recommendation prompt.

        Older rows keep a NULL title and are simply left out of the prompt, so an
        existing install degrades to the previous filter-only behaviour rather than
        failing.
        """
        columns = {'title': 'TEXT', 'year': 'INTEGER'}
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                if self.db_type == 'sqlite':
                    cursor.execute('PRAGMA table_info(suggestion_feedback)')
                    existing = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'suggestion_feedback'")
                    existing = {row[0] for row in cursor.fetchall()}
                else:
                    cursor.execute('SHOW COLUMNS FROM suggestion_feedback')
                    existing = {row[0] for row in cursor.fetchall()}
                for name, kind in columns.items():
                    if name not in existing:
                        column_type = 'VARCHAR(512)' if name == 'title' and self.db_type in ('mysql', 'mariadb') else kind
                        cursor.execute(f'ALTER TABLE suggestion_feedback ADD COLUMN {name} {column_type}')
                conn.commit()
        except Exception as exc:
            raise DatabaseError(error=f"Suggestion-feedback migration failed: {exc}", db_type=self.db_type) from exc

    # (index name, table, columns); MySQL indexes only a prefix of the text columns (they are VARCHAR(512)).
    QUEUE_INDEXES = (
        ('idx_pending_requests_due', 'pending_requests', ('status', 'next_attempt_at')),
        ('idx_pending_requests_execution', 'pending_requests', ('execution_id',)),
        ('idx_webhook_deliveries_due', 'webhook_deliveries', ('status', 'next_attempt_at')),
        ('idx_job_history_job_started', 'job_execution_history', ('job_id', 'started_at')),
    )
    _MYSQL_PREFIXED_COLUMNS = {'status': 32}

    def _create_queue_indexes(self):
        """Create the indexes the delivery workers and the run history read through, if missing.

        Without them every worker tick scans tables that only grow. Creation is idempotent on SQLite,
        PostgreSQL and MySQL/MariaDB, and a failure is raised like any other schema step.
        """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                for name, table, columns in self.QUEUE_INDEXES:
                    if self._index_exists(cursor, table, name):
                        continue
                    if self.db_type in ('mysql', 'mariadb'):
                        parts = [f"{c}({self._MYSQL_PREFIXED_COLUMNS[c]})" if c in self._MYSQL_PREFIXED_COLUMNS else c
                                 for c in columns]
                    else:
                        parts = list(columns)
                    cursor.execute(f"CREATE INDEX {name} ON {table} ({', '.join(parts)})")
                    self.logger.info("Created index %s", name)
                conn.commit()
        except Exception as exc:
            raise DatabaseError(error=f"Index creation failed: {exc}", db_type=self.db_type) from exc

    def _index_exists(self, cursor, table, name):
        """Return True when the index already exists (engine-specific introspection)."""
        if self.db_type == 'sqlite':
            cursor.execute(f"PRAGMA index_list({table})")
            return any(row[1] == name for row in cursor.fetchall())
        if self.db_type == 'postgres':
            cursor.execute("SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = %s", (name,))
            return cursor.fetchone() is not None
        cursor.execute("SELECT 1 FROM information_schema.statistics WHERE table_schema = DATABASE() "
                       "AND table_name = %s AND index_name = %s", (table, name))
        # One row per indexed column: read them all, or the next statement fails with "Unread result found".
        return bool(cursor.fetchall())

    def _widen_mysql_long_text_columns(self):
        """Turn the MySQL columns in MYSQL_LONG_TEXT_COLUMNS created as VARCHAR(512) or TEXT into LONGTEXT.

        Older installs mapped every TEXT column to VARCHAR(512), which rejects or truncates a queued request
        payload, an integration config or an AI rationale longer than 512 characters. A column is only
        altered when information_schema says it is still a VARCHAR or TEXT, so a started server is not locked again
        on every boot.
        """
        if self.db_type not in ('mysql', 'mariadb'):
            return
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                for table, columns in MYSQL_LONG_TEXT_COLUMNS.items():
                    for column in columns:
                        cursor.execute(
                            "SELECT DATA_TYPE, IS_NULLABLE FROM information_schema.columns "
                            "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
                            (table, column),
                        )
                        row = cursor.fetchone()
                        # TEXT too: older installs got these columns as TEXT (64 KB) from earlier corrections.
                        if row and str(row[0]).lower() in ('varchar', 'text'):
                            nullability = 'NULL' if str(row[1]).upper() == 'YES' else 'NOT NULL'
                            cursor.execute(f"ALTER TABLE {table} MODIFY {column} LONGTEXT {nullability}")
                            self.logger.info("Widened %s.%s to LONGTEXT", table, column)
                conn.commit()
        except Exception as exc:
            raise DatabaseError(error=f"Long text column migration failed: {exc}", db_type=self.db_type) from exc

    def _widen_mysql_overview_columns(self):
        """Turn MySQL overview columns created as VARCHAR into TEXT.

        Older installs mapped every TEXT column to VARCHAR(255), later VARCHAR(512),
        and TMDb overviews are often longer, so they were stored cut mid-word.
        Rows saved before this keep their cut text until the title is saved again.
        """
        if self.db_type not in ('mysql', 'mariadb'):
            return
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                for table in ('metadata', 'metadata_translations'):
                    cursor.execute(
                        "SELECT DATA_TYPE FROM information_schema.columns "
                        "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = 'overview'",
                        (table,),
                    )
                    row = cursor.fetchone()
                    if row and str(row[0]).lower() == 'varchar':
                        cursor.execute(f"ALTER TABLE {table} MODIFY overview TEXT")
                        self.logger.info("Widened %s.overview to TEXT", table)
                conn.commit()
        except Exception as exc:
            raise DatabaseError(error=f"Overview column migration failed: {exc}", db_type=self.db_type) from exc

    def _prepare_create_table_query_for_db(self, table_name: str, query: str, db_type: str) -> str:
        """Apply database-specific DDL rewrites for a table creation query."""
        if db_type in ['mysql', 'mariadb']:
            # Keep full VARCHAR storage but constrain indexed prefixes to stay
            # under InnoDB's key-length limit when using utf8mb4.
            # The (type, id) primary keys need sized columns: two VARCHAR(512) would be 4096 bytes.
            if table_name == 'requests':
                query = query.replace("tmdb_request_id TEXT NOT NULL,", "tmdb_request_id VARCHAR(32) NOT NULL,")
                query = query.replace("media_type TEXT NOT NULL,", "media_type VARCHAR(16) NOT NULL,", 1)
                query = query.replace(
                    "UNIQUE(media_type, tmdb_request_id, tmdb_source_id),",
                    "UNIQUE KEY uniq_requests_identity (media_type, tmdb_request_id, tmdb_source_id(191)),"
                )
            elif table_name == 'metadata':
                query = query.replace("media_id TEXT NOT NULL,", "media_id VARCHAR(32) NOT NULL,")
                query = query.replace("media_type TEXT NOT NULL,", "media_type VARCHAR(16) NOT NULL,", 1)
                query = query.replace(
                    "UNIQUE(media_id, media_type)",
                    "UNIQUE KEY uniq_metadata_media_type (media_id, media_type)"
                )
            elif table_name == 'pending_requests':
                query = query.replace("UNIQUE(tmdb_id, media_type, user_key)", self._MYSQL_PENDING_IDENTITY)
            # MariaDB turns an over-long UNIQUE into a hash index on its own; MySQL refuses it
            # (error 1071), so these keys are prefixed too.
            elif table_name == 'media_user_identities':
                query = query.replace(
                    "UNIQUE (provider, external_user_id)",
                    "UNIQUE KEY uniq_media_user_identity (provider(64), external_user_id(191))"
                )
            elif table_name == 'trakt_sources':
                query = query.replace(
                    "UNIQUE (media_user_identity_id, source_type, source_key)",
                    "UNIQUE KEY uniq_trakt_sources (media_user_identity_id, source_type(64), source_key(191))"
                )
            elif table_name == 'watched_media':
                query = query.replace(
                    "UNIQUE (media_user_identity_id, tmdb_id, media_type)",
                    "UNIQUE KEY uniq_watched_media (media_user_identity_id, tmdb_id(64), media_type(16))"
                )
            elif table_name == 'ai_search_requests':
                # Joined to requests, whose collation is the database default of when it was created.
                # MySQL refuses to compare two collations, but converts an ascii column to any of them.
                query = query.replace("media_type VARCHAR(16)", "media_type VARCHAR(16) CHARACTER SET ascii")
                query = query.replace("tmdb_id VARCHAR(32)", "tmdb_id VARCHAR(32) CHARACTER SET ascii")
            elif table_name == 'suggestion_blacklist':
                query = """
                    CREATE TABLE IF NOT EXISTS suggestion_blacklist (
                        tmdb_id VARCHAR(32) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        created_by INTEGER,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (tmdb_id, media_type)
                    ) ENGINE=InnoDB
                """
            elif table_name == 'unwatched_suggestion_cycles':
                query = """
                    CREATE TABLE IF NOT EXISTS unwatched_suggestion_cycles (
                        job_id INT NOT NULL,
                        user_id VARCHAR(191) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        reset_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (job_id, user_id, media_type),
                        FOREIGN KEY (job_id) REFERENCES discover_jobs(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB
                """
            elif table_name == 'ai_search_seen':
                query = """
                    CREATE TABLE IF NOT EXISTS ai_search_seen (
                        tmdb_id VARCHAR(64) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (tmdb_id, media_type)
                    ) ENGINE=InnoDB
                """
            elif table_name == 'ai_search_feedback':
                query = """
                    CREATE TABLE IF NOT EXISTS ai_search_feedback (
                        tmdb_id VARCHAR(64) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        feedback VARCHAR(16) NOT NULL,
                        title VARCHAR(512),
                        year INTEGER,
                        rationale VARCHAR(512),
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (tmdb_id, media_type)
                    ) ENGINE=InnoDB
                """
            elif table_name == 'rating_prompts':
                # Sized explicitly: the generic TEXT -> VARCHAR(512) rewrite would push the
                # four-column unique key past InnoDB's 3072-byte limit under utf8mb4.
                query = """
                    CREATE TABLE IF NOT EXISTS rating_prompts (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        media_user_identity_id INT NOT NULL,
                        tmdb_id VARCHAR(64) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        title VARCHAR(512) NOT NULL,
                        nonce VARCHAR(32) NOT NULL,
                        status VARCHAR(16) NOT NULL DEFAULT 'pending',
                        generation INT NOT NULL DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        answered_at TIMESTAMP NULL,
                        FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE,
                        FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                        UNIQUE KEY uniq_rating_prompt (user_id, media_user_identity_id, tmdb_id, media_type)
                    ) ENGINE=InnoDB
                """
            elif table_name == 'simkl_sources':
                # Sized explicitly: the generic TEXT -> VARCHAR(512) rewrite
                # would push this three-column unique key past InnoDB's
                # 3072-byte index limit under utf8mb4 and fail the CREATE.
                query = """
                    CREATE TABLE IF NOT EXISTS simkl_sources (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        media_user_identity_id INT NOT NULL,
                        source_type VARCHAR(64) NOT NULL,
                        source_key VARCHAR(191) NOT NULL,
                        enabled INT NOT NULL DEFAULT 1,
                        use_as_seed INT NOT NULL DEFAULT 1,
                        use_as_exclusion INT NOT NULL DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (media_user_identity_id) REFERENCES media_user_identities(id) ON DELETE CASCADE,
                        UNIQUE KEY uniq_simkl_sources (media_user_identity_id, source_type, source_key)
                    ) ENGINE=InnoDB
                """
            elif table_name == 'simkl_watched_cache':
                # Same key-length constraint as simkl_sources. title stays
                # generous because show titles are long; it is not indexed.
                query = """
                    CREATE TABLE IF NOT EXISTS simkl_watched_cache (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        link_id INT NOT NULL,
                        simkl_id VARCHAR(64) NOT NULL,
                        simkl_type VARCHAR(16) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        status VARCHAR(16) NOT NULL,
                        tmdb_id VARCHAR(64),
                        title VARCHAR(512),
                        year INT,
                        last_watched_at BIGINT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (link_id) REFERENCES simkl_account_links(id) ON DELETE CASCADE,
                        UNIQUE KEY uniq_simkl_cache_item (link_id, simkl_type, simkl_id)
                    ) ENGINE=InnoDB
                """
            elif table_name == 'api_keys':
                query = """
                    CREATE TABLE IF NOT EXISTS api_keys (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        user_id INT NOT NULL,
                        name VARCHAR(100) NOT NULL,
                        key_id VARCHAR(32) UNIQUE NOT NULL,
                        secret_hash CHAR(64) UNIQUE NOT NULL,
                        prefix VARCHAR(32) NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        last_used_at TIMESTAMP NULL,
                        expires_at TIMESTAMP NULL,
                        revoked_at TIMESTAMP NULL,
                        FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB
                """
            elif table_name == 'metadata_translations':
                query = """
                    CREATE TABLE IF NOT EXISTS metadata_translations (
                        media_id VARCHAR(32) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        language VARCHAR(16) NOT NULL,
                        title VARCHAR(512),
                        overview TEXT,
                        fetched_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (media_id, media_type, language)
                    ) ENGINE=InnoDB
                """
            elif table_name == 'suggestion_feedback':
                query = """
                    CREATE TABLE IF NOT EXISTS suggestion_feedback (
                        user_id INTEGER NOT NULL,
                        media_user_id VARCHAR(191) NOT NULL DEFAULT '',
                        tmdb_id VARCHAR(32) NOT NULL,
                        media_type VARCHAR(16) NOT NULL,
                        feedback VARCHAR(32) NOT NULL,
                        reason_type VARCHAR(32),
                        reason_text TEXT,
                        title VARCHAR(512),
                        year INTEGER,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, media_user_id, tmdb_id, media_type),
                        FOREIGN KEY (user_id) REFERENCES auth_users(id) ON DELETE CASCADE
                    ) ENGINE=InnoDB
                """
            elif table_name == 'webhook_deliveries':
                return """
                    CREATE TABLE IF NOT EXISTS webhook_deliveries (
                        id INT AUTO_INCREMENT PRIMARY KEY,
                        event_id VARCHAR(64) NOT NULL,
                        webhook_id VARCHAR(64) NOT NULL,
                        event_type VARCHAR(64) NOT NULL,
                        url VARCHAR(2048) NOT NULL,
                        secret VARCHAR(512) NOT NULL,
                        allow_private TINYINT(1) NOT NULL DEFAULT 0,
                        payload LONGTEXT NOT NULL,
                        status VARCHAR(32) NOT NULL DEFAULT 'queued',
                        retry_count INT NOT NULL DEFAULT 0,
                        next_attempt_at TIMESTAMP NULL,
                        last_error TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        UNIQUE KEY uniq_webhook_delivery (webhook_id, event_id)
                    ) ENGINE=InnoDB
                """

            # Order matters: do specific replacements first.
            query = query.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "INT AUTO_INCREMENT PRIMARY KEY")
            query = query.replace("INTEGER", "INT")
            query = query.replace("TEXT", "VARCHAR(512)")
            query = query.replace("REAL", "DOUBLE")

            if table_name == 'pending_requests':
                # Identity comparisons require the exact timestamp returned by Seer.
                query = query.replace('seer_created_at TIMESTAMP NULL', 'seer_created_at TIMESTAMP(6) NULL')
                query = query.replace('seer_instance VARCHAR(512)', 'seer_instance TEXT')
                query = query.replace("user_key VARCHAR(512)", "user_key VARCHAR(191)")

            for column in MYSQL_LONG_TEXT_COLUMNS.get(table_name, ()):
                query = re.sub(rf"(\b{column}\s+)VARCHAR\(512\)", r"\1LONGTEXT", query)

            # Overviews are free text; TMDb ones regularly exceed 512 characters.
            if table_name in ('metadata', 'metadata_translations'):
                query = query.replace("overview VARCHAR(512)", "overview TEXT")

            # Job filters are serialized JSON and can easily exceed the generic
            # VARCHAR(512) compatibility mapping used for MySQL text columns.
            if table_name == 'list_import_runs':
                query = query.replace('config_json VARCHAR(512) NOT NULL', 'config_json LONGTEXT NOT NULL')
            if table_name == 'discover_jobs':
                query = query.replace(
                    "filters VARCHAR(512) NOT NULL",
                    "filters LONGTEXT NOT NULL",
                )

            # Add ENGINE=InnoDB for foreign key support.
            if not query.strip().endswith("ENGINE=InnoDB"):
                query = query.rstrip().rstrip(")").rstrip() + ") ENGINE=InnoDB"
        elif db_type == 'postgres':
            query = query.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "SERIAL PRIMARY KEY")
            query = query.replace("AUTOINCREMENT", "")

        return query

    def _create_submission_locks_table(self):
        """Create the submission_locks table for cross-process submission deduplication."""
        if self.db_type in ['mysql', 'mariadb']:
            query = """
                CREATE TABLE IF NOT EXISTS submission_locks (
                    tmdb_id VARCHAR(64) NOT NULL,
                    media_type VARCHAR(16) NOT NULL,
                    locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tmdb_id, media_type)
                ) ENGINE=InnoDB
            """
        else:
            query = """
                CREATE TABLE IF NOT EXISTS submission_locks (
                    tmdb_id TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    locked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (tmdb_id, media_type)
                )
            """
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query)
                conn.commit()
                self.logger.debug("Table 'submission_locks' created or verified successfully")
        except Exception as e:
            self.logger.error(f"Failed to create table 'submission_locks': {e}")
            raise DatabaseError(
                error=f"Table creation failed: {str(e)}",
                db_type=self.db_type
            )
    
    def add_missing_columns(self):
        """Check and add missing columns to the requests table."""
        self.logger.debug("Checking for missing columns in requests table...")
        
        with self.get_connection() as conn:
            cursor = conn.cursor()
            
            try:
                # Get existing columns
                if self.db_type == 'sqlite':
                    query = "PRAGMA table_info(requests);"
                    cursor.execute(query)
                    existing_columns = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    query = """
                        SELECT column_name FROM information_schema.columns
                        WHERE table_name = 'requests';
                    """
                    cursor.execute(query)
                    existing_columns = {row[0] for row in cursor.fetchall()}
                elif self.db_type in ['mysql', 'mariadb']:
                    query = "SHOW COLUMNS FROM requests;"
                    cursor.execute(query)
                    existing_columns = {row[0] for row in cursor.fetchall()}
                else:
                    self.logger.warning(f"Unsupported DB type for column check: {self.db_type}")
                    return

                # Add missing user_id column
                if 'user_id' not in existing_columns:
                    self.logger.debug("Adding column user_id...")
                    cursor.execute("ALTER TABLE requests ADD COLUMN user_id TEXT;")
                    conn.commit()

                # Add missing is_anime column
                if 'is_anime' not in existing_columns:
                    self.logger.debug("Adding column is_anime...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE requests ADD COLUMN is_anime TINYINT(1) DEFAULT 0;")
                    elif self.db_type == 'postgres':
                        cursor.execute("ALTER TABLE requests ADD COLUMN is_anime BOOLEAN DEFAULT FALSE;")
                    else:
                        cursor.execute("ALTER TABLE requests ADD COLUMN is_anime BOOLEAN DEFAULT 0;")
                    conn.commit()

                    
                # Add missing rationale column
                if 'rationale' not in existing_columns:
                    self.logger.debug("Adding column rationale...")
                    cursor.execute("ALTER TABLE requests ADD COLUMN rationale TEXT;")
                    conn.commit()

                # Add missing source_origin column
                if 'source_origin' not in existing_columns:
                    self.logger.debug("Adding column source_origin...")
                    cursor.execute("ALTER TABLE requests ADD COLUMN source_origin TEXT;")
                    conn.commit()
                    
            except Exception as e:
                self.logger.error(f"Failed to add missing columns to requests: {e}")
                raise DatabaseError(
                    error=f"Column addition failed: {str(e)}",
                    db_type=self.db_type
                )

        # Check and add missing columns to auth_users table
        self._migrate_auth_users_table()

        # Check and add missing columns to user_media_profiles table
        self._migrate_user_media_profiles_table()

        # Check and add missing columns to discover_jobs table
        self._migrate_discover_jobs_table()

        # Add the AUTH V2 device-code and refresh-token fields to installations
        # created by an earlier Simkl build.
        self._migrate_simkl_auth_tables()

        # Migrate 'viewer' role to 'user' for all existing accounts
        self._migrate_viewer_role_to_user()

    def _migrate_simkl_auth_tables(self):
        """Add the persisted fields required by Simkl AUTH V2."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                if self.db_type == 'sqlite':
                    cursor.execute("PRAGMA table_info(simkl_account_links)")
                    link_columns = {row[1] for row in cursor.fetchall()}
                    cursor.execute("PRAGMA table_info(simkl_oauth_tokens)")
                    token_columns = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    cursor.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'simkl_account_links'"
                    )
                    link_columns = {row[0] for row in cursor.fetchall()}
                    cursor.execute(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'simkl_oauth_tokens'"
                    )
                    token_columns = {row[0] for row in cursor.fetchall()}
                else:
                    cursor.execute("SHOW COLUMNS FROM simkl_account_links")
                    link_columns = {row[0] for row in cursor.fetchall()}
                    cursor.execute("SHOW COLUMNS FROM simkl_oauth_tokens")
                    token_columns = {row[0] for row in cursor.fetchall()}

                if 'pending_device_code' not in link_columns:
                    cursor.execute(
                        "ALTER TABLE simkl_account_links ADD COLUMN pending_device_code TEXT"
                    )
                if 'pending_code_verifier' not in link_columns:
                    cursor.execute(
                        "ALTER TABLE simkl_account_links ADD COLUMN pending_code_verifier TEXT"
                    )
                if 'refresh_token' not in token_columns:
                    cursor.execute(
                        "ALTER TABLE simkl_oauth_tokens ADD COLUMN refresh_token TEXT"
                    )
                conn.commit()
        except Exception as exc:
            self.logger.error("Could not migrate Simkl AUTH V2 columns: %s", exc)
            raise DatabaseError(error=f"Simkl column migration failed: {exc}", db_type=self.db_type) from exc

    def _migrate_viewer_role_to_user(self):
        """Migrate any existing auth_users with role='viewer' to role='user'."""
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
                cursor.execute(
                    f"UPDATE auth_users SET role = {ph} WHERE role = {ph}",
                    ('user', 'viewer'),
                )
                affected = cursor.rowcount
                conn.commit()
                if affected:
                    self.logger.info(
                        "Migrated %d auth_user(s) from role 'viewer' to 'user'.", affected
                    )
        except Exception as e:
            self.logger.error("Could not migrate viewer roles: %s", e)
            raise DatabaseError(error=f"Viewer role migration failed: {e}", db_type=self.db_type) from e

    def _migrate_auth_users_table(self):
        """Add missing columns to auth_users table for RBAC permissions."""
        self.logger.debug("Checking for missing columns in auth_users table...")

        with self.get_connection() as conn:
            cursor = conn.cursor()

            try:
                # Get existing columns
                if self.db_type == 'sqlite':
                    query = "PRAGMA table_info(auth_users);"
                    cursor.execute(query)
                    existing_columns = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    query = """
                        SELECT column_name FROM information_schema.columns
                        WHERE table_name = 'auth_users';
                    """
                    cursor.execute(query)
                    existing_columns = {row[0] for row in cursor.fetchall()}
                elif self.db_type in ['mysql', 'mariadb']:
                    query = "SHOW COLUMNS FROM auth_users;"
                    cursor.execute(query)
                    existing_columns = {row[0] for row in cursor.fetchall()}
                else:
                    self.logger.warning(f"Unsupported DB type for column check: {self.db_type}")
                    return

                # Add missing can_manage_ai column
                if 'can_manage_ai' not in existing_columns:
                    self.logger.info("Adding column can_manage_ai to auth_users...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE auth_users ADD COLUMN can_manage_ai TINYINT(1) DEFAULT 0;")
                    elif self.db_type == 'postgres':
                        cursor.execute("ALTER TABLE auth_users ADD COLUMN can_manage_ai SMALLINT DEFAULT 0;")
                    else:
                        cursor.execute("ALTER TABLE auth_users ADD COLUMN can_manage_ai INTEGER DEFAULT 0;")
                    conn.commit()

                # Add missing visible_tabs column
                if 'visible_tabs' not in existing_columns:
                    self.logger.info("Adding column visible_tabs to auth_users...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE auth_users ADD COLUMN visible_tabs VARCHAR(255) DEFAULT 'requests,jobs,profile';")
                    else:
                        cursor.execute("ALTER TABLE auth_users ADD COLUMN visible_tabs TEXT DEFAULT 'requests,jobs,profile';")
                    conn.commit()
                if 'seer_user_id' not in existing_columns:
                    cursor.execute("ALTER TABLE auth_users ADD COLUMN seer_user_id INTEGER")
                    conn.commit()
                # Display language for titles and overviews (NULL = the default).
                if 'language' not in existing_columns:
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE auth_users ADD COLUMN language VARCHAR(16)")
                    else:
                        cursor.execute("ALTER TABLE auth_users ADD COLUMN language TEXT")
                    conn.commit()
                # Personal "ready to watch" notification destination (JSON), kept with the
                # account so it is private, removed with it and never in config exports.
                if 'notify_config' not in existing_columns:
                    cursor.execute("ALTER TABLE auth_users ADD COLUMN notify_config TEXT")
                    conn.commit()
                # Whether other accounts may include this person in a group AI Search.
                if 'ai_search_shareable' not in existing_columns:
                    cursor.execute("ALTER TABLE auth_users ADD COLUMN ai_search_shareable INTEGER NOT NULL DEFAULT 1")
                    conn.commit()
                # Per-user "ask me to rate what I watched" settings (JSON), see RatingPromptMixin.
                if 'rating_prompt_config' not in existing_columns:
                    cursor.execute("ALTER TABLE auth_users ADD COLUMN rating_prompt_config TEXT")
                    conn.commit()
                # Monotonic counter bumped with every change of where rating prompts are delivered; never reset.
                if 'rating_prompt_generation' not in existing_columns:
                    cursor.execute("ALTER TABLE auth_users ADD COLUMN rating_prompt_generation INTEGER NOT NULL DEFAULT 0")
                    conn.commit()
                # Prompts claimed before delivery generations existed belong to generation 0.
                cursor.execute("SELECT * FROM rating_prompts WHERE 1=0")
                prompt_columns = [col[0] for col in cursor.description]
                # MySQL requires even an empty result set to be consumed before reuse or close.
                cursor.fetchall()
                if 'generation' not in prompt_columns:
                    cursor.execute("ALTER TABLE rating_prompts ADD COLUMN generation INTEGER NOT NULL DEFAULT 0")
                    conn.commit()

            except Exception as e:
                self.logger.error(f"Failed to migrate auth_users table: {e}")
                raise DatabaseError(error=f"auth_users migration failed: {e}", db_type=self.db_type) from e

    def _migrate_user_media_profiles_table(self):
        """
        Add the ``verified`` flag to media profile links.

        Existing links start unverified: nothing recorded whether an admin
        assigned them or a user picked them, and only a verified link may make
        someone the owner of suggestions.  Relinking (by an admin, or with the
        media account's credentials) verifies them.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            try:
                if self.db_type == 'sqlite':
                    cursor.execute("PRAGMA table_info(user_media_profiles)")
                    columns = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    cursor.execute("SELECT column_name FROM information_schema.columns "
                                   "WHERE table_name='user_media_profiles'")
                    columns = {row[0] for row in cursor.fetchall()}
                else:
                    cursor.execute("SHOW COLUMNS FROM user_media_profiles")
                    columns = {row[0] for row in cursor.fetchall()}
                if 'verified' not in columns:
                    self.logger.info("Adding column verified to user_media_profiles...")
                    cursor.execute("ALTER TABLE user_media_profiles ADD COLUMN verified INTEGER NOT NULL DEFAULT 0")
                    conn.commit()
            except Exception as e:
                self.logger.error(f"Failed to migrate user_media_profiles table: {e}")
                raise DatabaseError(error=f"user_media_profiles migration failed: {e}", db_type=self.db_type) from e

    def _migrate_discover_jobs_table(self):
        """Add missing columns to discover_jobs table for job type support."""
        self.logger.debug("Checking for missing columns in discover_jobs table...")

        with self.get_connection() as conn:
            cursor = conn.cursor()

            try:
                mysql_column_types = {}
                # Get existing columns
                if self.db_type == 'sqlite':
                    query = "PRAGMA table_info(discover_jobs);"
                    cursor.execute(query)
                    existing_columns = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    query = """
                        SELECT column_name FROM information_schema.columns
                        WHERE table_name = 'discover_jobs';
                    """
                    cursor.execute(query)
                    existing_columns = {row[0] for row in cursor.fetchall()}
                elif self.db_type in ['mysql', 'mariadb']:
                    query = "SHOW COLUMNS FROM discover_jobs;"
                    cursor.execute(query)
                    column_rows = cursor.fetchall()
                    existing_columns = {row[0] for row in column_rows}
                    mysql_column_types = {
                        row[0]: str(row[1]).lower() for row in column_rows
                    }
                else:
                    self.logger.warning(f"Unsupported DB type for column check: {self.db_type}")
                    return

                # Older MySQL/MariaDB schemas mapped filters from TEXT to
                # VARCHAR(512), which is too small for current job filter JSON.
                if (
                    self.db_type in ['mysql', 'mariadb']
                    and 'filters' in existing_columns
                    and mysql_column_types.get('filters') != 'longtext'
                ):
                    self.logger.info(
                        "Expanding discover_jobs.filters to LONGTEXT..."
                    )
                    cursor.execute(
                        "ALTER TABLE discover_jobs "
                        "MODIFY COLUMN filters LONGTEXT NOT NULL;"
                    )
                    conn.commit()

                # Add missing job_type column
                if 'job_type' not in existing_columns:
                    self.logger.info("Adding column job_type to discover_jobs...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN job_type VARCHAR(50) NOT NULL DEFAULT 'discover';")
                    else:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN job_type TEXT NOT NULL DEFAULT 'discover';")
                    conn.commit()

                # Add missing user_ids column (for recommendation jobs)
                if 'user_ids' not in existing_columns:
                    self.logger.info("Adding column user_ids to discover_jobs...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN user_ids VARCHAR(512);")
                    else:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN user_ids TEXT;")
                    conn.commit()

                # Add missing is_system column (for system-managed jobs from config)
                if 'is_system' not in existing_columns:
                    self.logger.info("Adding column is_system to discover_jobs...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN is_system TINYINT(1) DEFAULT 0;")
                    else:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN is_system INTEGER DEFAULT 0;")
                    conn.commit()
                # Add missing owner_id column for RBAC
                if 'owner_id' not in existing_columns:
                    self.logger.info("Adding column owner_id to discover_jobs for job ownership...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN owner_id INTEGER;")
                    else:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN owner_id INTEGER;")
                    conn.commit()
                    
                    # Set default owner_id to primary admin for existing jobs
                    try:
                        ph = self._ph()
                        # Get the first admin user ID
                        cursor.execute(
                            f"SELECT id FROM auth_users WHERE role = {ph} ORDER BY id LIMIT 1",
                            ('admin',)
                        )
                        admin_row = cursor.fetchone()
                        if admin_row:
                            admin_id = admin_row[0]
                            cursor.execute(
                                f"UPDATE discover_jobs SET owner_id = {ph} WHERE owner_id IS NULL",
                                (admin_id,)
                            )
                            conn.commit()
                            self.logger.info(f"Set default owner_id to admin (ID: {admin_id}) for existing jobs")
                    except Exception as e:
                        self.logger.warning(f"Could not set default owner_id: {e}")

                # Add missing pause_if_pending_requests column
                if 'pause_if_pending_requests' not in existing_columns:
                    self.logger.info("Adding column pause_if_pending_requests to discover_jobs...")
                    if self.db_type in ['mysql', 'mariadb']:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN pause_if_pending_requests TINYINT(1) DEFAULT 0;")
                    elif self.db_type == 'postgres':
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN pause_if_pending_requests SMALLINT DEFAULT 0;")
                    else:
                        cursor.execute("ALTER TABLE discover_jobs ADD COLUMN pause_if_pending_requests INTEGER DEFAULT 0;")
                    conn.commit()

                additions = {
                    'prevent_suggestions_if_unwatched': (
                        "TINYINT(1) DEFAULT 0" if self.db_type in ['mysql', 'mariadb'] else
                        "SMALLINT DEFAULT 0" if self.db_type == 'postgres' else "INTEGER DEFAULT 0"
                    ),
                    'unwatched_suggestion_days': "INTEGER DEFAULT 7",
                    'delivery_mode': ("VARCHAR(20) NOT NULL DEFAULT 'inherit'" if self.db_type in ['mysql', 'mariadb'] else "TEXT NOT NULL DEFAULT 'inherit'"),
                    'seer_identity_mode': ("VARCHAR(30) NOT NULL DEFAULT 'technical_user'" if self.db_type in ['mysql', 'mariadb'] else "TEXT NOT NULL DEFAULT 'technical_user'"),
                    'request_profiles': "TEXT",
                    'approval_pause_mode': ("VARCHAR(20) NOT NULL DEFAULT 'inherit'" if self.db_type in ['mysql', 'mariadb'] else "TEXT NOT NULL DEFAULT 'inherit'"),
                    'max_requests_per_user': "INTEGER NOT NULL DEFAULT 0",
                    'request_limit_window_hours': "INTEGER NOT NULL DEFAULT 24",
                    'max_pending_approvals_per_user': "INTEGER NOT NULL DEFAULT 0",
                }
                for column, definition in additions.items():
                    if column not in existing_columns:
                        cursor.execute(f"ALTER TABLE discover_jobs ADD COLUMN {column} {definition};")
                conn.commit()

                # Keep the existing delivery queue and add approval metadata in place.
                if self.db_type == 'sqlite':
                    cursor.execute("PRAGMA table_info(pending_requests)")
                    pending_columns = {row[1] for row in cursor.fetchall()}
                elif self.db_type == 'postgres':
                    cursor.execute("SELECT column_name FROM information_schema.columns WHERE table_name='pending_requests'")
                    pending_columns = {row[0] for row in cursor.fetchall()}
                else:
                    cursor.execute("SHOW COLUMNS FROM pending_requests")
                    pending_columns = {row[0] for row in cursor.fetchall()}
                for column, definition in {
                    'job_id': 'INTEGER', 'owner_id': 'INTEGER',
                    'execution_id': 'INTEGER',
                    'decided_at': 'TIMESTAMP', 'decided_by': 'INTEGER',
                    'last_error': 'TEXT',
                }.items():
                    if column not in pending_columns:
                        cursor.execute(f"ALTER TABLE pending_requests ADD COLUMN {column} {definition}")
                conn.commit()

            except Exception as e:
                self.logger.error(f"Failed to migrate discover_jobs table: {e}")
                raise DatabaseError(error=f"discover_jobs migration failed: {e}", db_type=self.db_type) from e

    # ------------------------------------------------------------------
    # Integrations helpers
    # ------------------------------------------------------------------
