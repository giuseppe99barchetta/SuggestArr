import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from api_service.db.recap_repository import insert_ignore


def _wall_clock(value) -> Optional[datetime]:
    """Read a database time (datetime or SQLite text) as a naive wall-clock time.

    The time zone is dropped without converting: ``requested_at`` is written by the
    database's own CURRENT_TIMESTAMP, so comparing it with that same clock's "now"
    keeps day, week and month boundaries in the database's time zone on every engine.
    """
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip()[:19])
        except ValueError:
            return None
    return value.replace(tzinfo=None) if isinstance(value, datetime) else None


def period_starts(now: datetime) -> Dict[str, tuple]:
    """Start of the current and the previous day, week (Monday) and month.

    :param now: Current time on the database clock.
    :return: Dict of stat key to ``(current_start, previous_start)``.
    """
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week = today - timedelta(days=today.weekday())
    month = today.replace(day=1)
    previous_month = (month - timedelta(days=1)).replace(day=1)
    return {
        'today': (today, today - timedelta(days=1)),
        'this_week': (week, week - timedelta(days=7)),
        'this_month': (month, previous_month),
    }


def period_counts(timestamps, now: datetime) -> Dict[str, Dict[str, int]]:
    """Count requests in the current day, week and month, and in the previous ones.

    Comparing a half-finished week with a whole previous week would always look like a
    drop, so each previous period is cut at the same elapsed time as the current one.

    :param timestamps: Request times on the database clock.
    :param now: Current time on the same clock.
    :return: ``{'current': {...}, 'previous': {...}}``, each keyed by
        'today', 'this_week' and 'this_month'.
    """
    current, previous = {}, {}
    for key, (start, previous_start) in period_starts(now).items():
        # Both windows include their "now", so a request exactly one period ago counts.
        same_point = previous_start + (now - start)
        current[key] = sum(1 for moment in timestamps if start <= moment <= now)
        previous[key] = sum(1 for moment in timestamps
                            if previous_start <= moment < start and moment <= same_point)
    return {'current': current, 'previous': previous}


class AiSearchMixin:
    def set_ai_feedback(self, tmdb_id: str, media_type: str, feedback: str,
                        title: str = None, year: int = None, rationale: str = None) -> None:
        """Insert or update a like/dislike feedback for an AI search result.

        :param feedback: 'like' or 'dislike'.
        """
        if feedback not in ('like', 'dislike'):
            raise ValueError("feedback must be 'like' or 'dislike'")
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if self.db_type in ('mysql', 'mariadb'):
                cursor.execute(
                    f"REPLACE INTO ai_search_feedback (tmdb_id, media_type, feedback, title, year, rationale) VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder})",
                    (str(tmdb_id), media_type, feedback, title, year, rationale),
                )
            else:
                cursor.execute(
                    f"INSERT INTO ai_search_feedback (tmdb_id, media_type, feedback, title, year, rationale) VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}) ON CONFLICT(tmdb_id, media_type) DO UPDATE SET feedback=excluded.feedback, title=excluded.title, year=excluded.year, rationale=excluded.rationale, created_at=CURRENT_TIMESTAMP",
                    (str(tmdb_id), media_type, feedback, title, year, rationale),
                )
            conn.commit()

    def delete_ai_feedback(self, tmdb_id: str, media_type: str) -> None:
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"DELETE FROM ai_search_feedback WHERE tmdb_id = {placeholder} AND media_type = {placeholder}",
                (str(tmdb_id), media_type),
            )
            conn.commit()

    def get_all_ai_feedback(self):
        """Return list of all feedback rows as dicts (tmdb_id, media_type, feedback, title, year)."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT tmdb_id, media_type, feedback, title, year FROM ai_search_feedback")
            rows = cursor.fetchall()
            out = []
            for r in rows:
                out.append({
                    'tmdb_id': str(r[0]),
                    'media_type': r[1],
                    'feedback': r[2],
                    'title': r[3],
                    'year': r[4],
                })
            return out

    def get_ai_dislike_ids(self, media_type: str = None) -> set:
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if media_type:
                cursor.execute(
                    f"SELECT tmdb_id FROM ai_search_feedback WHERE feedback = 'dislike' AND media_type = {placeholder}",
                    (media_type,),
                )
            else:
                cursor.execute("SELECT tmdb_id FROM ai_search_feedback WHERE feedback = 'dislike'")
            return {str(r[0]) for r in cursor.fetchall()}

    def get_ai_likes(self, media_type: str = None):
        """Return liked items as list of {title, year, media_type} dicts."""
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if media_type:
                cursor.execute(
                    f"SELECT title, year, media_type FROM ai_search_feedback WHERE feedback = 'like' AND media_type = {placeholder} AND title IS NOT NULL",
                    (media_type,),
                )
            else:
                cursor.execute("SELECT title, year, media_type FROM ai_search_feedback WHERE feedback = 'like' AND title IS NOT NULL")
            return [{'title': r[0], 'year': r[1], 'media_type': r[2]} for r in cursor.fetchall()]

    def get_ai_dislikes(self, media_type: str = None):
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if media_type:
                cursor.execute(
                    f"SELECT title, year, media_type FROM ai_search_feedback WHERE feedback = 'dislike' AND media_type = {placeholder} AND title IS NOT NULL",
                    (media_type,),
                )
            else:
                cursor.execute("SELECT title, year, media_type FROM ai_search_feedback WHERE feedback = 'dislike' AND title IS NOT NULL")
            return [{'title': r[0], 'year': r[1], 'media_type': r[2]} for r in cursor.fetchall()]

    def record_ai_seen(self, items) -> None:
        """Record a batch of (tmdb_id, media_type) tuples as already-recommended."""
        if not items:
            return
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        rows = [(str(t), m) for t, m in items if t]
        if not rows:
            return
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if self.db_type in ('mysql', 'mariadb'):
                cursor.executemany(
                    f"REPLACE INTO ai_search_seen (tmdb_id, media_type) VALUES ({placeholder}, {placeholder})",
                    rows,
                )
            else:
                cursor.executemany(
                    f"INSERT INTO ai_search_seen (tmdb_id, media_type) VALUES ({placeholder}, {placeholder}) ON CONFLICT(tmdb_id, media_type) DO UPDATE SET last_seen=CURRENT_TIMESTAMP",
                    rows,
                )
            conn.commit()

    def get_titles_for_tmdb_ids(self, media_type: str, ids, limit: int = 150) -> List[Dict[str, Any]]:
        """Return ``{'title', 'year'}`` for the ids whose title is cached in ``metadata``.

        Only titles actually known are returned: ids with no cached row, a NULL/empty title
        or the ``'Unknown Title'`` placeholder written by ``save_metadata`` are skipped, so
        the AI is never told to avoid a title we cannot name.

        :param media_type: 'movie' or 'tv'; ``metadata`` is looked up per type.
        :param ids: Iterable of TMDB ids.
        :param limit: Stop once this many titles were found.
        """
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        wanted = sorted({str(i) for i in ids if i})
        found: List[Dict[str, Any]] = []
        with self.get_connection() as conn:
            cursor = conn.cursor()
            for start in range(0, len(wanted), 500):
                if len(found) >= limit:
                    break
                chunk = wanted[start:start + 500]
                marks = ','.join([placeholder] * len(chunk))
                cursor.execute(
                    f"SELECT title, release_date FROM metadata "
                    f"WHERE media_type = {placeholder} AND media_id IN ({marks})",
                    (media_type, *chunk),
                )
                for title, released in cursor.fetchall():
                    title = (title or '').strip()
                    if not title or title == 'Unknown Title':
                        continue
                    year = str(released or '')[:4]
                    found.append({'title': title, 'year': int(year) if year.isdigit() else None})
        return found[:limit]

    def get_ai_seen_ids(self, media_type: str = None) -> set:
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if media_type:
                cursor.execute(
                    f"SELECT tmdb_id FROM ai_search_seen WHERE media_type = {placeholder}",
                    (media_type,),
                )
            else:
                cursor.execute("SELECT tmdb_id FROM ai_search_seen")
            return {str(r[0]) for r in cursor.fetchall()}

    def clear_ai_seen(self, media_type: str = None) -> int:
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if media_type:
                cursor.execute(
                    f"DELETE FROM ai_search_seen WHERE media_type = {placeholder}",
                    (media_type,),
                )
            else:
                cursor.execute("DELETE FROM ai_search_seen")
            count = cursor.rowcount
            conn.commit()
            return count

    # Recent AI searches kept per user, and the longest query stored (fits MySQL's VARCHAR(512)).
    AI_SEARCH_HISTORY_LIMIT = 5
    AI_SEARCH_QUERY_MAX = 500

    def _history_placeholder(self) -> str:
        return '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'

    def add_ai_search_history(self, user_id: int, query: str) -> None:
        """Record a search as the user's most recent, keeping only the newest few.

        A repeated query moves to the top instead of appearing twice.

        :param user_id: SuggestArr account id.
        :param query: The search text as typed.
        """
        query = (query or '').strip()[:self.AI_SEARCH_QUERY_MAX]
        if not query:
            return
        ph = self._history_placeholder()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"DELETE FROM ai_search_history WHERE user_id = {ph} AND query = {ph}", (user_id, query))
            cursor.execute(f"INSERT INTO ai_search_history (user_id, query) VALUES ({ph}, {ph})", (user_id, query))
            cursor.execute(f"SELECT id FROM ai_search_history WHERE user_id = {ph} ORDER BY id DESC", (user_id,))
            stale = [row[0] for row in cursor.fetchall()[self.AI_SEARCH_HISTORY_LIMIT:]]
            if stale:
                cursor.execute(f"DELETE FROM ai_search_history WHERE id IN ({','.join([ph] * len(stale))})", tuple(stale))
            conn.commit()

    def get_ai_search_history(self, user_id: int) -> List[str]:
        """Return the user's recent searches, newest first.

        :param user_id: SuggestArr account id.
        :return: Up to AI_SEARCH_HISTORY_LIMIT query strings.
        """
        ph = self._history_placeholder()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT query FROM ai_search_history WHERE user_id = {ph} ORDER BY id DESC LIMIT {ph}",
                (user_id, self.AI_SEARCH_HISTORY_LIMIT),
            )
            return [row[0] for row in cursor.fetchall()]

    def clear_ai_search_history(self, user_id: int) -> None:
        """Forget all recent searches of one user.

        :param user_id: SuggestArr account id.
        """
        ph = self._history_placeholder()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"DELETE FROM ai_search_history WHERE user_id = {ph}", (user_id,))
            conn.commit()

    def save_ai_search_requester(self, identity_id: int, media_type: str, tmdb_id: str,
                                 rationale: Optional[str]) -> None:
        """Remember that a media account asked for a title through AI Search, keeping its first request.

        :param identity_id: ``media_user_identities`` id of the requester's verified account.
        :param media_type: 'movie' or 'tv'.
        :param tmdb_id: TMDb id of the requested title.
        :param rationale: What this person searched for.
        """
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                insert_ignore(self.db_type, 'ai_search_requests',
                              'media_user_identity_id, media_type, tmdb_id, rationale',
                              f'VALUES ({ph}, {ph}, {ph}, {ph})'),
                (identity_id, media_type, str(tmdb_id), rationale))
            conn.commit()

    def _in_filter(self, column: str, values: Optional[List[Any]]) -> tuple:
        """Build the SQL condition keeping only rows whose column holds one of the values.

        :param column: Column to compare.
        :param values: Values to keep; an empty list matches nothing.
        :return: ``(condition, params)``. NULL never matches.
        """
        if not values:
            return '1=0', []
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        return f"{column} IN ({','.join([ph] * len(values))})", list(values)

    def _own_ai_requests(self, identity_ids: List[int]) -> tuple:
        """Subquery with the AI Search requests of some media accounts, one row per title.

        One person can hold accounts on two servers; a single row per title keeps joins from
        counting it twice.

        :param identity_ids: ``media_user_identities`` ids; an empty list gives no rows.
        :return: ``(parenthesised SELECT, params)``.
        """
        condition, params = self._in_filter('media_user_identity_id', identity_ids)
        return ("""(SELECT media_type, tmdb_id, rationale, requested_at FROM ai_search_requests
                     WHERE id IN (SELECT MAX(id) FROM ai_search_requests
                                  WHERE """ + condition + ' GROUP BY media_type, tmdb_id))', params)

    def get_ai_search_requests(self, page: int = 1, per_page: int = 12, sort_by: str = 'date-desc',
                               identity_ids: Optional[List[int]] = None) -> Dict[str, Any]:
        """Get requests made via AI Search, paginated and sorted.

        A restricted list shows each title with that person's own search and date, even when
        someone else, or a job, had requested the title first.

        :param page: Page number (1-based).
        :param per_page: Results per page.
        :param sort_by: Sort key - one of 'date-desc', 'date-asc', 'title-asc', 'title-desc'.
        :param identity_ids: ``media_user_identities`` ids to restrict to, or None for every request.
        :return: Dict with 'data', 'total', 'total_pages', 'current_page', 'per_page'.
        """
        self.logger.debug("Retrieving AI search requests: page=%d, per_page=%d, sort_by=%s", page, per_page, sort_by)

        if identity_ids is None:
            asked, source, params = 'r', '', []
            condition = "AND r.tmdb_source_id = 'ai_search'"
        else:
            own, params = self._own_ai_requests(identity_ids)
            asked, condition = 'o', ''
            source = f"JOIN {own} o ON o.tmdb_id = r.tmdb_request_id AND o.media_type = r.media_type"

        sort_mapping = {
            'date-desc': f'{asked}.requested_at DESC',
            'date-asc': f'{asked}.requested_at ASC',
            'title-asc': 'm.title ASC',
            'title-desc': 'm.title DESC',
        }
        order_by_clause = sort_mapping.get(sort_by, sort_mapping['date-desc'])
        placeholder = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'

        count_query = f"""
            SELECT COUNT(*)
            FROM requests r
            {source}
            JOIN metadata m ON r.tmdb_request_id = m.media_id AND r.media_type = m.media_type
            WHERE r.requested_by = 'SuggestArr'
            {condition}
        """

        select_query = f"""
            SELECT
                r.tmdb_request_id, r.media_type, {asked}.requested_at, {asked}.rationale,
                m.title, m.overview, m.poster_path, m.release_date, m.rating,
                m.backdrop_path, m.logo_path
            FROM requests r
            {source}
            JOIN metadata m ON r.tmdb_request_id = m.media_id AND r.media_type = m.media_type
            WHERE r.requested_by = 'SuggestArr'
            {condition}
            ORDER BY {order_by_clause}
            LIMIT {placeholder} OFFSET {placeholder}
        """

        with self.get_connection() as conn:
            cursor = conn.cursor()

            cursor.execute(count_query, tuple(params))
            total = (cursor.fetchone() or [0])[0]

            offset = (page - 1) * per_page
            cursor.execute(select_query, (*params, per_page, offset))
            rows = cursor.fetchall()

        items = []
        for row in rows:
            items.append({
                "request_id": row[0],
                "media_type": row[1],
                "requested_at": row[2],
                "rationale": row[3],
                "title": row[4],
                "overview": row[5],
                "poster_path": row[6],
                "release_date": row[7],
                "rating": round(row[8], 2) if row[8] is not None else None,
                "backdrop_path": row[9],
                "logo_path": row[10],
            })

        total_pages = max(1, (total + per_page - 1) // per_page)
        return {
            "data": items,
            "total": total,
            "total_pages": total_pages,
            "current_page": page,
            "per_page": per_page,
        }

    def get_requests_stats(self, user_ids: Optional[List[str]] = None,
                           identity_ids: Optional[List[int]] = None) -> Dict[str, Any]:
        """Get statistics about requests: total, today, this week, and this month counts.

        :param user_ids: Media-user ids to restrict to, or None for every request.
        :param identity_ids: With ``user_ids``, also count the AI Search requests of these
            ``media_user_identities`` ids. A title is counted once however it was requested.
        :return: Dict with the current counts and, under 'previous', their trend baseline.
        """
        self.logger.debug("Retrieving request statistics")
        table, params = 'requests', []
        if user_ids is not None:
            own, own_params = self._own_ai_requests(identity_ids or [])
            condition, user_params = self._in_filter('r.user_id', [str(user_id) for user_id in user_ids])
            table = f"""(SELECT r.requested_by, COALESCE(o.requested_at, r.requested_at) AS requested_at
                         FROM requests r
                         LEFT JOIN {own} o ON o.tmdb_id = r.tmdb_request_id AND o.media_type = r.media_type
                         WHERE {condition} OR o.tmdb_id IS NOT NULL) mine"""
            params = [*own_params, *user_params]

        with self.get_connection() as conn:
            cursor = conn.cursor()

            # Total requests query
            total_query = f"""
                SELECT COUNT(*) FROM {table}
                WHERE requested_by = 'SuggestArr'
            """

            cursor.execute(total_query, tuple(params))
            total_result = cursor.fetchone()
            total = total_result[0] if total_result else 0

            # Period counts and their trend baseline come from one query and one clock,
            # the database's own, which is also what wrote requested_at.
            cursor.execute("SELECT CURRENT_TIMESTAMP")
            now = _wall_clock(cursor.fetchone()[0])
            since = min(previous for _, previous in period_starts(now).values())
            ph = '%s' if self.db_type in ['mysql', 'mariadb', 'postgres'] else '?'
            cursor.execute(
                f"SELECT requested_at FROM {table} WHERE requested_by = 'SuggestArr' AND requested_at >= {ph}",
                (*params, since.strftime('%Y-%m-%d %H:%M:%S')),
            )
            moments = [moment for moment in (_wall_clock(row[0]) for row in cursor.fetchall()) if moment]
            counts = period_counts(moments, now)

            return {
                "total": total,
                "approved": 0,  # Not handled on your side
                "pending": 0,   # Not handled on your side
                **counts['current'],
                "previous": counts['previous'],
            }

    def list_ai_search_people(self, provider: str) -> List[Dict[str, Any]]:
        """Accounts that can be added to someone's AI Search.

        Active, not opted out and holding a *verified* link to ``provider``; the same
        proof of identity AI Search already demands before it reads a person's history.

        :param provider: Configured media server ('plex', 'jellyfin', 'emby').
        :return: ``[{'id', 'username', 'external_user_id', 'external_username'}]`` ordered by username.
        """
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT u.id, u.username, p.external_user_id, p.external_username "
                "FROM auth_users u JOIN user_media_profiles p ON p.user_id = u.id "
                f"WHERE u.is_active = 1 AND u.ai_search_shareable = 1 AND p.provider = {ph} "
                "AND p.verified = 1 AND p.external_user_id IS NOT NULL AND p.external_user_id <> '' "
                "ORDER BY u.username",
                (str(provider).lower(),),
            )
            return [{'id': row[0], 'username': row[1], 'external_user_id': str(row[2]),
                     'external_username': row[3]} for row in cursor.fetchall()]

    def get_ai_search_shareable(self, user_id: int) -> bool:
        """Whether other accounts may include this person in their AI Search (default yes)."""
        ph = '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(f"SELECT ai_search_shareable FROM auth_users WHERE id = {ph}", (user_id,))
            row = cursor.fetchone()
        return bool(row[0]) if row and row[0] is not None else True
