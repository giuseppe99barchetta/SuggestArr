"""Per-user feedback for queued suggestions.

Feedback intentionally remains separate from the global suggestion blacklist: it is
scoped to the authenticated SuggestArr user and the linked media profile.
"""

import json

from api_service.db.components.suggestion_ownership import ownership_clause


# What a person can say about a title, and the optional reason they give. Shared by the
# Requests and AI Search routes so the two pages accept exactly the same ratings.
FEEDBACK_VALUES = {'interested', 'not_interested', 'already_seen', 'seen_liked',
                   'seen_disliked', 'too_similar', 'save_for_later',
                   'watching_elsewhere'}
FEEDBACK_REASONS = {'genre', 'provider', 'content', 'title', 'other'}


class SuggestionFeedbackMixin:
    # Feedback that stops a title being suggested again. The two "seen" verdicts belong
    # here even though one is positive: the user has already watched the title, so
    # re-suggesting it is exactly the annoyance the rating was meant to end.
    # 'watching_elsewhere' belongs here for the same reason: the user wants to watch it
    # on another streaming service, so it should not be re-suggested or downloaded.
    NEGATIVE_FEEDBACK = {'not_interested', 'already_seen', 'seen_liked', 'seen_disliked',
                         'too_similar', 'watching_elsewhere'}

    # What each rating says about taste, and how loudly. These are deliberately not one
    # signed scale: "I want to watch this" and "I watched it and loved it" are different
    # claims, and the weaker one should not be described to the model as enjoyment.
    # 'already_seen' is absent on purpose. Having watched a title is not a verdict on it,
    # so it suppresses the title while teaching nothing. 'too_similar' is absent too: it
    # is a complaint about repetition in the list, not about the title itself.
    # 'watching_elsewhere' is an approved pick the user plans to watch on another service,
    # so it teaches light interest (matching save_for_later) without claiming it was watched.
    # The strength mirrors the ranking weights below: a watched verdict and active
    # interest both weigh 2, bookmarking weighs 1. What differs is what they are
    # evidence of, which is why the prompt keeps all three apart.
    TASTE_FEEDBACK = {
        'seen_liked': ('liked', 'watched'),
        'interested': ('liked', 'strong'),
        'watching_elsewhere': ('liked', 'weak'),
        'save_for_later': ('liked', 'weak'),
        'seen_disliked': ('disliked', 'watched'),
        'not_interested': ('disliked', 'weak'),
    }

    # How strongly each rating promotes a surviving candidate during local ranking. This
    # is deliberately separate from TASTE_FEEDBACK: "watched and loved" and "want to
    # watch" are equally strong reasons to rank something up, but only the first is
    # evidence of enjoyment, so the prompt must keep them apart even though ranking
    # need not. These weights are unchanged from before the prompt work.
    POSITIVE_WEIGHTS = {
        'seen_liked': 2,
        'interested': 2,
        'watching_elsewhere': 1,
        'save_for_later': 1,
    }

    # Titles carried into the recommendation prompt, newest first. The cap is what keeps
    # prompt cost flat as the feedback table grows; suppression stays with the existing
    # post-generation filter, which is not bounded by this number.
    TASTE_PROFILE_LIMIT = 15

    def _feedback_placeholder(self):
        return '%s' if self.db_type in ('mysql', 'mariadb', 'postgres') else '?'

    @staticmethod
    def _feedback_media_user_id(value):
        return '' if value is None else str(value)

    def _feedback_suggestion(self, cursor, suggestion_id, owner_id, media_user_ids=None,
                             include_unassigned=False, include_owned_list_imports=False):
        ph = self._feedback_placeholder()
        query = f"SELECT tmdb_id, media_type, user_id, payload FROM pending_requests WHERE id={ph}"
        params = [suggestion_id]
        owner_clause, owner_params = ownership_clause(self.db_type, owner_id, include_unassigned)
        query += owner_clause
        params.extend(owner_params)
        cursor.execute(query, tuple(params))
        row = cursor.fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row[3] or '{}')
        except (TypeError, json.JSONDecodeError):
            payload = {}
        media_user_id = self._feedback_media_user_id(payload.get('_user_id', row[2]))
        owned_list = (include_owned_list_imports and owner_id is not None and not include_unassigned
                      and media_user_id == '' and payload.get('_source_id') == 'list_import')
        if not owned_list and media_user_ids is not None and media_user_id not in {str(value) for value in media_user_ids}:
            return None
        return str(row[0]), row[1], media_user_id

    def set_suggestion_feedback(self, suggestion_id, owner_id, user_id, feedback,
                                reason_type=None, reason_text=None, media_user_ids=None,
                                include_unassigned=False, title=None, year=None, include_owned_list_imports=False):
        """Store one user's feedback for a suggestion they are allowed to view."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            suggestion = self._feedback_suggestion(cursor, suggestion_id, owner_id, media_user_ids,
                                                   include_unassigned, include_owned_list_imports)
            if not suggestion:
                return None
            tmdb_id, media_type, media_user_id = suggestion
        return self.set_media_feedback(
            user_id, media_user_id, tmdb_id, media_type, feedback, reason_type, reason_text,
            title, year,
        )

    def _stored_media_title(self, cursor, tmdb_id, media_type):
        """Look up a title and year already held for this item, or (None, None).

        Read from the metadata cached when the item was first suggested, rather than
        taken from the caller. That keeps every path consistent without any client
        needing to know that the recommendation prompt wants names, and avoids trusting
        a title supplied by the browser.
        """
        ph = self._feedback_placeholder()
        try:
            cursor.execute(
                f"SELECT title, release_date FROM metadata WHERE media_id={ph} AND media_type={ph}",
                (str(tmdb_id), media_type),
            )
            row = cursor.fetchone()
        except Exception:
            return None, None
        if not row:
            return None, None
        released = str(row[1] or '')[:4]
        return row[0], (int(released) if released.isdigit() else None)

    def set_media_feedback(self, user_id, media_user_id, tmdb_id, media_type, feedback,
                           reason_type=None, reason_text=None, title=None, year=None):
        """Store feedback after the caller has verified access to the media item.

        The title and year are denormalised on purpose: the recommendation prompt needs
        names, and resolving hundreds of TMDb ids back to titles on every scheduled run
        would be both slow and an avoidable third-party call. A caller that does not
        supply them has them filled in from stored metadata, so feedback saved anywhere
        still reaches the taste profile.
        """
        ph = self._feedback_placeholder()
        media_user_id = self._feedback_media_user_id(media_user_id)
        title = title.strip()[:500] if isinstance(title, str) and title.strip() else None
        try:
            year = int(year) if year is not None else None
        except (TypeError, ValueError):
            year = None
        with self.get_connection() as conn:
            cursor = conn.cursor()
            if title is None:
                title, stored_year = self._stored_media_title(cursor, tmdb_id, media_type)
                if year is None:
                    year = stored_year
            if self.db_type == 'sqlite':
                query = f"""
                    INSERT INTO suggestion_feedback
                        (user_id, media_user_id, tmdb_id, media_type, feedback, reason_type, reason_text, title, year)
                    VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
                    ON CONFLICT(user_id, media_user_id, tmdb_id, media_type) DO UPDATE SET
                        feedback=excluded.feedback, reason_type=excluded.reason_type,
                        reason_text=excluded.reason_text,
                        title=COALESCE(excluded.title, suggestion_feedback.title),
                        year=COALESCE(excluded.year, suggestion_feedback.year),
                        updated_at=CURRENT_TIMESTAMP
                """
            elif self.db_type == 'postgres':
                query = f"""
                    INSERT INTO suggestion_feedback
                        (user_id, media_user_id, tmdb_id, media_type, feedback, reason_type, reason_text, title, year)
                    VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
                    ON CONFLICT(user_id, media_user_id, tmdb_id, media_type) DO UPDATE SET
                        feedback=EXCLUDED.feedback, reason_type=EXCLUDED.reason_type,
                        reason_text=EXCLUDED.reason_text,
                        title=COALESCE(EXCLUDED.title, suggestion_feedback.title),
                        year=COALESCE(EXCLUDED.year, suggestion_feedback.year),
                        updated_at=CURRENT_TIMESTAMP
                """
            else:
                query = f"""
                    INSERT INTO suggestion_feedback
                        (user_id, media_user_id, tmdb_id, media_type, feedback, reason_type, reason_text, title, year)
                    VALUES ({ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph}, {ph})
                    ON DUPLICATE KEY UPDATE feedback=VALUES(feedback), reason_type=VALUES(reason_type),
                        reason_text=VALUES(reason_text),
                        title=COALESCE(VALUES(title), title), year=COALESCE(VALUES(year), year),
                        updated_at=CURRENT_TIMESTAMP
                """
            cursor.execute(query, (user_id, media_user_id, tmdb_id, media_type, feedback, reason_type,
                                   reason_text, title, year))
            conn.commit()
        return {
            'feedback': feedback,
            'reason_type': reason_type,
            'reason_text': reason_text,
            'media_user_id': media_user_id,
            'tmdb_id': str(tmdb_id),
            'media_type': media_type,
        }

    def clear_suggestion_feedback(self, suggestion_id, owner_id, user_id, media_user_ids=None,
                                  include_unassigned=False, include_owned_list_imports=False):
        """Remove only the caller's feedback for a visible suggestion."""
        with self.get_connection() as conn:
            cursor = conn.cursor()
            suggestion = self._feedback_suggestion(cursor, suggestion_id, owner_id, media_user_ids,
                                                   include_unassigned, include_owned_list_imports)
            if not suggestion:
                return False
            tmdb_id, media_type, media_user_id = suggestion
        return self.clear_media_feedback(user_id, media_user_id, tmdb_id, media_type)

    def clear_media_feedback(self, user_id, media_user_id, tmdb_id, media_type):
        """Delete feedback after the caller has verified access to the media item."""
        ph = self._feedback_placeholder()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"DELETE FROM suggestion_feedback WHERE user_id={ph} AND media_user_id={ph} "
                f"AND tmdb_id={ph} AND media_type={ph}",
                (user_id, self._feedback_media_user_id(media_user_id), str(tmdb_id), media_type),
            )
            removed = cursor.rowcount > 0
            conn.commit()
        return removed

    def get_suggestion_feedback(self, cursor, user_id, tmdb_id, media_type, media_user_id):
        """Return feedback for one internal user/profile/media tuple, if present."""
        ph = self._feedback_placeholder()
        cursor.execute(
            f"SELECT feedback, reason_type, reason_text FROM suggestion_feedback "
            f"WHERE user_id={ph} AND media_user_id={ph} AND tmdb_id={ph} AND media_type={ph}",
            (user_id, self._feedback_media_user_id(media_user_id), str(tmdb_id), media_type),
        )
        row = cursor.fetchone()
        return {'feedback': row[0], 'reason_type': row[1], 'reason_text': row[2]} if row else None

    def get_suggestion_feedback_signals(self, user_id, media_user_id, media_type):
        """Return feedback values used for local ranking for one user/profile."""
        ph = self._feedback_placeholder()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT tmdb_id, feedback FROM suggestion_feedback "
                f"WHERE user_id={ph} AND media_user_id={ph} AND media_type={ph}",
                (user_id, self._feedback_media_user_id(media_user_id), media_type),
            )
            return {str(row[0]): row[1] for row in cursor.fetchall()}

    def list_media_feedback(self, user_id, media_user_id):
        """Return every rating one user/profile has saved, with its optional reason."""
        ph = self._feedback_placeholder()
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT tmdb_id, media_type, feedback, reason_type, reason_text FROM suggestion_feedback "
                f"WHERE user_id={ph} AND media_user_id={ph}",
                (user_id, self._feedback_media_user_id(media_user_id)),
            )
            return [{'tmdb_id': str(row[0]), 'media_type': row[1], 'feedback': row[2],
                     'reason_type': row[3], 'reason_text': row[4]} for row in cursor.fetchall()]

    def list_negative_feedback_titles(self, user_id, media_user_id, media_type):
        """Return ``{'tmdb_id', 'title', 'year'}`` for titles this user dismissed or has seen.

        Only values in ``NEGATIVE_FEEDBACK`` count (never interested / saved for later).
        The title may be None for feedback saved before the column existed.
        """
        ph = self._feedback_placeholder()
        marks = ','.join([ph] * len(self.NEGATIVE_FEEDBACK))
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT tmdb_id, title, year FROM suggestion_feedback "
                f"WHERE user_id={ph} AND media_user_id={ph} AND media_type={ph} AND feedback IN ({marks}) "
                f"ORDER BY updated_at DESC",
                (user_id, self._feedback_media_user_id(media_user_id), media_type, *sorted(self.NEGATIVE_FEEDBACK)),
            )
            return [{'tmdb_id': str(row[0]), 'title': row[1], 'year': row[2]} for row in cursor.fetchall()]

    @staticmethod
    def _empty_taste_profile():
        return {'loved': [], 'interested': [], 'saved': [], 'disliked': [], 'uninterested': []}

    # Where each (kind, strength) pair lands in the profile the prompt reads. Keeping the
    # buckets separate is what lets the prompt say "watched and enjoyed" about one group,
    # "wants to watch" about another, and "bookmarked" about the weakest.
    _TASTE_BUCKETS = {
        ('liked', 'watched'): 'loved',
        ('liked', 'strong'): 'interested',
        ('liked', 'weak'): 'saved',
        ('disliked', 'watched'): 'disliked',
        ('disliked', 'weak'): 'uninterested',
    }

    def get_taste_profile(self, user_id, media_user_id, media_type, limit=None):
        """Return the recent ratings that shape the recommendation prompt.

        Only rows that carry a title are usable, so feedback saved before the title
        column existed is skipped rather than sent to the model as a bare id.

        :return: Dict of {'title', 'year'} lists, newest first, in four buckets:
            'loved'        — watched and explicitly liked
            'liked'        — wanted to watch, but enjoyment is unconfirmed
            'disliked'     — watched and explicitly disliked
            'uninterested' — did not appeal, not necessarily watched
        """
        if user_id is None:
            return self._empty_taste_profile()
        limit = self.TASTE_PROFILE_LIMIT if limit is None else limit
        if limit <= 0:
            return self._empty_taste_profile()
        ph = self._feedback_placeholder()
        marks = ','.join([ph] * len(self.TASTE_FEEDBACK))
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT title, year, feedback FROM suggestion_feedback "
                f"WHERE user_id={ph} AND media_user_id={ph} AND media_type={ph} "
                f"AND feedback IN ({marks}) AND title IS NOT NULL "
                f"ORDER BY updated_at DESC LIMIT {ph}",
                (user_id, self._feedback_media_user_id(media_user_id), media_type,
                 *sorted(self.TASTE_FEEDBACK), limit),
            )
            profile = self._empty_taste_profile()
            for title, year, feedback in cursor.fetchall():
                signal = self.TASTE_FEEDBACK.get(feedback)
                if signal:
                    profile[self._TASTE_BUCKETS[signal]].append({'title': title, 'year': year})
            return profile

    def should_skip_feedback(self, job_owner_id, tmdb_id, media_type, media_user_id):
        """Whether personal negative feedback should suppress a future automated queue item."""
        if job_owner_id is None:
            return False
        ph = self._feedback_placeholder()
        marks = ','.join([ph] * len(self.NEGATIVE_FEEDBACK))
        with self.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT 1 FROM suggestion_feedback WHERE user_id={ph} AND media_user_id={ph} "
                f"AND tmdb_id={ph} AND media_type={ph} AND feedback IN ({marks})",
                (job_owner_id, self._feedback_media_user_id(media_user_id), str(tmdb_id), media_type,
                 *sorted(self.NEGATIVE_FEEDBACK)),
            )
            return cursor.fetchone() is not None
