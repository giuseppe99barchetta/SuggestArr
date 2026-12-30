import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from api_service.db.components.suggestion_ownership import ownership_clause, payload_user_expression
from api_service.config.config import load_env_vars
from api_service.utils.request_scope import visibility_mode
from api_service.exceptions.database_exceptions import DatabaseError


def _media_user_name_sql(ph):
    """Query for a media user's display name; users.user_name falls back to the raw id, so that is skipped."""
    return (f"SELECT user_name FROM users WHERE user_id={ph} AND user_name<>user_id AND user_name IS NOT NULL "
            f"UNION ALL SELECT external_username FROM media_user_identities WHERE external_user_id={ph} "
            f"AND external_username IS NOT NULL "
            f"UNION ALL SELECT external_username FROM user_media_profiles WHERE external_user_id={ph} "
            f"AND external_username IS NOT NULL LIMIT 1")


class RequestQueueMixin:
    def purge_stale_submission_locks(self, ttl_seconds: int = 3600) -> int:
        """Delete submission locks older than ``ttl_seconds`` for every title (crash leftovers).

        Locks are written and compared with the database clock, as in :meth:`try_acquire_submission_lock`.

        :param ttl_seconds: Age limit in seconds.
        :return: Number of rows deleted.
        """
        if self.db_type == 'sqlite':
            query, params = "DELETE FROM submission_locks WHERE locked_at < datetime('now', '-' || ? || ' seconds')", (str(ttl_seconds),)
        elif self.db_type == 'postgres':
            query, params = "DELETE FROM submission_locks WHERE locked_at < NOW() - (INTERVAL '1 second' * %s)", (ttl_seconds,)
        else:  # mysql / mariadb
            query, params = "DELETE FROM submission_locks WHERE locked_at < DATE_SUB(NOW(), INTERVAL %s SECOND)", (ttl_seconds,)
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(query, params)
            conn.commit()
            return cursor.rowcount

    def try_acquire_submission_lock(self, tmdb_id: str, media_type: str, ttl_seconds: int = 60) -> bool:
        """Attempt to acquire a per-media submission lock to prevent cross-process duplicates.

        Uses DB-native INSERT-ignore semantics (atomic check+acquire). Cleans stale locks
        (from crashes) before attempting acquisition. Fails open on DB errors so a broken
        lock table never blocks all submissions.

        :param tmdb_id: TMDB ID as string.
        :param media_type: 'movie' or 'tv'.
        :param ttl_seconds: Locks older than this are considered stale and deleted first.
        :return: True if lock acquired (caller should proceed), False if already held.
        """
        # Build stale-lock cleanup query (DB-specific timestamp arithmetic)
        if self.db_type == 'sqlite':
            cleanup_query = (
                "DELETE FROM submission_locks WHERE tmdb_id = ? AND media_type = ? "
                "AND locked_at < datetime('now', '-' || ? || ' seconds')"
            )
            cleanup_params = (str(tmdb_id), media_type, str(ttl_seconds))
        elif self.db_type == 'postgres':
            cleanup_query = (
                "DELETE FROM submission_locks WHERE tmdb_id = %s AND media_type = %s "
                "AND locked_at < NOW() - (INTERVAL '1 second' * %s)"
            )
            cleanup_params = (str(tmdb_id), media_type, ttl_seconds)
        else:  # mysql / mariadb
            cleanup_query = (
                "DELETE FROM submission_locks WHERE tmdb_id = %s AND media_type = %s "
                "AND locked_at < DATE_SUB(NOW(), INTERVAL %s SECOND)"
            )
            cleanup_params = (str(tmdb_id), media_type, ttl_seconds)

        # Build atomic lock-acquisition INSERT (INSERT OR IGNORE / INSERT IGNORE / ON CONFLICT DO NOTHING)
        insert_query = "INSERT OR IGNORE INTO submission_locks (tmdb_id, media_type) VALUES (?, ?)"
        insert_params = (str(tmdb_id), media_type)

        if self.db_type in ['mysql', 'mariadb']:
            insert_query = insert_query.replace("INSERT OR IGNORE", "INSERT IGNORE")
            insert_query = insert_query.replace("?", "%s")
        elif self.db_type == 'postgres':
            insert_query = insert_query.replace("INSERT OR IGNORE", "INSERT")
            insert_query = insert_query.rstrip() + " ON CONFLICT DO NOTHING"
            insert_query = insert_query.replace("?", "%s")

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(cleanup_query, cleanup_params)
                cursor.execute(insert_query, insert_params)
                acquired = cursor.rowcount > 0  # Read BEFORE commit
                conn.commit()
                self.logger.debug(
                    "Submission lock %s: tmdb_id=%s, media_type=%s",
                    "acquired" if acquired else "already held",
                    tmdb_id, media_type
                )
                return acquired
        except Exception as e:
            self.logger.error(
                "Error acquiring submission lock for tmdb_id=%s, media_type=%s: %s",
                tmdb_id, media_type, e
            )
            return True  # Fail open: don't block submissions if lock table has issues

    def release_submission_lock(self, tmdb_id: str, media_type: str) -> None:
        """Release a previously acquired submission lock.

        Should always be called in a finally block so the lock is never left dangling.
        Stale locks (from crashes) are cleaned automatically on the next acquire attempt.

        :param tmdb_id: TMDB ID as string.
        :param media_type: 'movie' or 'tv'.
        """
        query = "DELETE FROM submission_locks WHERE tmdb_id = ? AND media_type = ?"
        params = (str(tmdb_id), media_type)

        if self.db_type in ['mysql', 'mariadb', 'postgres']:
            query = query.replace("?", "%s")

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, params)
                conn.commit()
                self.logger.debug(
                    "Released submission lock: tmdb_id=%s, media_type=%s", tmdb_id, media_type
                )
        except Exception as e:
            self.logger.error(
                "Error releasing submission lock for tmdb_id=%s, media_type=%s: %s",
                tmdb_id, media_type, e
            )

    def enqueue_request(self, tmdb_id: str, media_type: str, user_id: Optional[str],
                        payload: dict, status: str = 'queued', job_id=None, owner_id=None,
                        execution_id=None) -> bool:
        """Enqueue a Seer submission for background delivery.

        Idempotent: silently no-ops when the title already has a row (see
        :meth:`_title_taken_locked`: per title, or per media user under
        ``REQUEST_VISIBILITY`` ``own``/``own_all``).  Items that were already successfully
        submitted (present in the ``requests`` table) or blacklisted are also skipped.

        :param tmdb_id: TMDB media ID.
        :param media_type: 'movie' or 'tv'.
        :param user_id: Seer user ID to attribute the request to (may be None).
        :param payload: Complete Seer request body plus private meta-keys prefixed
            with ``_`` (``_source_id``, ``_rationale``, ``_is_anime``).
        :return: True if a new row was inserted, False if already present or already
            submitted.
        """
        if self.check_request_exists(media_type, tmdb_id):
            self.logger.debug("enqueue_request: %s %s already submitted, skipping.", media_type, tmdb_id)
            return False

        skip_reason = self._automated_submission_skip_reason(
            job_id, owner_id, tmdb_id, media_type, user_id, status,
        )
        if skip_reason:
            self.logger.info(
                "Skipping automated %s tmdb:%s before Seer queue: %s",
                media_type, tmdb_id, skip_reason,
            )
            return False
        user_key = '' if user_id is None else str(user_id)
        per_user = user_key != '' and visibility_mode(load_env_vars()) != 'all'
        query = """
            INSERT OR IGNORE INTO pending_requests
                (tmdb_id, media_type, user_id, payload, status, job_id, owner_id, execution_id, user_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """
        params = (str(tmdb_id), media_type, user_id, json.dumps(payload), status, job_id, owner_id, execution_id,
                  user_key)
        ph = '?' if self.db_type == 'sqlite' else '%s'
        capped = status == 'awaiting_approval' and job_id is not None

        if self.db_type in ['mysql', 'mariadb']:
            query = query.replace("INSERT OR IGNORE", "INSERT IGNORE").replace("?", "%s")
        elif self.db_type == 'postgres':
            query = (query.replace("INSERT OR IGNORE", "INSERT").replace("?", "%s").rstrip()
                     + " ON CONFLICT (tmdb_id, media_type, user_key) DO NOTHING")

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                self._lock_titles(cursor, [(tmdb_id, media_type)])
                if capped and self._pending_cap_reached_locked(cursor, job_id, user_id):
                    conn.rollback()
                    self.logger.info(
                        "Skipping automated %s tmdb:%s before Seer queue: pending approval cap reached",
                        media_type, tmdb_id,
                    )
                    return False
                taken = self._title_taken_locked(cursor, tmdb_id, media_type, user_key, per_user)
                if taken:
                    conn.rollback()
                    self.logger.info("enqueue_request: %s tmdb:%s skipped: %s.", media_type, tmdb_id, taken)
                    return False
                cursor.execute(query, params)
                inserted = cursor.rowcount > 0
                delivery_id = getattr(cursor, 'lastrowid', None) if inserted else None
                if inserted and (delivery_id is None or self.db_type == 'postgres'):
                    cursor.execute(
                        f"SELECT id FROM pending_requests WHERE tmdb_id={ph} AND media_type={ph} AND user_key={ph}",
                        (str(tmdb_id), media_type, user_key),
                    )
                    delivery_id = cursor.fetchone()[0]
                if inserted and status == 'queued':
                    self._close_title_siblings(cursor, tmdb_id, media_type, delivery_id, None)
                replacement_for = payload.get('_replacement_for')
                if inserted and replacement_for is not None:
                    # Claim the rejection in the same transaction as the new delivery.
                    cursor.execute(
                        f'UPDATE request_replacements SET replacement_delivery_id={ph},'
                        "status='queued',reason='Alternative queued',checked_at=CURRENT_TIMESTAMP "
                        f"WHERE delivery_id={ph} AND status='pending' AND replacement_delivery_id IS NULL",
                        (delivery_id, replacement_for),
                    )
                    if cursor.rowcount != 1:
                        conn.rollback()
                        return False
                conn.commit()
            if inserted:
                self.logger.info(
                    "Queued Seer delivery id=%s for job run id=%s.", delivery_id, execution_id,
                )
                event_data = {
                    "delivery_id": delivery_id, "execution_id": execution_id, "tmdb_id": str(tmdb_id),
                    "media_type": media_type, "job_id": job_id, "status": status,
                }
                if payload.get('_rationale'):
                    event_data["rationale"] = payload['_rationale']
                try:
                    self.enqueue_webhook_event("suggestion.created", event_data)
                    if status == "awaiting_approval":
                        self.enqueue_webhook_event("suggestion.awaiting_approval", event_data)
                except Exception as exc:
                    self.logger.error("Unable to queue suggestion webhook: %s", exc)
            else:
                self.logger.info(
                    "enqueue_request: %s tmdb:%s already exists in pending queue, skipping.",
                    media_type,
                    tmdb_id,
                )
            return inserted
        except Exception as e:
            self.logger.error("Failed to enqueue %s tmdb:%s: %s", media_type, tmdb_id, e)
            return False

    def _automated_submission_skip_reason(self, job_id, owner_id, tmdb_id, media_type, user_id,
                                          status='queued'):
        """Return a guardrail reason for an automated queue item, if any.

        Manual requests have no ``job_id`` and are deliberately unaffected.  The
        existing ``max_results`` job setting remains the per-run cap; this adds
        an optional per-media-user cap over a configurable rolling window, and an
        optional per-media-user cap on suggestions still awaiting approval.

        :param status: Status the new row would get; the approval cap only
            applies to ``awaiting_approval`` rows.
        :return: Human-readable skip reason, or None to enqueue.
        """
        if job_id is None:
            return None

        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT owner_id, max_requests_per_user, request_limit_window_hours, "
                f"max_pending_approvals_per_user FROM discover_jobs WHERE id={ph}",
                (job_id,),
            )
            settings = cursor.fetchone()
            if not settings:
                return None
            job_owner_id = settings[0] if settings[0] is not None else owner_id
            max_requests = int(settings[1] or 0)
            window_hours = int(settings[2] or 24)
            max_pending = int(settings[3] or 0)

        if self.should_skip_feedback(job_owner_id, tmdb_id, media_type, user_id):
            return 'personal feedback marked this item as not wanted'
        if (status == 'awaiting_approval' and max_pending > 0
                and self.count_pending_approvals(job_id, user_id) >= max_pending):
            return f'job limit of {max_pending} suggestion(s) awaiting approval per user reached'
        if max_requests <= 0:
            return None

        hours = max(1, window_hours)
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT COUNT(*) FROM pending_requests WHERE job_id={ph} "
                f"AND COALESCE(user_id, '')={ph} AND created_at >= {self._db_clock_minus(hours, 'HOUR')}",
                (job_id, '' if user_id is None else str(user_id), hours),
            )
            count = cursor.fetchone()[0]
        if count >= max_requests:
            return f'job limit of {max_requests} request(s) per user in {max(1, window_hours)} hour(s) reached'
        return None

    def is_suggestion_blacklisted(self, tmdb_id: str, media_type: str) -> bool:
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT 1 FROM suggestion_blacklist WHERE tmdb_id={ph} AND media_type={ph}",
                           (str(tmdb_id), media_type))
            return cursor.fetchone() is not None

    def list_suggestions(self, owner_id=None, status='awaiting_approval', search='', page=1, per_page=24,
                         media_type='all', media_user_ids=None, feedback_user_id=None,
                         include_unassigned=False, include_owned_list_imports=False, sort_by='date-desc'):
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        # Unrated titles sort last in both directions.
        sort_mapping = {
            'date-asc': 'p.created_at ASC',
            'title-asc': "LOWER(COALESCE(m.title,'')) ASC",
            'title-desc': "LOWER(COALESCE(m.title,'')) DESC",
            'rating-desc': '(m.rating IS NULL), m.rating DESC',
            'rating-asc': '(m.rating IS NULL), m.rating ASC',
        }
        order_by = sort_mapping.get(sort_by, 'p.created_at DESC')
        query = """SELECT p.id,p.tmdb_id,p.media_type,p.status,p.created_at,p.job_id,p.execution_id,p.owner_id,
                          p.retry_count,p.last_attempt_at,p.last_error,p.payload,
                          m.title,m.poster_path,m.overview,m.rating,m.release_date,
                          m.logo_path,m.backdrop_path,j.name
                   FROM pending_requests p
                   LEFT JOIN metadata m ON m.media_id=p.tmdb_id AND m.media_type=p.media_type
                   LEFT JOIN discover_jobs j ON j.id=p.job_id
                   WHERE 1=1"""
        params = []
        if status == 'all':
            query += " AND p.status IN ('awaiting_approval','queued','submitting')"
        elif status == 'blacklisted':
            query += " AND EXISTS (SELECT 1 FROM suggestion_blacklist b WHERE b.tmdb_id=p.tmdb_id AND b.media_type=p.media_type)"
        else:
            query += f" AND p.status={ph}"
            params.append(status)
        owner_clause, owner_params = ownership_clause(self.db_type, owner_id, include_unassigned, 'p.')
        query += owner_clause
        params.extend(owner_params)
        if search:
            query += f" AND (LOWER(COALESCE(m.title,'')) LIKE {ph} OR p.tmdb_id LIKE {ph})"
            term = f"%{search.lower()}%"
            params.extend((term, term))
        if media_type != 'all':
            query += f" AND p.media_type={ph}"
            params.append(media_type)
        if media_user_ids is not None:
            expression = payload_user_expression(self.db_type, 'p.payload')
            restriction = f"{expression} IN ({','.join([ph] * len(media_user_ids))})" if media_user_ids else '1=0'
            if include_owned_list_imports and owner_id is not None:
                source = payload_user_expression(self.db_type, 'p.payload', '_source_id')
                restriction = f"({restriction} OR (COALESCE(NULLIF({expression}, 'null'), '')='' AND {source}='list_import' AND p.owner_id={ph}))"
            query += f' AND {restriction}'
            params.extend(str(user_id) for user_id in media_user_ids)
            if include_owned_list_imports and owner_id is not None:
                params.append(owner_id)
        count_query = f"SELECT COUNT(*) FROM ({query}) suggestion_rows"
        query += (" ORDER BY CASE p.status WHEN 'awaiting_approval' THEN 0 WHEN 'queued' THEN 1 "
                  "WHEN 'submitting' THEN 2 WHEN 'failed' THEN 3 WHEN 'rejected' THEN 4 "
                  "WHEN 'already_requested' THEN 5 ELSE 6 END, "
                  f"{order_by}, p.id DESC LIMIT {ph} OFFSET {ph}")
        params.extend((per_page, (page - 1) * per_page))
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(count_query, tuple(params[:-2]))
            total = cursor.fetchone()[0]
            cursor.execute(query, tuple(params))
            cols = [d[0] for d in cursor.description]
            items = [dict(zip(cols, row)) for row in cursor.fetchall()]
            for item in items:
                try:
                    payload = json.loads(item.pop('payload') or '{}')
                except (TypeError, json.JSONDecodeError):
                    payload = {}
                item['backend'] = payload.get('_backend') or 'seer'  # rows queued before the field existed are Seer's
                item['seer_identity_mode'] = payload.get('_seer_identity_mode', 'technical_user')
                item['request_profile'] = {key: payload.get(key) for key in ('serverId', 'profileId', 'rootFolder')}
                item['media_user_id'] = payload.get('_user_id')
                item['rationale'] = payload.get('_rationale')
                item['user_name'] = None
                if item['media_user_id'] is not None:
                    cursor.execute(_media_user_name_sql(ph), (str(item['media_user_id']),) * 3)
                    user = cursor.fetchone()
                    item['user_name'] = user[0] if user else None
                item['feedback'] = (
                    self.get_suggestion_feedback(
                        cursor, feedback_user_id, item['tmdb_id'], item['media_type'], item['media_user_id'],
                    ) if feedback_user_id is not None else None
                )
                if status == 'blacklisted':
                    item['status'] = 'blacklisted'
            return items, total

    @staticmethod
    def _profile_fields_by_media_type(profiles):
        """
        Reduce validated request profiles to the payload fields they set.

        Args:
            profiles: ``{'movie': {...}, 'tv': {...}}`` as validated by
                      api_service.utils.request_profiles, or None.

        Returns:
            dict: ``{media_type: {field: value}}`` without empty entries.
        """
        fields_by_type = {}
        for media_type, profile in (profiles or {}).items():
            fields = {key: value for key, value in (profile or {}).items()
                      if key in ('serverId', 'profileId', 'rootFolder', 'is4k', 'languageProfileId', 'tags')
                      and value is not None}
            if fields:
                fields_by_type[media_type] = fields
        return fields_by_type

    def awaiting_backends(self, ids, owner_id, include_unassigned=False):
        """Return the set of recorded delivery backends of the rows in ``ids`` still awaiting approval."""
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        marks = ','.join([ph] * len(ids))
        owner_clause, owner_params = ownership_clause(self.db_type, owner_id, include_unassigned)
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT payload FROM pending_requests WHERE status='awaiting_approval' "
                           f"AND id IN ({marks}){owner_clause}", tuple([*ids, *owner_params]))
            backends = set()
            for (payload,) in cursor.fetchall():
                try:
                    backends.add((json.loads(payload) if payload else {}).get('_backend') or 'seer')
                except (TypeError, ValueError):
                    backends.add('seer')
            return backends

    def decide_suggestions(self, ids, owner_id, decided_by, approve, blacklist=False, profiles=None,
                           include_unassigned=False, report=None, replace_rejected=False, is_admin=False):
        """
        Approve or reject suggestions that are awaiting approval.

        An approval may carry request profiles.  They are written into the
        stored payloads and the rows move to ``queued`` in the same transaction,
        so either both happen or neither does: a failed approval never leaves a
        chosen profile behind in a row that a later request-again would reuse,
        and the worker never sees a queued row without its profile.

        Args:
            ids:        Pending request ids to decide.
            owner_id:   Restricts to this owner, or None for an admin.
            decided_by: Id of the deciding user.
            approve:    True to queue the rows, False to reject them.
            blacklist:  Also blacklist rejected items.
            profiles:   Optional ``{'movie': {...}, 'tv': {...}}`` for an
                        approval (SeerClient.submit_queued_request passes
                        present fields through instead of Jellyseerr's defaults).
            include_unassigned: With ``owner_id``, also decide rows without
                        an owner (an admin under ``REQUEST_VISIBILITY=own_all``).
            report:     Optional dict; receives ``ignored_overrides``, the number of
                        direct-delivery rows that kept their own profile.
            replace_rejected: On a rejection, open a pending replacement for each
                        rejected direct-delivery row of a job, so the replacement
                        cycle suggests one alternative (Seer rows are replaced from
                        Seer's own decision instead).
            is_admin:   The decider is an admin: a blacklist then also rejects the
                        other users' suggestions of the title still awaiting approval.

        An approval queues one row per title (the lowest id) and closes the title's
        other suggestions awaiting approval as ``already_requested``, whoever owns them.

        Returns:
            int: Number of rows whose status changed.
        """
        if not ids:
            return 0
        fields_by_type = self._profile_fields_by_media_type(profiles) if approve else {}
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        marks = ','.join([ph] * len(ids))
        owner_clause, owner_params = ownership_clause(self.db_type, owner_id, include_unassigned)
        with self.get_connection() as conn:
            cursor = conn.cursor()
            select_params = [*ids, *owner_params]
            cursor.execute(f"SELECT tmdb_id,media_type FROM pending_requests WHERE id IN ({marks})", tuple(ids))
            self._lock_titles(cursor, cursor.fetchall())
            # A current, locking read after the lock: only rows still awaiting now produce effects.
            cursor.execute(f"SELECT id,tmdb_id,media_type,job_id,execution_id FROM pending_requests "
                           f"WHERE status='awaiting_approval' AND id IN ({marks}){owner_clause}{self._for_update()}",
                           tuple(select_params))
            eligible = cursor.fetchall()
            if approve:
                selected = eligible
                eligible = self._first_undelivered_per_title(cursor, eligible)
                # A title already being delivered closes the selected rows instead of queueing a second one.
                for tmdb_id, media_type in {(row[1], row[2]) for row in selected} - {(row[1], row[2]) for row in eligible}:
                    self._close_title_siblings(cursor, tmdb_id, media_type, 0, decided_by)
            if fields_by_type:
                ignored = self._write_profiles_to_payloads(cursor, ph, marks, owner_clause,
                                                           select_params, fields_by_type)
                if report is not None:
                    report['ignored_overrides'] = ignored
            changed = 0
            if eligible:
                chosen = [row[0] for row in eligible]
                cursor.execute(f"UPDATE pending_requests SET status={ph},decided_by={ph},decided_at=CURRENT_TIMESTAMP "
                               f"WHERE status='awaiting_approval' AND id IN ({','.join([ph] * len(chosen))})",
                               (('queued' if approve else 'rejected'), decided_by, *chosen))
                changed = cursor.rowcount
            for row_id, tmdb_id, media_type, _, _ in eligible:
                if approve:
                    self._close_title_siblings(cursor, tmdb_id, media_type, row_id, decided_by)
                elif blacklist and is_admin:
                    self._close_title_siblings(cursor, tmdb_id, media_type, row_id, decided_by,
                                               'rejected', 'Blacklisted')
            if blacklist:
                insert = "INSERT OR IGNORE" if self.db_type == 'sqlite' else "INSERT IGNORE"
                if self.db_type == 'postgres':
                    insert = "INSERT"
                for _, tmdb_id, media_type, _, _ in eligible:
                    sql = f"{insert} INTO suggestion_blacklist(tmdb_id,media_type,created_by) VALUES ({ph},{ph},{ph})"
                    if self.db_type == 'postgres':
                        sql += " ON CONFLICT DO NOTHING"
                    cursor.execute(sql, (tmdb_id, media_type, decided_by))
            if replace_rejected and not approve and eligible:
                self._open_replacements_for_rejected(cursor, ph, [row[0] for row in eligible])
            conn.commit()
        event = "suggestion.approved" if approve else "suggestion.rejected"
        try:
            for suggestion_id, tmdb_id, media_type, job_id, execution_id in eligible:
                self.enqueue_webhook_event(event, {
                    "suggestion_id": suggestion_id, "tmdb_id": str(tmdb_id),
                    "media_type": media_type, "job_id": job_id, "execution_id": execution_id,
                })
        except Exception as exc:
            self.logger.error("Unable to queue %s webhook: %s", event, exc)
        return changed

    def _open_replacements_for_rejected(self, cursor, ph, row_ids):
        """Open a pending replacement for each rejected direct-delivery row that came from a job.

        Runs on the caller's cursor; decide_suggestions commits it with the rejection.
        A row rejected again after being requested again reopens its slot: an ``ignored``
        slot never had an alternative delivered (none was generated, or it was cancelled),
        so at most one alternative per delivery still holds.
        """
        marks = ','.join([ph] * len(row_ids))
        cursor.execute(f"SELECT id,job_id,payload FROM pending_requests WHERE id IN ({marks})", tuple(row_ids))
        insert = {'sqlite': 'INSERT OR IGNORE', 'postgres': 'INSERT'}.get(self.db_type, 'INSERT IGNORE')
        sql = (f"{insert} INTO request_replacements(delivery_id,remote_status,status,reason) "
               f"VALUES ({ph},3,'pending','Rejected in SuggestArr; awaiting an alternative')")
        if self.db_type == 'postgres':
            sql += " ON CONFLICT DO NOTHING"
        reopen = ("UPDATE request_replacements SET status='pending',replacement_delivery_id=NULL,"
                  "reason='Rejected in SuggestArr; awaiting an alternative',checked_at=CURRENT_TIMESTAMP "
                  f"WHERE delivery_id={ph} AND status='ignored'")
        for row_id, job_id, payload in cursor.fetchall():
            try:
                backend = (json.loads(payload) if payload else {}).get('_backend') or 'seer'
            except (TypeError, ValueError):
                continue
            if backend == 'arr' and job_id is not None:
                cursor.execute(sql, (row_id,))
                cursor.execute(reopen, (row_id,))

    @staticmethod
    def _write_profiles_to_payloads(cursor, ph, marks, owner_clause, select_params, fields_by_type):
        """
        Merge profile fields into the payloads of rows still awaiting approval.

        Runs on the caller's cursor and does not commit; decide_suggestions
        commits it together with the status change.

        Args:
            cursor:         Cursor of the open transaction.
            ph:             Placeholder for the database type.
            marks:          Placeholders for the id list.
            owner_clause:   Owner restriction, possibly empty.
            select_params:  Ids followed by the owner, if any.
            fields_by_type: Output of _profile_fields_by_media_type().

        Returns:
            int: Rows left untouched because the profile is for the other backend:
            a Seer-shape profile (with ``serverId``) only applies to rows delivered
            by Seer, a Radarr/Sonarr-shape one only to direct-delivery rows.
        """
        cursor.execute(f"SELECT id,media_type,payload FROM pending_requests "
                       f"WHERE status='awaiting_approval' AND id IN ({marks}){owner_clause}",
                       tuple(select_params))
        # media_type per row, not per call: a bulk approval may mix movies and
        # series, and a quality profile id from Radarr means something else in
        # Sonarr.
        ignored = 0
        for row_id, media_type, payload in cursor.fetchall():
            fields = fields_by_type.get(media_type)
            if not fields:
                continue
            try:
                data = json.loads(payload) if payload else {}
            except (TypeError, ValueError):
                continue
            if ((data.get('_backend') or 'seer') == 'seer') != (fields.get('serverId') is not None):
                ignored += 1
                continue
            data.update(fields)
            cursor.execute(f"UPDATE pending_requests SET payload={ph} "
                           f"WHERE id={ph} AND status='awaiting_approval'",
                           (json.dumps(data), row_id))
        return ignored

    def get_media_user_name(self, media_user_id):
        """Return the display name of a media user, or None when only the id is known."""
        if media_user_id is None:
            return None
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(_media_user_name_sql(ph), (str(media_user_id),) * 3)
            row = cursor.fetchone()
            return row[0] if row else None

    def _pending_cap_reached_locked(self, cursor, job_id, user_id) -> bool:
        """Lock the job, then tell whether the user is at its cap on suggestions awaiting approval.

        Runs in the caller's transaction, after :meth:`_lock_titles` and before its INSERT, so
        concurrent enqueues for one job are serialised and the second one counts the first one's
        row (#600).

        :param cursor: Cursor of the enqueue transaction; every result set is fully read,
            as MySQL's unbuffered cursor requires before the next statement.
        :param job_id: Job the new row belongs to.
        :param user_id: Media user id (None for rows without one).
        :return: True when the job has a cap and the user already reached it.
        """
        ph = '?' if self.db_type == 'sqlite' else '%s'
        lock = '' if self.db_type == 'sqlite' else ' FOR UPDATE'  # SQLite: _lock_titles began IMMEDIATE
        cursor.execute(f"SELECT max_pending_approvals_per_user FROM discover_jobs WHERE id={ph}{lock}",
                       (job_id,))
        rows = cursor.fetchall()
        limit = int(rows[0][0] or 0) if rows else 0
        return limit > 0 and self.count_pending_approvals(job_id, user_id, cursor) >= limit

    def _lock_titles(self, cursor, titles):
        """Serialise every change to the suggestions of these titles until the transaction ends.

        Enqueues check the title's other rows and then insert; approvals close the other rows.
        Without a lock two of them could each miss the other's uncommitted row (#601).

        :param cursor: Cursor of a transaction that has not written yet.
        :param titles: ``(tmdb_id, media_type)`` pairs; ignored on SQLite, which locks the whole
            database for writing (``BEGIN IMMEDIATE``).
        :raises DatabaseError: When MySQL could not take a lock in time.
        """
        if self.db_type == 'sqlite':
            # An open transaction already wrote (sqlite3 only opens one before DML), so holds the lock.
            if not cursor.connection.in_transaction:
                cursor.execute("BEGIN IMMEDIATE")
            return
        # Sorted, so two transactions over the same titles cannot deadlock.
        for tmdb_id, media_type in sorted({(str(t), m) for t, m in titles}):
            name = f"suggestarr:{media_type}:{tmdb_id}"[:64]
            if self.db_type == 'postgres':
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (name,))
                cursor.fetchall()
            else:
                # Session lock, released when the connection closes (get_connection never reuses one).
                cursor.execute("SELECT GET_LOCK(%s, 30)", (name,))
                if cursor.fetchall()[0][0] != 1:
                    raise DatabaseError(f"Timed out locking suggestions of {media_type} {tmdb_id}",
                                        db_type=self.db_type)
        if self.db_type != 'postgres':
            # Nothing is written yet and GET_LOCK outlives a commit: drop the REPEATABLE READ snapshot
            # an earlier read took, or reads under the lock miss (or, on MariaDB, reject) newer rows.
            cursor.execute("COMMIT")

    def _title_taken_locked(self, cursor, tmdb_id, media_type, user_key, per_user):
        """Tell why a new suggestion of this title must not be queued, under :meth:`_lock_titles`.

        :param user_key: ``COALESCE(user_id, '')`` of the new row.
        :param per_user: Each media user gets their own suggestion (``REQUEST_VISIBILITY``
            ``own``/``own_all``): only a row of the same user, or a title already being
            delivered, blocks it.  Otherwise any row of the title does, as before #601.
        :return: Reason, or None to insert.
        """
        ph = '?' if self.db_type == 'sqlite' else '%s'
        cursor.execute(f"SELECT 1 FROM suggestion_blacklist WHERE tmdb_id={ph} AND media_type={ph}",
                       (str(tmdb_id), media_type))
        if cursor.fetchall():
            return 'blacklisted'
        query = f"SELECT status FROM pending_requests WHERE tmdb_id={ph} AND media_type={ph}"
        params = (str(tmdb_id), media_type)
        if per_user:
            query += (f" AND (user_key={ph} OR status IN ('queued','submitting','submitted','failed'))")
            params += (user_key,)
        cursor.execute(query, params)
        return 'already in the pending queue' if cursor.fetchall() else None

    def _for_update(self):
        """Locking-read suffix: on MySQL also a current read, never the REPEATABLE READ snapshot."""
        return '' if self.db_type == 'sqlite' else ' FOR UPDATE'

    def _first_undelivered_per_title(self, cursor, rows):
        """Keep the lowest-id row of each title that has no delivery yet, under :meth:`_lock_titles`.

        :param rows: Tuples starting with ``(id, tmdb_id, media_type)``.
        :return: At most one row per title; titles with a row queued, submitting, submitted or
            failed are left out, so a title is never delivered twice.
        """
        ph = '?' if self.db_type == 'sqlite' else '%s'
        kept = {}
        for row in sorted(rows, key=lambda row: row[0]):
            kept.setdefault((row[1], row[2]), row)
        result = []
        for (tmdb_id, media_type), row in kept.items():
            cursor.execute(f"SELECT id FROM pending_requests WHERE tmdb_id={ph} AND media_type={ph} "
                           f"AND status IN ('queued','submitting','submitted','failed'){self._for_update()}",
                           (str(tmdb_id), media_type))
            if not cursor.fetchall():
                result.append(row)
        return result

    def _close_title_siblings(self, cursor, tmdb_id, media_type, keep_id, decided_by,
                              status='already_requested', reason='Requested for another user'):
        """Close the other suggestions of a title still awaiting approval, in the caller's transaction.

        :param keep_id: Row that stays as it is.
        :param decided_by: User who decided, or None for an automatic delivery.
        :param status: ``already_requested`` once the title is requested, ``rejected`` on a blacklist.
        :param reason: Stored in ``last_error``.
        :return: Number of rows closed.
        """
        ph = '?' if self.db_type == 'sqlite' else '%s'
        cursor.execute(f"UPDATE pending_requests SET status={ph},decided_at=CURRENT_TIMESTAMP,decided_by={ph},"
                       f"last_error={ph} WHERE tmdb_id={ph} AND media_type={ph} AND status='awaiting_approval' "
                       f"AND id<>{ph}", (status, decided_by, reason, str(tmdb_id), media_type, keep_id))
        return cursor.rowcount

    def count_pending_approvals(self, job_id, user_id, cursor=None) -> int:
        """Count one media user's suggestions still awaiting approval in a job.

        :param job_id: Job whose rows are counted; other jobs never count.
        :param user_id: Media user id; None counts the rows without a media user.
        :param cursor: Cursor of an open transaction to count in; a new connection otherwise.
        :return: Number of ``awaiting_approval`` rows.
        """
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        if cursor is None:
            with self.get_connection() as conn:
                return self.count_pending_approvals(job_id, user_id, conn.cursor())
        cursor.execute(
            f"SELECT COUNT(*) FROM pending_requests WHERE status='awaiting_approval' "
            f"AND job_id={ph} AND COALESCE(user_id, '')={ph}",
            (job_id, '' if user_id is None else str(user_id)),
        )
        return cursor.fetchall()[0][0]

    def has_pending_approvals(self, job_id) -> bool:
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT 1 FROM pending_requests WHERE status='awaiting_approval' AND job_id={ph}",
                           (job_id,))
            return cursor.fetchone() is not None

    def _db_clock_minus(self, amount: int, unit: str) -> str:
        """
        SQL for "now minus ``amount`` ``unit``" on the database's own clock.

        ``pending_requests.created_at`` is filled by CURRENT_TIMESTAMP, which on PostgreSQL
        and MySQL is the session's local time, so the cutoff must use the same clock.
        The expression takes one bound parameter: ``amount``.

        :param amount: Number of hours or days (bound as a parameter).
        :param unit: 'HOUR' or 'DAY'.
        :return: SQL expression with one placeholder.
        """
        if self.db_type == 'sqlite':
            return f"datetime('now', '-' || ? || ' {unit.lower()}s')"
        if self.db_type == 'postgres':
            return f"NOW() - (INTERVAL '1 {unit.lower()}' * %s)"
        return f"DATE_SUB(NOW(), INTERVAL %s {unit})"

    def expire_pending_approvals(self, days: int) -> int:
        if days <= 0:
            return 0
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"UPDATE pending_requests SET status='rejected',decided_at=CURRENT_TIMESTAMP,"
                           f"last_error='Automatically rejected after approval timeout' "
                           f"WHERE status='awaiting_approval' AND created_at < {self._db_clock_minus(days, 'DAY')}",
                           (int(days),))
            changed = cursor.rowcount
            conn.commit()
            return changed

    def retry_suggestions(self, ids, owner_id, include_unassigned=False):
        if not ids:
            return 0
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        marks = ','.join([ph] * len(ids))
        owner_clause, owner_params = ownership_clause(self.db_type, owner_id, include_unassigned)
        params = [*ids, *owner_params]
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"UPDATE pending_requests SET status='queued',retry_count=0,next_attempt_at=NULL,"
                           f"last_attempt_at=NULL,last_error=NULL,unavailable_since=NULL "
                           f"WHERE status='failed' AND id IN ({marks}){owner_clause}", tuple(params))
            conn.commit()
            return cursor.rowcount

    def request_rejected(self, ids, owner_id, remove_blacklist=False, include_unassigned=False, user_id=None):
        """Queue rejected suggestions again, optionally lifting their blacklist entry.

        :param ids: Suggestion ids.
        :param owner_id: Restricts to this owner, or None for no restriction.
        :param remove_blacklist: Delete the blacklist entry of each queued title.
        :param include_unassigned: With ``owner_id``, also rows without an owner.
        :param user_id: Account id of a non-admin caller, who may only act on titles
            blacklisted by themselves; None for an admin.
        :return: Number of suggestions queued.
        """
        if not ids:
            return 0
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        marks = ','.join([ph] * len(ids))
        owner_clause, owner_params = ownership_clause(self.db_type, owner_id, include_unassigned)
        params = [*ids, *owner_params]
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT tmdb_id,media_type FROM pending_requests WHERE id IN ({marks})", tuple(ids))
            self._lock_titles(cursor, cursor.fetchall())
            blacklist_clause, blacklist_params = '', []
            if user_id is not None:
                blacklist_clause = (f" AND NOT EXISTS (SELECT 1 FROM suggestion_blacklist b WHERE "
                                    f"b.tmdb_id=pending_requests.tmdb_id AND b.media_type=pending_requests.media_type "
                                    f"AND (b.created_by IS NULL OR b.created_by<>{ph}))")
                blacklist_params = [user_id]
            cursor.execute(f"SELECT id,tmdb_id,media_type FROM pending_requests WHERE status='rejected' "
                           f"AND id IN ({marks}){owner_clause}{blacklist_clause}{self._for_update()}",
                           (*params, *blacklist_params))
            # At most one delivery per title: a title already queued, sent or failed stays rejected here.
            eligible = self._first_undelivered_per_title(cursor, cursor.fetchall())
            if not eligible:
                conn.commit()
                return 0
            ids = [row[0] for row in eligible]
            marks = ','.join([ph] * len(ids))
            params = [*ids, *owner_params]
            # The title itself is requested again, so its alternative must not be delivered too.
            # Pending replacements are closed first (a concurrent generation can no longer claim
            # them); an alternative already queued is cancelled while it has not been sent. One
            # already sending or sent stays: requesting the original then is an explicit choice.
            cursor.execute(f"UPDATE request_replacements SET status='ignored',"
                           f"reason='Requested again; no alternative needed',checked_at=CURRENT_TIMESTAMP "
                           f"WHERE status='pending' AND delivery_id IN (SELECT id FROM pending_requests "
                           f"WHERE status='rejected' AND id IN ({marks}){owner_clause})", tuple(params))
            prefixed_clause, _ = ownership_clause(self.db_type, owner_id, include_unassigned, prefix='p.')
            cursor.execute(f"SELECT r.replacement_delivery_id FROM request_replacements r "
                           f"JOIN pending_requests p ON p.id=r.delivery_id WHERE p.status='rejected' "
                           f"AND r.replacement_delivery_id IS NOT NULL AND p.id IN ({marks}){prefixed_clause}",
                           tuple(params))
            alternatives = [row[0] for row in cursor.fetchall()]
            if alternatives:
                alt_marks = ','.join([ph] * len(alternatives))
                cursor.execute(f"UPDATE pending_requests SET status='rejected',decided_at=CURRENT_TIMESTAMP,"
                               f"last_error='Cancelled: the original title was requested again' "
                               f"WHERE status IN ('awaiting_approval','queued') AND id IN ({alt_marks})",
                               tuple(alternatives))
                cursor.execute(f"UPDATE request_replacements SET status='ignored',"
                               f"reason='Requested again; alternative cancelled',checked_at=CURRENT_TIMESTAMP "
                               f"WHERE replacement_delivery_id IN (SELECT id FROM pending_requests WHERE "
                               f"status='rejected' AND id IN ({alt_marks}))", tuple(alternatives))
            if remove_blacklist:
                for _, tmdb_id, media_type in eligible:
                    cursor.execute(f"DELETE FROM suggestion_blacklist WHERE tmdb_id={ph} AND media_type={ph}",
                                   (tmdb_id, media_type))
            cursor.execute(f"UPDATE pending_requests SET status='queued',retry_count=0,last_error=NULL,"
                           f"next_attempt_at=NULL,unavailable_since=NULL "
                           f"WHERE status='rejected' AND id IN ({marks}){owner_clause}",
                           tuple(params))
            changed = cursor.rowcount
            for row_id, tmdb_id, media_type in eligible:
                self._close_title_siblings(cursor, tmdb_id, media_type, row_id, None)
            conn.commit()
            return changed

    def get_job_watch_stats(self):
        """Count delivered titles per job and how many of them were watched afterwards.

        A title counts as watched once the recap watch sync recorded a play at or
        after its request (``recap_titles.watched_at``).

        :return: Dict mapping job id to ``{'requested': int, 'watched': int}``.
        """
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT p.job_id, COUNT(*), "
                "SUM(CASE WHEN rt.watched_at IS NOT NULL THEN 1 ELSE 0 END) "
                "FROM pending_requests p "
                "LEFT JOIN recap_titles rt ON rt.media_type = p.media_type AND rt.tmdb_id = p.tmdb_id "
                "WHERE p.status = 'submitted' AND p.job_id IS NOT NULL "
                "GROUP BY p.job_id"
            )
            return {int(row[0]): {'requested': int(row[1]), 'watched': int(row[2] or 0)}
                    for row in cursor.fetchall()}

    def list_blacklist(self):
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT tmdb_id,media_type,created_by,created_at FROM suggestion_blacklist ORDER BY created_at DESC")
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, row)) for row in cursor.fetchall()]

    def remove_blacklist(self, tmdb_id, media_type):
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"DELETE FROM suggestion_blacklist WHERE tmdb_id={ph} AND media_type={ph}",
                           (str(tmdb_id), media_type))
            conn.commit()
            return cursor.rowcount > 0

    def get_due_requests(self, max_items: int = 50) -> List[Dict[str, Any]]:
        """Return up to *max_items* queued rows whose next_attempt_at is due.

        Rows never attempted come first, then the least recently attempted, so rows waiting for an
        unreachable backend cannot monopolize a batch and starve the ones for a working backend.

        :param max_items: Maximum number of rows to return.
        :return: List of row dicts, never-attempted first, then oldest attempt, then oldest created.
        """
        now = self._utc_naive(datetime.now(timezone.utc))
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'

        query = f"""
            SELECT id, tmdb_id, media_type, user_id, payload, retry_count, job_id, execution_id,
                   unavailable_since
            FROM pending_requests
            WHERE status = 'queued'
              AND (next_attempt_at IS NULL OR next_attempt_at <= {placeholder})
            ORDER BY CASE WHEN last_attempt_at IS NULL THEN 0 ELSE 1 END, last_attempt_at, created_at ASC
            LIMIT {placeholder}
        """

        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (now, max_items))
                cols = [d[0] for d in cursor.description]
                return [dict(zip(cols, row)) for row in cursor.fetchall()]
        except Exception as e:
            self.logger.error("Failed to fetch due pending_requests: %s", e)
            return []

    def _update_pending_status(self, row_id: int, status: str, retry_count: int,
                               last_attempt_at: Optional[datetime] = None,
                               next_attempt_at: Optional[datetime] = None) -> None:
        """Internal helper - update status / retry columns on a pending_requests row."""
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        query = (f"UPDATE pending_requests SET status={placeholder}, retry_count={placeholder}"
                 f", last_attempt_at={placeholder}, next_attempt_at={placeholder}, unavailable_since=NULL"
                 f" WHERE id={placeholder}")
        db_last = self._utc_naive(last_attempt_at) if last_attempt_at is not None else None
        db_next = self._utc_naive(next_attempt_at) if next_attempt_at is not None else None
        params = (status, retry_count, db_last, db_next, row_id)
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, params)
                conn.commit()
        except Exception as e:
            self.logger.error("Failed to update pending_requests row %s: %s", row_id, e)

    def mark_pending_unavailable(self, row_id: int, next_attempt_at: datetime, error: str) -> bool:
        """Keep a row queued because its backend could not be reached; the retry count is not touched.

        ``unavailable_since`` is set on the first outage only and cleared by every other state change, so it
        measures continuous unavailability. Both datetimes are written by Python, never by the database clock.

        :param row_id: Primary key of the pending_requests row.
        :param next_attempt_at: Naive UTC time of the next eligible attempt.
        :param error: Short reason shown on the row.
        :return: True when the row was updated; False when it is no longer queued or sending (for example it
            was cancelled or rejected meanwhile) and was therefore left untouched.
        """
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(f"UPDATE pending_requests SET status='queued', last_attempt_at={ph}, "
                               f"next_attempt_at={ph}, last_error={ph}, "
                               f"unavailable_since=COALESCE(unavailable_since, {ph}) "
                               f"WHERE id={ph} AND status IN ('queued','submitting')",
                               (now, next_attempt_at, error[:500], now, row_id))
                updated = cursor.rowcount == 1
                conn.commit()
                return updated
        except Exception as e:
            self.logger.error("Failed to mark pending_requests row %s unavailable: %s", row_id, e)
            return False

    def mark_pending_submitting(self, row_id: int, retry_count: int) -> bool:
        """Claim a queued row for delivery, so concurrent workers and cancellations skip it.

        The claim only succeeds while the row is still ``queued``: a row rejected or
        cancelled after the worker read it (e.g. an alternative cancelled because its
        original was requested again) is never brought back to life.

        :param row_id: Primary key of the pending_requests row.
        :param retry_count: Current retry count (unchanged at this point).
        :return: True when this caller claimed the row and may deliver it.
        """
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(f"UPDATE pending_requests SET status='submitting', retry_count={ph}, "
                               f"last_attempt_at={ph}, next_attempt_at=NULL WHERE id={ph} AND status='queued'",
                               (retry_count, datetime.now(timezone.utc).replace(tzinfo=None), row_id))
                claimed = cursor.rowcount == 1
                conn.commit()
                return claimed
        except Exception as e:
            self.logger.error("Failed to claim pending_requests row %s: %s", row_id, e)
            return False

    def mark_pending_submitted(self, row_id: int, retry_count: int) -> None:
        """Mark a row as successfully submitted.

        :param row_id: Primary key of the pending_requests row.
        :param retry_count: Final retry count at time of success.
        """
        self._update_pending_status(row_id, 'submitted', retry_count)

    def mark_pending_failed(self, row_id: int, retry_count: int, error: str = None) -> None:
        """Mark a row as permanently failed (max retries exceeded).

        :param row_id: Primary key of the pending_requests row.
        :param retry_count: Final retry count.
        """
        self._update_pending_status(row_id, 'failed', retry_count,
                                    last_attempt_at=datetime.now(timezone.utc))
        if error:
            ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(f"UPDATE pending_requests SET last_error={ph} WHERE id={ph}", (error[:500], row_id))
                conn.commit()

    def increment_pending_retry(self, row_id: int, new_retry_count: int,
                                next_attempt_at: datetime) -> None:
        """Bump retry counter and schedule next attempt with exponential backoff.

        :param row_id: Primary key of the pending_requests row.
        :param new_retry_count: Incremented retry count.
        :param next_attempt_at: UTC datetime for next eligible attempt.
        """
        self._update_pending_status(row_id, 'queued', new_retry_count,
                                    last_attempt_at=datetime.now(timezone.utc),
                                    next_attempt_at=next_attempt_at)

    def reset_stale_inflight(self, cutoff_minutes: int = 10) -> int:
        """Reset 'submitting' rows that have been stuck longer than *cutoff_minutes*.

        Called at queue worker startup to recover from crashes.

        :param cutoff_minutes: Rows locked for longer than this are re-queued.
        :return: Number of rows reset.
        """
        cutoff = self._utc_naive(datetime.now(timezone.utc) - timedelta(minutes=cutoff_minutes))
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        query = (f"UPDATE pending_requests SET status='queued'"
                 f" WHERE status='submitting' AND last_attempt_at < {placeholder}")
        try:
            with self.get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(query, (cutoff,))
                reset = cursor.rowcount
                conn.commit()
                if reset:
                    self.logger.warning("reset_stale_inflight: re-queued %d stuck row(s).", reset)
                return reset
        except Exception as e:
            self.logger.error("Failed to reset stale in-flight rows: %s", e)
            return 0

    # ---------------------------------------------------------------------------
    # Auth-user methods (SuggestArr internal accounts - NOT external service users)
    # ---------------------------------------------------------------------------

