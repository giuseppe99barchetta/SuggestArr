"""
Repository for discover jobs and job execution history.
Provides CRUD operations for the discover_jobs and job_execution_history tables.
"""
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from api_service.config.logger_manager import LoggerManager
from api_service.db.cascading_delete import delete_cascading
from api_service.db.database_manager import DatabaseManager


class JobRepository:
    """Repository for managing discover jobs and their execution history."""

    def __init__(self):
        """Initialize the job repository."""
        self.logger = LoggerManager.get_logger(self.__class__.__name__)
        self.db = DatabaseManager()

    def list_scan_offset(self, job_id, source_key):
        ph = '?' if self.db.db_type == 'sqlite' else '%s'
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f'SELECT scan_offset FROM job_list_state WHERE job_id={ph} AND source_key={ph}',
                           (job_id, source_key))
            row = cursor.fetchone()
            return int(row[0]) if row else 0

    def claim_list_scan(self, job_id, source_key):
        """One expiring DB lease per job, including manual and replacement runs."""
        ph = '?' if self.db.db_type == 'sqlite' else '%s'
        token = uuid.uuid4().hex
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        insert = f'INSERT INTO job_list_state(job_id,source_key) VALUES({ph},{ph})'
        if self.db.db_type in ('mysql', 'mariadb'):
            insert = insert.replace('INSERT INTO', 'INSERT IGNORE INTO')
        else:
            insert += ' ON CONFLICT (job_id) DO NOTHING'
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(insert, (job_id, source_key))
            cursor.execute(
                f'UPDATE job_list_state SET scan_offset=CASE WHEN source_key={ph} THEN scan_offset ELSE 0 END,'
                f'source_key={ph},lease_token={ph},lease_until={ph} WHERE job_id={ph} '
                f'AND (lease_token IS NULL OR lease_until < {ph})',
                (source_key, source_key, token, now + timedelta(minutes=10), job_id, now))
            claimed = cursor.rowcount == 1
            conn.commit()
        return token if claimed else None

    def checkpoint_list_scan(self, job_id, token, offset, release=False):
        ph = '?' if self.db.db_type == 'sqlite' else '%s'
        until = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(minutes=10)
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f'UPDATE job_list_state SET scan_offset={ph},lease_token={ph},lease_until={ph} '
                           f'WHERE job_id={ph} AND lease_token={ph}',
                           (offset, None if release else token, None if release else until, job_id, token))
            changed = cursor.rowcount == 1
            if not changed and not release:
                # MySQL reports zero when the second-resolution heartbeat is unchanged.
                cursor.execute(f'SELECT 1 FROM job_list_state WHERE job_id={ph} AND lease_token={ph}',
                               (job_id, token))
                changed = cursor.fetchone() is not None
            conn.commit()
        return changed

    def get_all_jobs(self) -> List[Dict[str, Any]]:
        """
        Retrieve all jobs from the database.

        Returns:
            List of job dictionaries with parsed filters.
        """
        self.logger.debug("Retrieving all jobs")

        query = """
            SELECT id, name, job_type, enabled, media_type, filters, schedule_type,
                   schedule_value, max_results, user_ids, is_system, owner_id,
                   pause_if_pending_requests, prevent_suggestions_if_unwatched,
                   unwatched_suggestion_days, created_at, updated_at
                   , delivery_mode, seer_identity_mode, request_profiles, approval_pause_mode,
                   max_requests_per_user, request_limit_window_hours,
                   max_pending_approvals_per_user
            FROM discover_jobs
            ORDER BY is_system DESC, created_at DESC
        """

        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query)
            rows = cursor.fetchall()

            jobs = []
            for row in rows:
                job = self._row_to_job_dict(row)
                jobs.append(job)

            return jobs

    def get_job(self, job_id: int) -> Optional[Dict[str, Any]]:
        """
        Retrieve a single job by ID.

        Args:
            job_id: The ID of the job to retrieve.

        Returns:
            Job dictionary or None if not found.
        """
        self.logger.debug(f"Retrieving job with ID: {job_id}")

        query = """
            SELECT id, name, job_type, enabled, media_type, filters, schedule_type,
                   schedule_value, max_results, user_ids, is_system, owner_id,
                   pause_if_pending_requests, prevent_suggestions_if_unwatched,
                   unwatched_suggestion_days, created_at, updated_at
                   , delivery_mode, seer_identity_mode, request_profiles, approval_pause_mode,
                   max_requests_per_user, request_limit_window_hours,
                   max_pending_approvals_per_user
            FROM discover_jobs
            WHERE id = ?
        """
        params = (job_id,)

        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            if self.db.db_type in ['mysql', 'postgres']:
                query = query.replace("?", "%s")

            cursor.execute(query, params)
            row = cursor.fetchone()

            if row:
                return self._row_to_job_dict(row)
            return None

    def get_enabled_jobs(self) -> List[Dict[str, Any]]:
        """
        Retrieve all enabled jobs.

        Returns:
            List of enabled job dictionaries.
        """
        self.logger.debug("Retrieving all enabled jobs")

        query = """
            SELECT id, name, job_type, enabled, media_type, filters, schedule_type,
                   schedule_value, max_results, user_ids, is_system, owner_id,
                   pause_if_pending_requests, prevent_suggestions_if_unwatched,
                   unwatched_suggestion_days, created_at, updated_at
                   , delivery_mode, seer_identity_mode, request_profiles, approval_pause_mode,
                   max_requests_per_user, request_limit_window_hours,
                   max_pending_approvals_per_user
            FROM discover_jobs
            WHERE enabled = 1
            ORDER BY is_system DESC, created_at DESC
        """

        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query)
            rows = cursor.fetchall()

            jobs = []
            for row in rows:
                job = self._row_to_job_dict(row)
                jobs.append(job)

            return jobs

    def create_job(self, job_data: Dict[str, Any]) -> int:
        """
        Create a new job (discover or recommendation).

        Args:
            job_data: Dictionary containing job details:
                - name: Job name
                - job_type: 'discover' or 'recommendation' (default: 'discover')
                - media_type: 'movie', 'tv', or 'both'
                - filters: Dictionary of TMDb filters
                - schedule_type: 'preset' or 'cron'
                - schedule_value: Schedule value (e.g., 'daily', '0 0 * * *')
                - max_results: Maximum results to fetch (optional, default 20)
                - user_ids: List of user IDs to monitor (for recommendation jobs)
                - enabled: Whether job is enabled (optional, default True)
                - owner_id: ID of the user who owns this job (optional)

        Returns:
            ID of the created job.
        """
        self.logger.debug(f"Creating new job: {job_data.get('name')} (type: {job_data.get('job_type', 'discover')})")

        filters_json = json.dumps(job_data.get('filters', {}))
        enabled = 1 if job_data.get('enabled', True) else 0
        max_results = job_data.get('max_results', 20)
        job_type = job_data.get('job_type', 'discover')
        user_ids = json.dumps(job_data.get('user_ids', [])) if job_data.get('user_ids') else None
        is_system = 1 if job_data.get('is_system', False) else 0
        owner_id = job_data.get('owner_id')
        pause_if_pending_requests = 1 if job_data.get('pause_if_pending_requests', False) else 0
        prevent_unwatched = 1 if job_data.get('prevent_suggestions_if_unwatched', False) else 0
        unwatched_days = int(job_data.get('unwatched_suggestion_days', 7))
        delivery_mode = job_data.get('delivery_mode', 'inherit')
        identity_mode = job_data.get('seer_identity_mode', 'technical_user')
        request_profiles = json.dumps(job_data.get('request_profiles') or {})
        approval_pause_mode = job_data.get('approval_pause_mode', 'inherit')
        max_requests_per_user = int(job_data.get('max_requests_per_user', 0))
        request_limit_window_hours = int(job_data.get('request_limit_window_hours', 24))
        max_pending_approvals_per_user = int(job_data.get('max_pending_approvals_per_user', 0))

        query = """
            INSERT INTO discover_jobs (name, job_type, enabled, media_type, filters,
                                       schedule_type, schedule_value, max_results, user_ids,
                                       is_system, owner_id, pause_if_pending_requests,
                                       prevent_suggestions_if_unwatched, unwatched_suggestion_days,
                                       delivery_mode, seer_identity_mode, request_profiles,
                                       approval_pause_mode, max_requests_per_user,
                                       request_limit_window_hours, max_pending_approvals_per_user)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        params = (
            job_data['name'],
            job_type,
            enabled,
            job_data['media_type'],
            filters_json,
            job_data['schedule_type'],
            job_data['schedule_value'],
            max_results,
            user_ids,
            is_system,
            owner_id,
            pause_if_pending_requests,
            prevent_unwatched,
            unwatched_days, delivery_mode, identity_mode, request_profiles, approval_pause_mode,
            max_requests_per_user, request_limit_window_hours, max_pending_approvals_per_user
        )

        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            if self.db.db_type == 'mysql':
                query = query.replace("?", "%s")
            elif self.db.db_type == 'postgres':
                query = query.replace("?", "%s")
                query += " RETURNING id"

            cursor.execute(query, params)
            conn.commit()

            if self.db.db_type == 'postgres':
                result = cursor.fetchone()
                job_id = result[0]
            else:
                job_id = cursor.lastrowid

            self.logger.info(f"Created discover job with ID: {job_id}")
            return job_id

    def update_job(self, job_id: int, job_data: Dict[str, Any]) -> bool:
        """
        Update an existing discover job.

        Args:
            job_id: ID of the job to update.
            job_data: Dictionary of fields to update.

        Returns:
            True if job was updated, False if not found.
        """
        self.logger.debug(f"Updating discover job ID: {job_id}")

        # Build dynamic update query
        update_fields = []
        params = []

        if 'name' in job_data:
            update_fields.append("name = ?")
            params.append(job_data['name'])

        if 'enabled' in job_data:
            update_fields.append("enabled = ?")
            params.append(1 if job_data['enabled'] else 0)

        if 'media_type' in job_data:
            update_fields.append("media_type = ?")
            params.append(job_data['media_type'])

        if 'filters' in job_data:
            update_fields.append("filters = ?")
            params.append(json.dumps(job_data['filters']))

        if 'schedule_type' in job_data:
            update_fields.append("schedule_type = ?")
            params.append(job_data['schedule_type'])

        if 'schedule_value' in job_data:
            update_fields.append("schedule_value = ?")
            params.append(job_data['schedule_value'])

        if 'max_results' in job_data:
            update_fields.append("max_results = ?")
            params.append(job_data['max_results'])

        if 'job_type' in job_data:
            update_fields.append("job_type = ?")
            params.append(job_data['job_type'])

        if 'user_ids' in job_data:
            update_fields.append("user_ids = ?")
            params.append(json.dumps(job_data['user_ids']) if job_data['user_ids'] else None)

        if 'pause_if_pending_requests' in job_data:
            update_fields.append("pause_if_pending_requests = ?")
            params.append(1 if job_data['pause_if_pending_requests'] else 0)

        if 'prevent_suggestions_if_unwatched' in job_data:
            update_fields.append("prevent_suggestions_if_unwatched = ?")
            params.append(1 if job_data['prevent_suggestions_if_unwatched'] else 0)

        if 'unwatched_suggestion_days' in job_data:
            update_fields.append("unwatched_suggestion_days = ?")
            params.append(int(job_data['unwatched_suggestion_days']))

        for field in ('max_requests_per_user', 'request_limit_window_hours',
                      'max_pending_approvals_per_user'):
            if field in job_data:
                update_fields.append(f"{field} = ?")
                params.append(int(job_data[field]))

        for field in ('delivery_mode', 'seer_identity_mode', 'approval_pause_mode'):
            if field in job_data:
                update_fields.append(f"{field} = ?")
                params.append(job_data[field])
        if 'request_profiles' in job_data:
            update_fields.append("request_profiles = ?")
            params.append(json.dumps(job_data['request_profiles'] or {}))

        if not update_fields:
            self.logger.warning("No fields to update for job ID: %d", job_id)
            return False

        update_fields.append("updated_at = CURRENT_TIMESTAMP")
        params.append(job_id)

        query = f"""
            UPDATE discover_jobs
            SET {', '.join(update_fields)}
            WHERE id = ?
        """

        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            if self.db.db_type in ['mysql', 'postgres']:
                query = query.replace("?", "%s")

            cursor.execute(query, tuple(params))
            conn.commit()

            updated = cursor.rowcount > 0
            if updated:
                self.logger.info(f"Updated discover job ID: {job_id}")
            else:
                self.logger.warning(f"No job found with ID: {job_id}")

            return updated

    def toggle_job(self, job_id: int, enabled: bool) -> bool:
        """
        Enable or disable a discover job.

        Args:
            job_id: ID of the job to toggle.
            enabled: True to enable, False to disable.

        Returns:
            True if job was updated, False if not found.
        """
        self.logger.debug(f"Toggling job ID {job_id} to enabled={enabled}")
        return self.update_job(job_id, {'enabled': enabled})

    def log_execution_start(self, job_id: int) -> int:
        """
        Log the start of a job execution.

        Args:
            job_id: ID of the job being executed.

        Returns:
            ID of the execution history record.
        """
        self.logger.debug(f"Logging execution start for job ID: {job_id}")

        query = """
            INSERT INTO job_execution_history (job_id, started_at, status)
            VALUES (?, ?, ?)
        """
        params = (job_id, datetime.now().isoformat(), 'running')

        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            if self.db.db_type == 'mysql':
                query = query.replace("?", "%s")
            elif self.db.db_type == 'postgres':
                query = query.replace("?", "%s")
                query += " RETURNING id"

            cursor.execute(query, params)
            conn.commit()

            if self.db.db_type == 'postgres':
                result = cursor.fetchone()
                exec_id = result[0]
            else:
                exec_id = cursor.lastrowid

            self.logger.debug(f"Created execution history record ID: {exec_id}")
            return exec_id

    def create_queued_execution(self, job_id: int, trigger: str, initiated_by_user_id=None, api_key_id=None) -> int:
        """Create the one history row owned by an asynchronously queued run."""
        query = """INSERT INTO job_execution_history (job_id, started_at, status, trigger_source,
                   initiated_by_user_id, api_key_id, queued_at) VALUES (?, ?, ?, ?, ?, ?, ?)"""
        now = datetime.now().isoformat()
        params = (job_id, now, 'queued', trigger, initiated_by_user_id, api_key_id, now)
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            if self.db.db_type in ('mysql', 'mariadb', 'postgres'):
                query = query.replace('?', '%s')
            if self.db.db_type == 'postgres':
                cursor.execute(query + ' RETURNING id', params)
                execution_id = cursor.fetchone()[0]
            else:
                cursor.execute(query, params)
                execution_id = cursor.lastrowid
            conn.commit()
        return int(execution_id)

    def mark_execution_running(self, execution_id: int) -> None:
        query = 'UPDATE job_execution_history SET status = ?, started_at = ? WHERE id = ?'
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            if self.db.db_type in ('mysql', 'mariadb', 'postgres'):
                query = query.replace('?', '%s')
            cursor.execute(query, ('running', datetime.now().isoformat(), execution_id))
            conn.commit()

    _HISTORY_SELECT = (
        "SELECT h.id, h.job_id, h.started_at, h.finished_at, h.status, h.results_count, h.requested_count, "
        "h.error_message, j.name as job_name, h.trigger_source "
        "FROM job_execution_history h JOIN discover_jobs j ON h.job_id = j.id"
    )

    def _placeholders(self, query: str) -> str:
        """Use the %s placeholder style of MySQL/MariaDB/PostgreSQL; SQLite keeps ?."""
        return query.replace('?', '%s') if self.db.db_type in ('mysql', 'mariadb', 'postgres') else query

    def get_execution(self, execution_id: int) -> Optional[Dict[str, Any]]:
        """Return one run by id, however old it is.

        Args:
            execution_id: ID of the execution history record.

        Returns:
            History dictionary, or None when no such run exists.
        """
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(self._placeholders(f"{self._HISTORY_SELECT} WHERE h.id = ?"), (execution_id,))
            row = cursor.fetchone()
        return self._row_to_history_dict(row) if row else None

    def list_executions(self, job_id: Optional[int] = None, status: Optional[str] = None,
                        owner_id: Optional[int] = None, limit: int = 25, offset: int = 0):
        """Return one page of runs, newest first, filtered and counted in SQL.

        Args:
            job_id: Only runs of this job.
            status: Only runs with this status.
            owner_id: Only runs of jobs owned by this account (regular users); None means all jobs.
            limit: Page size.
            offset: Rows to skip.

        Returns:
            Tuple ``(rows, total)``: the page of history dictionaries and the number of matching runs.
        """
        clauses, params = [], []
        for condition, value in (("h.job_id = ?", job_id), ("h.status = ?", status), ("j.owner_id = ?", owner_id)):
            if value is not None:
                clauses.append(condition)
                params.append(value)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(self._placeholders(
                f"SELECT COUNT(*) FROM job_execution_history h JOIN discover_jobs j ON h.job_id = j.id{where}"),
                tuple(params))
            total = cursor.fetchone()[0]
            cursor.execute(self._placeholders(
                f"{self._HISTORY_SELECT}{where} ORDER BY h.started_at DESC, h.id DESC LIMIT ? OFFSET ?"),
                (*params, limit, offset))
            rows = [self._row_to_history_dict(row) for row in cursor.fetchall()]
        return rows, total

    def get_execution_deliveries(self, execution_id: int) -> List[Dict[str, Any]]:
        """Return credential-free Seer queue items produced by one job run."""
        query = ("SELECT id, execution_id, job_id, status, retry_count, last_attempt_at, "
                 "next_attempt_at, last_error, created_at FROM pending_requests "
                 "WHERE execution_id = ? ORDER BY id ASC")
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            if self.db.db_type in ('mysql', 'mariadb', 'postgres'):
                query = query.replace('?', '%s')
            cursor.execute(query, (execution_id,))
            columns = [column[0] for column in cursor.description]
            return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def log_execution_end(
        self,
        exec_id: int,
        status: str,
        results_count: int = 0,
        requested_count: int = 0,
        error_message: Optional[str] = None
    ) -> None:
        """
        Log the end of a job execution.

        Args:
            exec_id: ID of the execution history record.
            status: Final status ('completed' or 'failed').
            results_count: Number of results found.
            requested_count: Number of items requested to Seer.
            error_message: Error message if failed.
        """
        self.logger.debug(f"Logging execution end for record ID: {exec_id}, status: {status}")

        query = """
            UPDATE job_execution_history
            SET finished_at = ?, status = ?, results_count = ?,
                requested_count = ?, error_message = ?
            WHERE id = ?
        """
        params = (
            datetime.now().isoformat(),
            status,
            results_count,
            requested_count,
            error_message,
            exec_id
        )

        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            if self.db.db_type in ['mysql', 'postgres']:
                query = query.replace("?", "%s")

            cursor.execute(query, params)
            conn.commit()

            self.logger.debug(f"Updated execution history record ID: {exec_id}")

    def finish_execution_if_open(self, exec_id: int, status: str, error_message: Optional[str] = None) -> None:
        """Close a history row only if it is still running or queued.

        Used when an executor failed before it could write its own end record, so the row never stays
        ``running`` forever, without overwriting a row the executor already finished.

        Args:
            exec_id: ID of the execution history record.
            status: Final status, normally 'failed'.
            error_message: Short reason.
        """
        placeholder = '%s' if self.db.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        query = (f"UPDATE job_execution_history SET finished_at = {placeholder}, status = {placeholder}, "
                 f"error_message = {placeholder} WHERE id = {placeholder} AND status IN ('running', 'queued')")
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, (datetime.now().isoformat(), status, error_message, exec_id))
            conn.commit()

    def fail_interrupted_executions(self) -> int:
        """Close every run still open, at start-up: runs live in the server process, so none survived.

        ``finished_at`` stays empty: when they stopped is unknown, and it can be months ago after an upgrade.

        Returns:
            Number of history rows closed.
        """
        query = self._placeholders(
            "UPDATE job_execution_history SET status = 'failed', error_message = ? "
            "WHERE status IN ('running', 'queued')")
        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, ('Interrupted by a restart.',))
            closed = cursor.rowcount
            conn.commit()
        return closed

    def get_job_history(self, job_id: int, limit: int = 50) -> List[Dict[str, Any]]:
        """
        Retrieve execution history for a specific job.

        Args:
            job_id: ID of the job.
            limit: Maximum number of records to return.

        Returns:
            List of execution history dictionaries.
        """
        self.logger.debug(f"Retrieving history for job ID: {job_id}, limit: {limit}")

        query = """
            SELECT h.id, h.job_id, h.started_at, h.finished_at, h.status,
                   h.results_count, h.requested_count, h.error_message,
                   j.name as job_name, h.trigger_source
            FROM job_execution_history h
            JOIN discover_jobs j ON h.job_id = j.id
            WHERE h.job_id = ?
            ORDER BY h.started_at DESC
            LIMIT ?
        """
        params = (job_id, limit)

        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            if self.db.db_type in ['mysql', 'postgres']:
                query = query.replace("?", "%s")

            cursor.execute(query, params)
            rows = cursor.fetchall()

            history = []
            for row in rows:
                history.append(self._row_to_history_dict(row))

            return history

    def get_recent_history(self, limit: int = 100, owner_id: Optional[int] = None) -> List[Dict[str, Any]]:
        """
        Retrieve recent execution history across all jobs.

        Args:
            limit: Maximum number of records to return.
            owner_id: When given, only runs of jobs owned by this account. The filter
                runs before the LIMIT, so an owner's older runs are not crowded out
                by newer runs of other people's jobs.

        Returns:
            List of execution history dictionaries.
        """
        self.logger.debug(f"Retrieving recent history, limit: {limit}")

        owner_clause = "WHERE j.owner_id = ?" if owner_id is not None else ""
        query = f"""
            SELECT h.id, h.job_id, h.started_at, h.finished_at, h.status,
                   h.results_count, h.requested_count, h.error_message,
                   j.name as job_name, h.trigger_source
            FROM job_execution_history h
            JOIN discover_jobs j ON h.job_id = j.id
            {owner_clause}
            ORDER BY h.started_at DESC
            LIMIT ?
        """
        params = (limit,) if owner_id is None else (owner_id, limit)

        with self.db.get_connection() as conn:
            cursor = conn.cursor()

            if self.db.db_type in ['mysql', 'postgres']:
                query = query.replace("?", "%s")

            cursor.execute(query, params)
            rows = cursor.fetchall()

            history = []
            for row in rows:
                history.append(self._row_to_history_dict(row))

            return history

    def _row_to_job_dict(self, row) -> Dict[str, Any]:
        """
        Convert a database row to a job dictionary.

        Args:
            row: Database row (tuple or Row object).

        Returns:
            Job dictionary with parsed filters.
        """
        # Handle both tuple and Row objects
        if hasattr(row, 'keys'):
            # Row object with column names
            data = dict(row)
        else:
            # Plain tuple - order matches SELECT query:
            # id, name, job_type, enabled, media_type, filters, schedule_type,
            # schedule_value, max_results, user_ids, is_system, owner_id,
            # pause_if_pending_requests, prevent_suggestions_if_unwatched,
            # unwatched_suggestion_days, created_at, updated_at
            data = {
                'id': row[0],
                'name': row[1],
                'job_type': row[2],
                'enabled': row[3],
                'media_type': row[4],
                'filters': row[5],
                'schedule_type': row[6],
                'schedule_value': row[7],
                'max_results': row[8],
                'user_ids': row[9],
                'is_system': row[10],
                'owner_id': row[11] if len(row) > 11 else None,
                'pause_if_pending_requests': row[12] if len(row) > 12 else 0,
                'prevent_suggestions_if_unwatched': row[13] if len(row) > 13 else 0,
                'unwatched_suggestion_days': row[14] if len(row) > 14 else 7,
                'created_at': row[15] if len(row) > 15 else None,
                'updated_at': row[16] if len(row) > 16 else None
                , 'delivery_mode': row[17] if len(row) > 17 else 'automatic'
                , 'seer_identity_mode': row[18] if len(row) > 18 else 'technical_user'
                , 'request_profiles': row[19] if len(row) > 19 else None
                , 'approval_pause_mode': row[20] if len(row) > 20 else 'inherit'
                , 'max_requests_per_user': row[21] if len(row) > 21 else 0
                , 'request_limit_window_hours': row[22] if len(row) > 22 else 24
                , 'max_pending_approvals_per_user': row[23] if len(row) > 23 else 0
            }

        # Parse filters JSON
        if isinstance(data.get('filters'), str):
            try:
                data['filters'] = json.loads(data['filters'])
            except json.JSONDecodeError:
                data['filters'] = {}

        # Parse user_ids JSON
        if isinstance(data.get('user_ids'), str):
            try:
                data['user_ids'] = json.loads(data['user_ids'])
            except json.JSONDecodeError:
                data['user_ids'] = []
        elif data.get('user_ids') is None:
            data['user_ids'] = []

        # Convert enabled to boolean
        data['enabled'] = bool(data.get('enabled', 0))

        # Convert is_system to boolean
        data['is_system'] = bool(data.get('is_system', 0))

        # Convert pause_if_pending_requests to boolean
        data['pause_if_pending_requests'] = bool(data.get('pause_if_pending_requests', 0))
        data['prevent_suggestions_if_unwatched'] = bool(data.get('prevent_suggestions_if_unwatched', 0))
        data['unwatched_suggestion_days'] = int(data.get('unwatched_suggestion_days') or 7)
        data['delivery_mode'] = data.get('delivery_mode') or 'automatic'
        data['approval_pause_mode'] = data.get('approval_pause_mode') or 'inherit'
        data['max_requests_per_user'] = int(data.get('max_requests_per_user') or 0)
        data['request_limit_window_hours'] = int(data.get('request_limit_window_hours') or 24)
        data['max_pending_approvals_per_user'] = int(data.get('max_pending_approvals_per_user') or 0)
        if isinstance(data.get('request_profiles'), str):
            try:
                data['request_profiles'] = json.loads(data['request_profiles'])
            except json.JSONDecodeError:
                data['request_profiles'] = {}
        data['request_profiles'] = data.get('request_profiles') or {}

        # Default job_type to 'discover' if not set
        if not data.get('job_type'):
            data['job_type'] = 'discover'

        return data

    def get_system_job(self) -> Optional[Dict[str, Any]]:
        """
        Retrieve the system job (created from YAML config).

        Returns:
            System job dictionary or None if not found.
        """
        self.logger.debug("Retrieving system job")

        query = """
            SELECT id, name, job_type, enabled, media_type, filters, schedule_type,
                   schedule_value, max_results, user_ids, is_system, owner_id,
                   pause_if_pending_requests, prevent_suggestions_if_unwatched,
                   unwatched_suggestion_days, created_at, updated_at,
                   delivery_mode, seer_identity_mode, request_profiles, approval_pause_mode,
                   max_requests_per_user, request_limit_window_hours,
                   max_pending_approvals_per_user
            FROM discover_jobs
            WHERE is_system = 1
            LIMIT 1
        """

        with self.db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query)
            row = cursor.fetchone()

            if row:
                return self._row_to_job_dict(row)
            return None

    def upsert_system_job(self, job_data: Dict[str, Any]) -> int:
        """
        Create or update the system job from YAML config.
        If a system job exists, update it. Otherwise, create it.

        Args:
            job_data: Dictionary containing job details.

        Returns:
            ID of the system job.
        """
        self.logger.debug("Upserting system job from config")

        existing = self.get_system_job()

        if existing:
            # Update existing system job
            job_id = existing['id']
            self.update_job(job_id, job_data)
            self.logger.info(f"Updated system job ID: {job_id}")
            return job_id
        else:
            # Create new system job
            job_data['is_system'] = True
            job_id = self.create_job(job_data)
            self.logger.info(f"Created system job ID: {job_id}")
            return job_id

    def delete_job(self, job_id: int, allow_system: bool = False) -> bool:
        """
        Delete a discover job and its execution history.

        Args:
            job_id: ID of the job to delete.
            allow_system: If True, allows deletion of system jobs.

        Returns:
            True if job was deleted, False if not found or protected.
        """
        self.logger.debug(f"Deleting discover job ID: {job_id}")

        # Check if this is a system job
        if not allow_system:
            job = self.get_job(job_id)
            if job and job.get('is_system'):
                self.logger.warning(f"Cannot delete system job ID: {job_id}")
                return False

        query = "DELETE FROM discover_jobs WHERE id = ?"
        if self.db.db_type in ['mysql', 'postgres']:
            query = query.replace("?", "%s")

        # Cascades to the job's history, list state and unwatched-cycle rows, on SQLite too.
        deleted = delete_cascading(self.db, query, (job_id,)) > 0
        if deleted:
            self.logger.info(f"Deleted discover job ID: {job_id}")
        else:
            self.logger.warning(f"No job found with ID: {job_id}")
        return deleted

    def _row_to_history_dict(self, row) -> Dict[str, Any]:
        """
        Convert a database row to a history dictionary.

        Args:
            row: Database row (tuple or Row object).

        Returns:
            History dictionary.
        """
        # Handle both tuple and Row objects
        if hasattr(row, 'keys'):
            data = dict(row)
        else:
            data = {
                'id': row[0],
                'job_id': row[1],
                'started_at': row[2],
                'finished_at': row[3],
                'status': row[4],
                'results_count': row[5],
                'requested_count': row[6],
                'error_message': row[7],
                'job_name': row[8] if len(row) > 8 else None,
                'trigger_source': row[9] if len(row) > 9 else 'schedule',
            }

        # Database drivers return TIMESTAMP columns as datetime objects. Flask
        # serializes naive datetimes as GMT HTTP dates, even though execution
        # history is stored in the container's local time. The browser then
        # applies its timezone offset again. Keep the stored wall-clock value
        # explicit and database-independent by returning ISO strings instead.
        for field in ('started_at', 'finished_at'):
            if isinstance(data.get(field), datetime):
                data[field] = data[field].isoformat()

        return data
