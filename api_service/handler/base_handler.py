"""
Base media handler with shared logic for Plex and Jellyfin handlers.
"""
import asyncio
import random
import re
from abc import ABC, abstractmethod
from api_service.services.llm.llm_service import (
    MAX_HISTORY_ITEMS, _normalize_title, get_recommendations_from_history, is_llm_configured,
)
from api_service.config.config import load_env_vars
from api_service.db.database_manager import DatabaseManager
from api_service.services.seer.seer_client import requires_request_approval
from api_service.services.library_content import load_library_content, merge_content_sets
from api_service.services.tmdb.title_match import best_title_match
from api_service.utils.asyncio_loop import gather_cancelling

# Seed origins whose rating was given inside SuggestArr (watched_media sources).
_OWN_RATING_ORIGINS = frozenset({'manual', 'csv_import', 'server'})


def _rotation_weight(seed):
    """How likely a seed is to be drawn when an AI job rotates its watch history (#611).

    Liked titles count quadratically (10 -> 16, 9 -> 9, 8 -> 4, 7 -> 1), an unrated watch counts like
    an 8, and a title rated 6 or lower counts 0: it is used only when liked titles run out.
    """
    try:
        rating = float(seed.get('rating'))
    except (TypeError, ValueError):
        return 4.0
    return (rating - 6) ** 2 if rating > 6 else 0.0


def _sample_seeds(seeds, count, rng=random):
    """Draw ``count`` seeds at random, weighted by ``_rotation_weight``, keeping their order.

    Weighted sampling without replacement (Efraimidis-Spirakis: the ``count`` largest
    ``u ** (1 / weight)``). Zero-weight seeds only fill the places liked titles cannot.
    """
    keyed = []
    for index, seed in enumerate(seeds):
        weight = _rotation_weight(seed)
        keyed.append((rng.random() ** (1 / weight) if weight > 0 else -1.0, index))
    picked = {index for _, index in sorted(keyed, reverse=True)[:count]}
    return [seed for index, seed in enumerate(seeds) if index in picked]


class BaseMediaHandler(ABC):
    """
    Abstract base class for media handlers (Plex, Jellyfin).
    
    Provides shared functionality for:
    - LLM source resolution
    - LLM recommendation processing
    - Initialization of common attributes
    
    Subclasses must:
    1. Call super().__init__() with required parameters
    2. Call self._populate_existing_content_sets() after initializing their client
    3. Implement _populate_existing_content_sets() to extract client-specific content
    4. Implement _request_llm_recommendation() for handler-specific request logic
    """

    # AI jobs only: draw the watched titles from the whole history instead of the top ones (#611).
    rotate_history = False

    
    library_unread = None  # why the media server's library is incomplete, set by the job

    def __init__(self, seer_client, tmdb_client, logger,
                 max_similar_movie, max_similar_tv, library_anime_map=None,
                 use_llm=None, request_delay=0, honor_seer_discovery=False,
                 seer_discovered_ids=None, dry_run=False, max_total_requests=None,
                 trakt_augmentor=None, max_content=10, feedback_repository=None,
                 feedback_owner_id=None, feedback_media_service=None,
                 watched_history_repository=None, simkl_augmentor=None, floppy_augmentor=None):
        """
        Initialize base media handler.
        
        Args:
            seer_client: Seer service API client
            tmdb_client: TMDb API client
            logger: Logger instance
            max_similar_movie: Max number of similar movies to request
            max_similar_tv: Max number of similar TV shows to request
            library_anime_map: Dict mapping library identifiers to is_anime boolean
            use_llm: Override for LLM mode
            request_delay: Seconds to wait between consecutive requests
            honor_seer_discovery: Whether to honor Seer discovery
            seer_discovered_ids: Set of "<media_type>:<tmdb_id>" keys requested directly in Seer
            dry_run: Whether to simulate requests
            max_total_requests: Maximum requestable items for the whole run
            trakt_augmentor: Optional MediaUserTraktAugmentor used to add Trakt
                watch-history seeds and merge fully-watched IDs into the skip set
            max_content: Max seeds to process after merging server + Trakt sources
             watched_history_repository: Repository for CSV and manually-added seeds
             simkl_augmentor: Optional MediaUserSimklAugmentor, the Simkl
                 equivalent of ``trakt_augmentor``. Both may be active at once;
                 overlapping titles collapse during seed merging.
             floppy_augmentor: Optional MediaUserFloppyAugmentor, same contract.
        """
        self.seer_client = seer_client
        self.tmdb_client = tmdb_client
        self.logger = logger
        self.max_similar_movie = max_similar_movie
        self.max_similar_tv = max_similar_tv
        self.max_content = int(max_content) if max_content else 10
        self.request_count = 0
        
        # Optimization: Pre-process existing_content into sets for O(1) lookups
        # Subclass must call _populate_existing_content_sets() after initialization
        self.existing_content_sets = {}
        
        self.library_anime_map = library_anime_map or {}
        self.request_delay = request_delay
        self.honor_seer_discovery = bool(honor_seer_discovery)
        self.seer_discovered_ids = {
            str(item_id) for item_id in (seer_discovered_ids or set())
        }
        self.dry_run = dry_run
        self.dry_run_items = []
        self._dry_run_processed_ids = set()
        self.max_total_requests = int(max_total_requests) if max_total_requests else None
        self._request_slots_reserved = 0
        self._request_limit_lock = asyncio.Lock()
        self.trakt_augmentor = trakt_augmentor
        self.feedback_repository = feedback_repository
        self.feedback_owner_id = feedback_owner_id
        # Which media backend the ids belong to, so an ownerless job can resolve them
        # through a verified account link ('jellyfin', 'emby' or 'plex').
        self.feedback_media_service = feedback_media_service
        self.watched_history_repository = watched_history_repository
        self._feedback_signal_cache = {}
        self._feedback_owner_cache = {}
        self.simkl_augmentor = simkl_augmentor
        self.floppy_augmentor = floppy_augmentor
        # Free-text taste description from the recommendation job; only the LLM path reads it.
        self.llm_context = None

        # Determine LLM mode
        if use_llm is not None:
            self.use_llm = use_llm
        else:
            config = load_env_vars()
            if config.get('ENABLE_ADVANCED_ALGORITHM', False):
                if is_llm_configured(config):
                    self.use_llm = True
                else:
                    self.logger.warning(
                        "ENABLE_ADVANCED_ALGORITHM is True but LLM is not configured. "
                        "AI-powered recommendations will be disabled."
                    )
                    self.use_llm = False
            else:
                self.use_llm = False

    def _user_at_pending_cap(self, user_id):
        """Tell whether a media user already has the job's maximum of suggestions awaiting approval.

        Lets a handler skip the user before spending TMDb or LLM calls; the
        authoritative check still runs at enqueue time.

        :param user_id: Media user id (None for rows without a media user).
        :return: True when the job caps pending approvals and the user is at the cap.
        """
        # shortcut: only the Jellyfin/Emby and Plex handlers check this early; discover, list
        # import and Trakt jobs stop at enqueue, after their API calls. Add calls there if it matters.
        context = getattr(self.seer_client, 'queue_context', None)
        if not isinstance(context, dict) or context.get('job_id') is None:
            return False
        limit = int(context.get('max_pending_approvals_per_user') or 0)
        if limit <= 0 or not requires_request_approval(
            context.get('delivery_mode', 'inherit'), load_env_vars().get('REQUIRE_REQUEST_APPROVAL', False)
        ):
            return False
        if DatabaseManager().count_pending_approvals(context['job_id'], user_id) < limit:
            return False
        self.logger.info("Skipping user %s: %d suggestion(s) already awaiting approval in this job.",
                         user_id, limit)
        return True

    def _has_request_capacity(self):
        """Return whether this run can still request more media."""
        return self.max_total_requests is None or self._request_slots_reserved < self.max_total_requests

    async def _reserve_request_slot(self):
        """Reserve one request slot if the job-level cap allows it."""
        if self.max_total_requests is None:
            return True

        async with self._request_limit_lock:
            if self._request_slots_reserved >= self.max_total_requests:
                return False
            self._request_slots_reserved += 1
            return True

    async def _release_request_slot(self):
        """Release a previously reserved request slot."""
        if self.max_total_requests is None:
            return

        async with self._request_limit_lock:
            self._request_slots_reserved = max(self._request_slots_reserved - 1, 0)

    async def _augment_user_provider(self, media_user_identity_id, augmentor_attr, origin, label):
        """Fetch one watch-tracker's history for a media user, additively.

        Shared by the Trakt and Simkl paths, which differ only in which
        augmentor they read and how their seeds are tagged.

        Merges fully-watched TMDB IDs into ``existing_content_sets`` (so they
        are skipped like already-owned content) and returns normalized seed
        dicts for the caller to process. A missing augmentor, missing link, or
        any provider failure is a silent no-op returning ``[]``.
        """
        augmentor = getattr(self, augmentor_attr, None)
        if not augmentor or not media_user_identity_id:
            return []

        augmentation = await augmentor.augment(media_user_identity_id)
        if augmentation is None:
            return []

        total_watched = sum(len(v) for v in augmentation.watched_ids.values())
        self.logger.info(
            "%s: media user identity %s → %d seeds, %d watched IDs",
            label, media_user_identity_id, len(augmentation.seed_items), total_watched,
        )

        for media_type in ("movie", "tv"):
            watched = augmentation.watched_ids.get(media_type)
            if watched:
                self.existing_content_sets.setdefault(media_type, set()).update(watched)

        seeds = list(augmentation.seed_items)
        for seed in seeds:
            seed['source_origin'] = origin
            self._mark_source_origin(seed.get('source_obj'), origin)
        return seeds

    def _augment_user_managed_history(self, media_user_identity_id):
        """Load CSV/manual seeds and exclude them from future suggestions."""
        repository = self.watched_history_repository
        if repository is None or not media_user_identity_id:
            return []
        try:
            seeds = repository.get_watched_media_seeds(media_user_identity_id)
        except Exception as exc:
            self.logger.warning('Could not load imported watch history: %s', exc)
            return []
        for seed in seeds:
            media_type, tmdb_id = seed.get('media_type'), seed.get('tmdb_id')
            if media_type in {'movie', 'tv'} and tmdb_id:
                self.existing_content_sets.setdefault(media_type, set()).add(str(tmdb_id))
        # Excluded seeds are kept so _merge_seeds can also drop the server's copy.
        if seeds:
            self.logger.info('Managed watch history: media user identity %s → %d seed(s)',
                             media_user_identity_id, len(seeds))
        return seeds

    async def add_available_content(self):
        """Treat titles Seer and Radarr/Sonarr report as already in the library.

        The media-server scan only sees items that carry a TMDB ID; Seer's
        availability also covers items matched through TVDB or IMDb. Goes through
        the shared owned-content policy with the library this handler already
        loaded, so the media server is not scanned twice. Skipped when "Exclude
        Downloaded Content" is off for this run. Works without a Seer client (direct
        Radarr/Sonarr backend): only the other sources are used.

        :raises LibraryUnreadError: When titles already in the library cannot be told apart.
        """
        merge_content_sets(
            self.existing_content_sets,
            await load_library_content(
                load_env_vars(), self.seer_client, media_server_content=self.existing_content_sets,
                unread=self.library_unread,
            ),
        )

    async def _augment_user_trakt(self, media_user_identity_id):
        """Fetch a media user's Trakt watch history additively."""
        return await self._augment_user_provider(
            media_user_identity_id, "trakt_augmentor", "trakt_history", "Trakt",
        )

    async def _augment_user_simkl(self, media_user_identity_id):
        """Fetch a media user's Simkl watch history additively."""
        return await self._augment_user_provider(
            media_user_identity_id, "simkl_augmentor", "simkl_history", "Simkl",
        )

    async def _augment_user_floppy(self, media_user_identity_id):
        """Fetch a media user's Floppy watch history additively."""
        return await self._augment_user_provider(
            media_user_identity_id, "floppy_augmentor", "floppy_history", "Floppy",
        )

    def _merge_seeds(self, seeds):
        """Merge server, Trakt, and Simkl seeds; sort by date, dedup, cap to max_content.

        Each seed dict must have: ``tmdb_id``, ``media_type``, ``date`` (Unix
        timestamp). Seeds without ``date`` sort last.  Duplicate
        ``(media_type, tmdb_id)`` pairs keep the newest entry (first seen in
        descending sort). Titles any seed marks ``excluded`` are dropped entirely.
        Seeds of a media type this job does not request (its ``max_similar_*`` is 0)
        are dropped before the cap, so they cannot take the job's ``max_content`` slots.

        Returns the merged list truncated to ``self.max_content`` items. An AI job with
        ``rotate_history`` instead draws up to ``max_content`` seeds (``MAX_HISTORY_ITEMS`` per media
        type at most) from
        the whole list, weighted towards liked titles (#611), so each run sees a different slice.
        """
        if not seeds:
            return []

        # Excluded titles stay "already watched" but say nothing about taste,
        # whichever source (server, Trakt, managed history) reported them.
        seen = {(s.get("media_type"), str(s.get("tmdb_id", ""))) for s in seeds if s.get("excluded")}
        # A rating given in SuggestArr wins over one imported from Trakt for the same title.
        own_rated = {(s.get("media_type"), str(s.get("tmdb_id", ""))) for s in seeds
                     if s.get("rating") is not None and s.get("source_origin") in _OWN_RATING_ORIGINS}
        deduped = []
        def seed_sort_key(seed):
            rating = seed.get('rating')
            try:
                rating = float(rating) if rating is not None else -1
            except (TypeError, ValueError):
                rating = -1
            # Explicit scores are stronger taste signals than an implicit recent watch.
            return (rating >= 0, rating, seed.get('date', 0) or 0)

        # Another source may win the dedup below, so carry the anime flag over to every copy.
        anime = {(s.get("media_type"), str(s.get("tmdb_id", ""))) for s in seeds if s.get("is_anime")}
        seeds = [{**s, "is_anime": True} if (s.get("media_type"), str(s.get("tmdb_id", ""))) in anime else s
                 for s in seeds]

        type_limits = {'movie': self.max_similar_movie, 'tv': self.max_similar_tv}
        other_type = 0
        for s in sorted(seeds, key=seed_sort_key, reverse=True):
            key = (s.get("media_type"), str(s.get("tmdb_id", "")))
            if key in seen or not s.get("tmdb_id"):
                continue
            if type_limits.get(s.get("media_type"), 1) <= 0:
                seen.add(key)
                other_type += 1
                continue
            if key in own_rated and s.get("source_origin") not in _OWN_RATING_ORIGINS:
                continue
            seen.add(key)
            deduped.append(s)

        if not deduped and other_type:
            self.logger.info(
                "No seeds of this job's media type; %d seed(s) of other media types skipped",
                other_type,
            )
        # Each media type's prompt holds at most MAX_HISTORY_ITEMS titles: draw no more than reach them.
        media_types = {seed.get("media_type") for seed in deduped}
        rotate_count = min(self.max_content, MAX_HISTORY_ITEMS * len(media_types))
        if self.use_llm and self.rotate_history and len(deduped) > rotate_count:
            self.logger.info("AI history rotation: drew %d of %d merged seeds", rotate_count, len(deduped))
            # Strongest first is kept, since the order of the full list is preserved.
            return _sample_seeds(deduped, rotate_count)
        if len(deduped) > self.max_content:
            self.logger.info(
                "Merged seeds capped from %d to %d (max_content)",
                len(deduped), self.max_content,
            )
        return deduped[:self.max_content]

    def _mark_source_origin(self, source_obj, origin):
        """Attach private origin metadata to a TMDb source object."""
        if isinstance(source_obj, dict) and origin:
            source_obj['_source_origin'] = origin
        return source_obj

    @staticmethod
    def _mark_anime_source(source_obj, is_anime):
        """Attach the anime flag of a watched title to its TMDb source object.

        :param source_obj: TMDb source dict, or any other value, which is left alone.
        :param is_anime: Whether the watched title comes from an anime library.
        :return: The same source object.
        """
        if isinstance(source_obj, dict) and is_anime:
            source_obj['_is_anime'] = True
        return source_obj

    @staticmethod
    def _feedback_profile_id(user):
        if isinstance(user, dict):
            user = user.get("id") or user.get("Id")
        return None if user is None else str(user)

    # Fallbacks used when no repository is attached, so ranking keeps the behaviour it
    # had before the vocabulary moved onto the mixin.
    _DEFAULT_POSITIVE_WEIGHTS = {'seen_liked': 2, 'interested': 2, 'watching_elsewhere': 1, 'save_for_later': 1}
    _DEFAULT_NEGATIVE_FEEDBACK = {'not_interested', 'already_seen', 'seen_liked',
                                  'seen_disliked', 'too_similar', 'watching_elsewhere'}

    def _positive_weights(self):
        """How strongly each rating promotes a candidate that survives suppression.

        Read from the repository so a new rating cannot be registered in one place and
        silently ignored here.
        """
        weights = getattr(self.feedback_repository, 'POSITIVE_WEIGHTS', None)
        if not isinstance(weights, dict):
            return dict(self._DEFAULT_POSITIVE_WEIGHTS)
        return dict(weights)

    def _negative_feedback(self):
        """Ratings that remove a candidate outright."""
        negative = getattr(self.feedback_repository, 'NEGATIVE_FEEDBACK', None)
        if not isinstance(negative, (set, frozenset)):
            return set(self._DEFAULT_NEGATIVE_FEEDBACK)
        return set(negative)

    def _feedback_owner_for(self, profile_id):
        """Resolve whose feedback applies to this media user, or None.

        A job carries an owner only when one was configured. For an ownerless job the
        feedback still belongs to somebody: the SuggestArr user who has verified that
        this media account is theirs. Falling back to that link is what lets personal
        ratings work on the default automation, which has no owner.

        Resolution is per media user, so one viewer's ratings can never widen into
        another's. It is cached per run because it is a database round trip and a
        recommendation run asks repeatedly for the same handful of users.
        """
        if self.feedback_repository is None or profile_id is None:
            return None
        if self.feedback_owner_id is not None:
            return self.feedback_owner_id
        if profile_id in self._feedback_owner_cache:
            return self._feedback_owner_cache[profile_id]
        owner = None
        resolve = getattr(self.feedback_repository, 'resolve_suggestion_owner', None)
        if callable(resolve) and self.feedback_media_service:
            try:
                owner = resolve(self.feedback_media_service, profile_id)
            except Exception as exc:
                self.logger.warning("Could not resolve the feedback owner for this media user: %s", exc)
                owner = None
        self._feedback_owner_cache[profile_id] = owner
        return owner

    def _feedback_signals(self, media_type, user):
        """Load personal signals without sending them to TMDb or the LLM provider."""
        profile_id = self._feedback_profile_id(user)
        owner_id = self._feedback_owner_for(profile_id)
        if owner_id is None or profile_id is None or self.feedback_repository is None:
            return {}
        cache_key = (profile_id, media_type)
        if cache_key not in self._feedback_signal_cache:
            try:
                self._feedback_signal_cache[cache_key] = self.feedback_repository.get_suggestion_feedback_signals(
                    owner_id, profile_id, media_type,
                )
            except Exception as exc:
                self.logger.warning("Could not load personal recommendation feedback: %s", exc)
                self._feedback_signal_cache[cache_key] = {}
        return self._feedback_signal_cache[cache_key]

    def _taste_profile(self, media_type, user):
        """Load the recent ratings that steer generation, or {} when unavailable.

        Steering is an improvement, not a guarantee: if this cannot be read the run
        continues unsteered and _apply_feedback_ranking still removes rated titles.
        """
        profile_id = self._feedback_profile_id(user)
        owner_id = self._feedback_owner_for(profile_id)
        if owner_id is None or profile_id is None or self.feedback_repository is None:
            return {}
        try:
            return self.feedback_repository.get_taste_profile(
                owner_id, profile_id, media_type,
            )
        except Exception as exc:
            self.logger.warning("Could not load the personal taste profile: %s", exc)
            return {}

    def _apply_feedback_ranking(self, media_items, media_type, user):
        """Promote positive feedback and suppress negative feedback locally.

        Dry-runs retain suppressed candidates so the exclusion remains observable.
        """
        signals = self._feedback_signals(media_type, user)
        if not signals:
            return list(media_items or [])

        positive_weights = self._positive_weights()
        negative = self._negative_feedback()
        ranked = []
        for position, item in enumerate(media_items or []):
            if not isinstance(item, dict):
                continue
            feedback = signals.get(str(item.get('id')))
            if feedback in negative:
                if not self.dry_run:
                    self.logger.info(
                        "Skipping %s tmdb:%s due to personal feedback '%s'.",
                        media_type, item.get('id'), feedback,
                    )
                    continue
                filter_results = dict(item.get('filter_results') or {'passed': True})
                filter_results['personal_feedback'] = {
                    'passed': False,
                    'label': 'Personal feedback',
                    'reason': feedback.replace('_', ' '),
                }
                filter_results['passed'] = False
                item = {**item, 'filter_results': filter_results}
            ranked.append((positive_weights.get(feedback, 0), position, item))

        ranked.sort(key=lambda entry: (-entry[0], entry[1]))
        return [entry[2] for entry in ranked]

    @staticmethod
    def _history_key(item):
        title = str(item.get("title") or "").strip().lower()
        media_type = str(item.get("type") or item.get("media_type") or "").strip().lower()
        return (title, media_type)

    @staticmethod
    def _llm_history_item(seed):
        """Return the compact, preference-safe LLM context for one seed."""
        metadata = seed.get("source_obj") if isinstance(seed.get("source_obj"), dict) else {}
        genres = []
        for genre in metadata.get("genres") or []:
            name = genre.get("name") if isinstance(genre, dict) else genre
            if isinstance(name, str) and name.strip():
                genres.append(name.strip())

        return {
            "title": seed["title"],
            "year": seed.get("year"),
            "media_type": seed.get("media_type"),
            "genres": genres[:4],
            # A completed/recent watch is context, not proof of a preference.
            "preference_signal": seed.get("preference_signal", "recent_watch"),
            "rating": seed.get("rating"),
            "source_origin": seed.get("source_origin"),
            # Picks the request profile later; it is not part of the prompt.
            "is_anime": bool(seed.get("is_anime")),
        }

    def _excludes_downloaded(self):
        """Whether this run skips titles already in the library ("Exclude downloaded").

        Without a request client there is no per-run choice, so the library is excluded.
        """
        return getattr(self.seer_client, 'exclude_downloaded', True)

    @abstractmethod
    def _populate_existing_content_sets(self):
        """
        Populate existing_content_sets from client-specific existing content.
        
        Must be implemented by subclasses to extract existing content from 
        Plex or Jellyfin clients and convert to sets for fast lookups.
        
        Example implementation for PlexHandler:
            if self.plex_client.existing_content:
                for media_type, items in self.plex_client.existing_content.items():
                    self.existing_content_sets[media_type] = {
                        str(item.get('tmdb_id')) for item in items if item.get('tmdb_id')
                    }
        """
        pass
    
    async def _resolve_llm_source(self, source_title: str, item_type: str) -> dict:
        """
        Resolve an LLM-suggested source title to a TMDB metadata object.
        
        Strips episode notation (e.g. "Dan Da Dan - S02E12" → "Dan Da Dan") 
        before searching, so that series-level titles are looked up correctly on TMDB.
        
        Args:
            source_title: The title of the watched item that inspired the recommendation
            item_type: 'movie' or 'tv'
            
        Returns:
            TMDB metadata dict, or a fallback sentinel dict if not found
        """
        if source_title:
            # Strip episode codes like "- S02E12" or "- s02e12" that may appear in titles
            clean_title = re.sub(r'\s*[-–]\s*S\d+E\d+.*', '', source_title, flags=re.IGNORECASE).strip()
            
            if item_type == 'movie':
                results = await self.tmdb_client.search_movie(clean_title)
            else:
                results = await self.tmdb_client.search_tv(clean_title)
            
            if results:
                self.logger.debug(f"Resolved LLM source '{clean_title}' to TMDB ID {results[0].get('id')}")
                return results[0]
            
            self.logger.warning(f"Could not resolve LLM source title '{clean_title}' on TMDB.")
        
        return {"id": 0, "name": "LLM Recommendation"}
    
    async def process_llm_recommendations(self, user_or_history_items, history_items_or_item_type, item_type_or_max_results, max_results=None):
        """
        Pass history to LLM, resolve TMDb IDs in parallel, and request them.
        
        Args:
            user_or_history_items: User object (new call form) or history items (legacy call form)
            history_items_or_item_type: History items (new call form) or item_type (legacy call form)
            item_type_or_max_results: Item type (new call form) or max_results (legacy call form)
            max_results: Maximum recommendations per watched title (new call form only)
        """
        if max_results is None:
            # Backward-compatible call form:
            # process_llm_recommendations(history_items, item_type, max_results)
            user = None
            history_items = user_or_history_items
            item_type = history_items_or_item_type
            max_results = item_type_or_max_results
        else:
            # New call form:
            # process_llm_recommendations(user, history_items, item_type, max_results)
            user = user_or_history_items
            history_items = history_items_or_item_type
            item_type = item_type_or_max_results

        if max_results <= 0:
            return

        history_origins = {
            self._history_key(item): item.get("source_origin")
            for item in (history_items or [])
            if item.get("source_origin")
        }
        # The service strips years and episode codes from source_title, so do the same here.
        # The prompt keeps the first item of a title, so that item decides here too.
        anime_titles = {}
        for item in history_items or []:
            anime_titles.setdefault(_normalize_title(str(item.get("title") or "")), bool(item.get("is_anime")))
        
        self.logger.info(f"Delegating up to {max_results} {item_type} recommendations per watched title to LLM service.")
        
        llm_recommendations = await get_recommendations_from_history(
            history_items,
            max_results,
            item_type,
            taste_profile=self._taste_profile(item_type, user),
            job_context=self.llm_context,
            filters={
                "with_original_language": self.tmdb_client.language_filter,
                "release_year_gte": self.tmdb_client.release_year_filter,
                "release_year_lte": self.tmdb_client.release_year_filter_to,
                "vote_average_gte": self.tmdb_client.tmdb_threshold / 10 if self.tmdb_client.tmdb_threshold else None,
            },
        )
        
        if not llm_recommendations:
            self.logger.warning("LLM returned no recommendations.")
            return
        
        search_fn = self.tmdb_client.search_movie if item_type == 'movie' else self.tmdb_client.search_tv
        
        async def resolve(rec):
            """Fetch TMDB data for the recommended item and its source in parallel."""
            rec_results, source_obj = await gather_cancelling(
                search_fn(rec.get("title"), rec.get("year")),
                self._resolve_llm_source(rec.get("source_title"), item_type),
            )
            source_key = (str(rec.get("source_title") or "").strip().lower(), str(item_type).strip().lower())
            self._mark_source_origin(source_obj, history_origins.get(source_key))
            self._mark_anime_source(
                source_obj, anime_titles.get(_normalize_title(str(rec.get("source_title") or "")), False),
            )
            return rec, best_title_match(rec_results, rec.get("title"), rec.get("year")), source_obj
        
        resolved = await gather_cancelling(*[resolve(rec) for rec in llm_recommendations])
        feedback_signals = self._feedback_signals(item_type, user)
        positive_weights = self._positive_weights()
        resolved = sorted(
            resolved,
            key=lambda entry: -positive_weights.get(
                feedback_signals.get(str(entry[1].get('id'))) if entry[1] else None,
                0,
            ),
        )
        
        request_tasks = []
        for rec, best_match, source_obj in resolved:
            if not best_match:
                continue
            
            filter_result = self.tmdb_client._apply_filters(best_match, item_type)
            best_match['filter_results'] = filter_result
            
            if not filter_result.get('passed', False):
                self.logger.info(
                    "Skipping LLM %s recommendation '%s': failed configured filters (%s)",
                    item_type,
                    best_match.get('title') or best_match.get('name') or 'Unknown',
                    ', '.join(k for k, v in filter_result.items() 
                             if k != 'passed' and isinstance(v, dict) and v.get('passed') is False)
                )
                continue

            check_keywords = (isinstance(getattr(self.tmdb_client, 'excluded_keyword_ids', None), set)
                              and self.tmdb_client.excluded_keyword_ids)
            # Search results carry no movie country, so the country check waits for the same details call.
            check_country = (callable(getattr(self.tmdb_client, 'needs_country_details', None))
                             and self.tmdb_client.needs_country_details(best_match) is True)
            if check_keywords or check_country:
                details = await self.tmdb_client._get_item_details(best_match['id'], item_type)
                reason = None
                if details is None:
                    reason = 'TMDb details unavailable'
                elif check_keywords and self.tmdb_client._get_excluded_keywords(details):
                    reason = 'excluded TMDb keyword'
                elif check_country:
                    country = self.tmdb_client._country_result(details.get('countries') or [])
                    if not country['passed']:
                        reason = f"country of origin: {country['reason']}"
                if reason:
                    self.logger.info(
                        "Skipping LLM %s recommendation '%s': %s",
                        item_type, best_match.get('title') or best_match.get('name') or 'Unknown', reason,
                    )
                    continue

            if (
                item_type == 'movie'
                and getattr(self.tmdb_client, 'only_first_movie_in_collection', False)
                and not await self.tmdb_client.is_first_movie_in_collection(best_match['id'])
            ):
                self.logger.info(
                    "Skipping LLM movie recommendation '%s': not the first movie in its collection",
                    best_match.get('title', 'Unknown'),
                )
                continue
            
            best_match['rationale'] = rec.get('rationale')
            if user is None:
                request_tasks.append(self._request_llm_recommendation(best_match, item_type, source_obj))
            else:
                request_tasks.append(self._request_llm_recommendation(best_match, item_type, source_obj, user))
        
        if request_tasks:
            self.logger.info(f"LLM matched {len(request_tasks)} {item_type} items to TMDb.")
            await gather_cancelling(*request_tasks)
    
    @abstractmethod
    async def _request_llm_recommendation(self, media, item_type, source_obj, user=None):
        """
        Request a single LLM recommendation.
        
        Must be implemented by subclasses to handle Plex/Jellyfin-specific request logic.
        
        Args:
            media: Media item dict from TMDb search
            item_type: 'movie' or 'tv'
            source_obj: Source TMDB metadata object
            user: Optional user context for handlers that require user-specific requests
        """
        pass
