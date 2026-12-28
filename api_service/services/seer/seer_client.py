import aiohttp
import asyncio
from api_service.exceptions.api_exceptions import BackendUnavailableError
from datetime import datetime, timezone
from urllib.parse import urlsplit, urlunsplit
from typing import Dict, List, Set
from api_service.services.http.base_client import BaseHTTPClient
from api_service.config.logger_manager import LoggerManager
from api_service.config.config import load_env_vars
from api_service.db.database_manager import DatabaseManager
from api_service.services.request_sources import is_tmdb_metadata_source_id
from api_service.utils.ssrf_guard import normalize_base_url

BATCH_SIZE = 20  # Number of requests fetched per batch
HTTP_OK = {200, 201, 202}  # Include 202 Accepted for async operations
PENDING_REQUEST_STATUSES = {1, "1", "pending", "PENDING"}
MEDIA_PAGE_SIZE = 100  # Number of media items fetched per page when loading availability
# Seer MediaStatus values that mean the title is already in the library:
# 4 = PARTIALLY_AVAILABLE, 5 = AVAILABLE (same values in Overseerr and Jellyseerr).
# Seer tracks regular and 4K availability separately (status / status4k).
AVAILABLE_MEDIA_STATUSES = {4, 5}
# How far along a title is, by Seer MediaStatus (2 pending, 3 processing, 4 partial, 5 available).
MEDIA_STATUS_ORDER = {1: 'pending', 2: 'processing', 3: 'partial', 4: 'available'}
MEDIA_STATUS_RANK = {2: 1, 3: 2, 4: 3, 5: 4}


def media_play_url(media):
    """Seer's link to play a title on the media server, when it is in the library.

    Jellyseerr/Seerr call it ``mediaUrl`` (Jellyfin, Emby or Plex), Overseerr
    ``plexUrl``; the 4K copy's link is used when only that copy is available.
    Only http(s) links are returned, as the value ends up in a page link.

    :param media: One item of Seer's media list.
    :return: The URL, or None.
    """
    candidates = []
    if media.get('status') in AVAILABLE_MEDIA_STATUSES:
        candidates += [media.get('mediaUrl'), media.get('plexUrl')]
    if media.get('status4k') in AVAILABLE_MEDIA_STATUSES:
        candidates += [media.get('mediaUrl4k'), media.get('plexUrl4k')]
    for url in candidates:
        if isinstance(url, str) and urlsplit(url.strip()).scheme.lower() in ('http', 'https'):
            url = url.strip()
            # Longer would not fit the stored column; a cut link would not play anything.
            return url if len(url) <= 500 else None
    return None


def normalize_seer_url(url):
    """Bind remote request IDs to the configured instance, without credentials."""
    parts = urlsplit(normalize_base_url(url.strip()))
    if parts.scheme.lower() not in ('http', 'https') or not parts.hostname or parts.username or parts.password:
        raise ValueError('Invalid Seer base URL')
    host = parts.hostname.lower()
    if ':' in host:
        host = f'[{host}]'
    port = parts.port
    if port and (parts.scheme.lower(), port) not in (('http', 80), ('https', 443)):
        host += f':{port}'
    if parts.query or parts.fragment:
        raise ValueError('Invalid Seer base URL')
    return urlunsplit((parts.scheme.lower(), host, parts.path.rstrip('/'), '', ''))


def parse_seer_timestamp(value):
    """Parse remote ISO timestamps as naive UTC for all database adapters."""
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace('Z', '+00:00'))
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


class SeerPermissionError(Exception):
    """A Seer identity was authenticated but cannot use an endpoint."""


def _as_bool(value):
    """Normalize bool-like config values."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def requires_request_approval(delivery_mode, global_default):
    if delivery_mode == 'manual':
        return True
    if delivery_mode == 'automatic':
        return False
    return _as_bool(global_default)


class SeerClient(BaseHTTPClient):
    """
    A client to interact with the Seer service API for handling media requests and authentication.
    """

    # Set while a delivery runs when Seer could not be reached (network error, timeout, 502/503/504).
    _transport_failed = False
    _last_status = None  # HTTP status of the last answer from Seer
    _last_error = None  # error message of the last failed answer from Seer
    
    # Override HTTP_OK to include 202 Accepted for async operations
    HTTP_OK = {200, 201, 202}
    # Seconds to wait before retrying a request that Seer answered 403 for the
    # configured user, before falling back to the API key.
    PERMISSION_RETRY_DELAY = 1

    def __init__(self, api_url, api_key, seer_user_name=None, seer_password=None, session_token=None,
                number_of_seasons="all", exclude_downloaded=True, exclude_watched=True,
                anime_profile_config=None, request_first_season_only=False, queue_context=None):
        """
        Initializes the SeerClient with the API URL and logs in the user.
        :param anime_profile_config: Dict with anime/default profile routing settings.
            Expected keys: 'anime_movie', 'anime_tv', optionally 'default_movie', 'default_tv'.
            Each value is a dict with optional keys: serverId, profileId, rootFolder, tags, languageProfileId.
        """
        super().__init__()
        self.api_url = normalize_base_url(api_url)
        self.guard_outbound = True
        self.private_urls = self.allowed_urls = (self.api_url,)
        self.api_key = api_key
        self.username = seer_user_name
        self.password = seer_password
        self.session_token = session_token
        self.is_logged_in = False
        self._login_lock = None
        self.number_of_seasons = number_of_seasons
        self.request_first_season_only = _as_bool(request_first_season_only)
        self.pending_requests = set()
        self.exclude_downloaded = exclude_downloaded
        self.exclude_requested = exclude_watched
        self.anime_profile_config = anime_profile_config or {}
        self.queue_context = queue_context or {}
        self._jellyfin_seer_user_ids = {}
        self.logger.debug("SeerClient initialized with API URL: %s", api_url)

    def _resolve_tv_seasons(self):
        """Return Seer seasons payload for TV requests."""
        if self.request_first_season_only:
            return [1]

        if self.number_of_seasons in (None, "", "all", 0, "0"):
            return "all"

        return list(range(1, int(self.number_of_seasons) + 1))
        
    async def init(self):
        """
        Asynchronous initialization method to fetch all requests.
        This is typically called after creating an instance of SeerClient
        to ensure that the requests cache is populated.
        """
        self.logger.debug("Initializing SeerClient...")
        await self.fetch_all_requests()

    def _get_auth_headers(self, use_cookie, api_user=None):
        """Prepare headers and cookies based on `use_cookie` flag.

        :param use_cookie: Authenticate with the session cookie instead of the API key.
        :param api_user: Seer user id to act as when using the API key (``X-Api-User``).
        :return: Tuple of (headers, cookies).
        """
        headers = {'Content-Type': 'application/json', 'accept': 'application/json'}
        cookies = {}

        if use_cookie and self.session_token:
            cookies['connect.sid'] = self.session_token
        elif not use_cookie:
            headers['X-Api-Key'] = self.api_key
            if api_user is not None:
                headers['X-Api-User'] = str(api_user)

        return headers, cookies

    async def _make_request(self, method, endpoint, data=None, use_cookie=False, retries=3, delay=2,
                            raise_on_permission=False, api_user=None):
        """Unified API request handling with retry logic and error handling."""
        url = f"{self.api_url}/{endpoint}"
        for attempt in range(retries):
            self.logger.debug("Attempt %d for request to %s", attempt + 1, url)

            headers, cookies = self._get_auth_headers(use_cookie, api_user)
            # Only the last attempt tells whether Seer was reached: an earlier timeout followed by a
            # real answer (even a 400) is a verdict on the request, not an outage.
            self._transport_failed = False

            # Use shared session but override headers/cookies for this request
            # since aiohttp allows passing request-level headers/cookies
            session = await self._get_session()
            try:
                async with session.request(method, url, json=data, headers=headers, cookies=cookies, timeout=self.REQUEST_TIMEOUT) as response:
                    self.logger.debug("Received response with status %d for request to %s", response.status, url)
                    self._last_status = response.status
                    if response.status in HTTP_OK:
                        return await response.json()
                    elif response.status == 403:
                        resp = await response.json()
                        message = resp.get('message') or resp.get('error', '')
                        self.logger.error(
                            f"Request to {url} failed with status: {response.status}, {message}"
                        )
                        # Quota/permission errors won't be resolved by repeated login attempts.
                        lower_message = message.lower()
                        if (
                            'quota' in lower_message
                            or 'permission' in lower_message
                            or 'not authorized' in lower_message
                        ):
                            if raise_on_permission and (
                                'permission' in lower_message or 'not authorized' in lower_message
                            ):
                                raise SeerPermissionError(message)
                            return None
                        # Local login only refreshes cookie authentication, never an API key.
                        if attempt < retries - 1:
                            if use_cookie:
                                self.logger.debug("Retrying login due to 403")
                                await self.login()
                        else:
                            return None
                    elif response.status == 404 and attempt < retries - 1:
                        if use_cookie:
                            self.logger.debug("Retrying login due to status 404")
                            await self.login()
                    else:
                        if response.status in (502, 503, 504):
                            self._transport_failed = True
                        resp = await response.json()
                        self._last_error = str(resp.get('message') or resp.get('error', 'Unknown error'))
                        self.logger.error(
                            f"Request to {url} failed with status: {response.status}, {self._last_error}"
                        )
            except aiohttp.ClientError as e:
                self.logger.error(f"Client error during request to {url}: {e}")
                self._transport_failed = True
            await asyncio.sleep(delay)
        return None

    async def login(self):
        """Authenticate with the Seer service and obtain a session token."""
        if self._login_lock is None:
            self._login_lock = asyncio.Lock()

        async with self._login_lock:
            if self.is_logged_in:
                self.logger.debug("Already logged in.")
                return

        login_url = f"{self.api_url}/api/v1/auth/local"
        self.logger.debug("Logging in to %s", login_url)
        session = await self._get_session()
        try:
            async with session.post(login_url, json={"email": self.username, "password": self.password}, timeout=self.REQUEST_TIMEOUT) as response:
                self.logger.debug("Login response status: %d", response.status)
                # Seer writes the session to its store while streaming the login
                # body and only completes the response afterwards. Consume the
                # body so the session exists before the next request is sent;
                # otherwise the first request after login can be rejected with a
                # 403 that looks like a permission error.
                await response.read()
                if response.status in self.HTTP_OK and 'connect.sid' in response.cookies:
                    self.session_token = response.cookies['connect.sid'].value
                    self.is_logged_in = True
                    self.logger.info("Successfully logged in as %s", self.username)
                else:
                    self.session_token = None
                    self.is_logged_in = False
                    if response.status in (502, 503, 504):
                        self._transport_failed = True
                    self.logger.error("Login failed: %d", response.status)
        except asyncio.TimeoutError:
            self.session_token = None
            self.is_logged_in = False
            self.logger.error("Login request to %s timed out.", login_url)
            self._transport_failed = True

    async def get_all_users(self, max_users=100):
        """Fetch all users from the Seer service API, returning a list of user IDs, names, and local status."""
        self.logger.debug("Fetching all users with max_users=%d", max_users)
        data = await self._make_request("GET", f"api/v1/user?take={max_users}")
        if data:
            self.logger.debug("Fetched users data: %s", data)
            return [
                {
                    'id': user['id'],
                    'name': user.get('displayName', user.get('jellyfinUsername', 'Unknown User')),
                    'email': user.get('email'),
                    'isLocal': user.get('plexUsername') is None and user.get('jellyfinUsername') is None
                }
                for user in data.get('results', [])
            ]
        return []

    async def _resolve_jellyfin_seer_user_id(self, user_id):
        """Map a media-server UUID to Seer, caching results for this job run."""
        user_id = str(user_id).replace('-', '').lower()
        if user_id in self._jellyfin_seer_user_ids:
            return self._jellyfin_seer_user_ids[user_id]

        skip = 0
        page_size = 100
        while True:
            try:
                data = await self._make_request(
                    'GET', f'api/v1/user?take={page_size}&skip={skip}', use_cookie=False)
            except (aiohttp.ClientError, asyncio.TimeoutError):
                self.logger.warning('Unable to resolve the media user in Seer; using the technical identity.')
                return None
            if not data:
                return None
            users = data.get('results', [])
            for seer_user in users:
                media_user_id = str(seer_user.get('jellyfinUserId') or '').replace('-', '').lower()
                if media_user_id == user_id and seer_user.get('id') is not None:
                    self._jellyfin_seer_user_ids[user_id] = seer_user['id']
                    return seer_user['id']
            if len(users) < page_size:
                self._jellyfin_seer_user_ids[user_id] = None
                return None
            skip += len(users)

    async def fetch_all_requests(self):
        """Fetch all requests made in the Seer service and save them to the database."""
        self.logger.debug("Fetching all requests...")
        total_requests = await self.get_total_request()
        self.logger.debug("Total requests to fetch: %d", total_requests)
        tasks = [self._fetch_batch(skip) for skip in range(0, total_requests, BATCH_SIZE)]
        await asyncio.gather(*tasks)
        self.logger.info("Fetched all requests and saved to database.")

    async def _fetch_batch(self, skip):
        """Fetch a batch of requests and save them to the database."""
        self.logger.debug("Fetching batch of requests starting at skip=%d", skip)
        try:
            data = await self._make_request("GET", f"api/v1/request?take={BATCH_SIZE}&skip={skip}")
            if data:
                requests = data.get('results', [])
                DatabaseManager().save_requests_batch(requests)
        except Exception as e:
            self.logger.error(f"Failed to fetch batch at skip {skip}: {e}")

    async def get_total_request(self):
        """Get total requests made in the Seer service."""
        self.logger.debug("Getting total request count...")
        data = await self._make_request("GET", "api/v1/request/count")
        total = data.get('total', 0) if data else 0
        self.logger.debug("Total requests count: %d", total)
        return total

    @staticmethod
    def _is_pending_request(request_data):
        """Return True when a Seer request still awaits approve/deny."""
        status = request_data.get('status') if isinstance(request_data, dict) else None
        return status in PENDING_REQUEST_STATUSES

    async def has_pending_requests(self) -> bool:
        """Check Seer for any request still pending approval/denial."""
        self.logger.debug("Checking Seer for pending requests...")
        total_requests = await self.get_total_request()
        for skip in range(0, total_requests, BATCH_SIZE):
            data = await self._make_request("GET", f"api/v1/request?take={BATCH_SIZE}&skip={skip}")
            if not data:
                continue
            for request_data in data.get('results', []):
                if self._is_pending_request(request_data):
                    self.logger.info("Found pending Seer request; job should pause.")
                    return True
        return False

    async def get_radarr_servers(self):
        """Fetch available Radarr servers from the Seer service with their profiles, root folders, and tags."""
        self.logger.debug("Fetching Radarr servers from the Seer service")
        return await self._get_arr_servers('radarr')

    async def get_sonarr_servers(self):
        """Fetch available Sonarr servers from the Seer service with their profiles, root folders, and tags."""
        self.logger.debug("Fetching Sonarr servers from the Seer service")
        return await self._get_arr_servers('sonarr')

    async def _get_arr_servers(self, service):
        """Fetch servers and enrich list-only responses with profiles and root folders.

        The list endpoint carries no profiles; the per-server endpoint does, and
        Always use the API key: the session cookie belongs to the configured
        requesting user, who usually lacks the admin permission this endpoint
        needs and gets a 403.
        """
        servers = await self._make_request("GET", f"api/v1/service/{service}") or []
        for index, server in enumerate(servers):
            if server.get('profiles') and server.get('rootFolders'):
                continue
            details = await self._make_request(
                "GET", f"api/v1/service/{service}/{server['id']}"
            )
            if details:
                detail_server = details.get('server', {})
                safe_fields = (
                    'activeProfileId', 'activeProfileName', 'activeDirectory',
                    'activeLanguageProfileId', 'activeAnimeProfileId',
                    'activeAnimeLanguageProfileId', 'activeAnimeProfileName',
                    'activeAnimeDirectory', 'is4k', 'minimumAvailability',
                    'enableSeasonFolders', 'monitorNewItems', 'isDefault',
                    'syncEnabled', 'preventSearch',
                )
                servers[index] = {
                    **server,
                    **{key: detail_server[key] for key in safe_fields if key in detail_server},
                    **{key: details[key] for key in ('profiles', 'rootFolders', 'languageProfiles', 'tags') if key in details},
                }
        return servers

    async def _fetch_server_defaults(self, media_type: str, server_id) -> dict:
        """Fetch default profileId and rootFolder from Jellyseerr for the given media type.

        Calls the Radarr (movie) or Sonarr (tv) service endpoint and returns the
        active profile ID and root folder for the specified server.  Falls back to
        the default-flagged server, then the first server in the list.

        :param media_type: ``'movie'`` (Radarr) or ``'tv'`` (Sonarr).
        :param server_id: Target server ID to match, or ``None`` for
            the default/first server.
        :return: Dict with ``'profileId'`` and ``'rootFolder'`` keys; values may
            be ``None`` when Jellyseerr itself has no defaults configured.
        """
        try:
            servers = (
                await self.get_radarr_servers()
                if media_type == 'movie'
                else await self.get_sonarr_servers()
            )
            if not servers:
                service_name = 'Radarr' if media_type == 'movie' else 'Sonarr'
                self.logger.warning(
                    "No %s servers found while fetching defaults.", service_name
                )
                return {}

            # Prefer exact server-ID match → default-flagged server → first entry
            server = (
                next((s for s in servers if s.get('id') == server_id), None)
                or next((s for s in servers if s.get('isDefault')), None)
                or servers[0]
            )

            profile_id = server.get('activeProfileId')
            root_folder = server.get('activeDirectory')

            # Last-resort: pick the first available profile / root folder
            if profile_id is None and server.get('profiles'):
                profile_id = server['profiles'][0].get('id')
            if root_folder is None and server.get('rootFolders'):
                root_folder = server['rootFolders'][0].get('path')

            self.logger.debug(
                "Fetched server defaults for %s (serverId=%s): profileId=%s, rootFolder=%s",
                media_type, server_id, profile_id, root_folder,
            )
            return {'profileId': profile_id, 'rootFolder': root_folder}
        except Exception as exc:
            self.logger.error(
                "Failed to fetch server defaults for media_type=%s: %s", media_type, exc
            )
            return {}

    def _apply_profile_config(self, data, profile_key, media_type):
        """Apply profile configuration (serverId, profileId, rootFolder, tags) to request data."""
        profile = self.anime_profile_config.get(profile_key, {})
        if not profile:
            return

        for key in ['serverId', 'profileId', 'rootFolder', 'tags', 'is4k']:
            if key in profile:
                data[key] = profile[key]
        if media_type == 'tv' and 'languageProfileId' in profile:
            data['languageProfileId'] = profile['languageProfileId']

        self.logger.info("Applied profile '%s': serverId=%s, profileId=%s, rootFolder=%s",
                        profile_key, profile.get('serverId'), profile.get('profileId'), profile.get('rootFolder'))

    def _build_seer_payload(self, media_type, media, source=None, user=None,
                            is_anime=False, rationale=None):
        """Build the Seer request payload dict.

        Private meta-keys (prefixed with ``_``) are stripped before the payload is
        sent to Seer but are preserved in the queue row so the worker can call
        ``save_request`` correctly after a successful submission.
        Metadata objects are intentionally excluded — they are persisted via
        ``save_metadata`` at enqueue time so the payload stays small.

        :return: payload dict ready for JSON serialisation.
        """
        data = {"mediaType": media_type, "mediaId": media['id']}

        if media_type == 'tv':
            data["seasons"] = self._resolve_tv_seasons()

        if self.anime_profile_config:
            profile_key = f"anime_{media_type}" if is_anime else f"default_{media_type}"
            self._apply_profile_config(data, profile_key, media_type)

        # Private meta-keys — consumed by the worker, not sent to Seer
        data["_source_id"] = source.get('id') if source else None
        data["_source_origin"] = source.get('_source_origin') if source else None
        data["_user_id"] = user.get('id') if user else None
        data["_rationale"] = rationale
        data["_is_anime"] = is_anime

        return data

    # Delivery backend recorded on each queued row (see queue_worker).
    BACKEND = 'seer'

    def _can_enqueue(self, media_type):
        """Whether this client can deliver ``media_type``; direct backends override it."""
        return True

    @staticmethod
    def _job_profile_overrides(context, media_type):
        """Per-job Seer profile values (server, profile, root folder...) to merge into the payload.

        A profile without ``serverId`` is meant for direct Radarr/Sonarr delivery and is ignored here.
        """
        profile = (context.get('request_profiles') or {}).get(media_type) or {}
        if profile.get('serverId') is None:
            return {}
        return {key: profile[key] for key in ('serverId', 'profileId', 'rootFolder', 'is4k', 'languageProfileId')
                if profile.get(key) is not None}

    async def request_media(self, media_type, media, source=None, tvdb_id=None, user=None, is_anime=False, rationale=None):
        """Enqueue a Seer submission for reliable background delivery.

        Replaces the old direct-submit behaviour. All pre-checks (already requested /
        downloaded / streaming-excluded) are still performed by the caller (handler
        layer) before this method is invoked.

        :return: True if the item was newly enqueued, False if skipped (duplicate or
            already submitted).
        """
        tmdb_id = str(media['id'])

        if not self._can_enqueue(media_type):
            return False

        user_id = user.get('id') if user else None
        # Fast intra-process guard (asyncio is single-threaded: check+add are atomic). Per media
        # user: the queue decides whether another user may get the same title (#601).
        if (media_type, tmdb_id, user_id) in self.pending_requests:
            self.logger.debug("Skipping duplicate request for %s (ID: %s)", media_type, tmdb_id)
            return False

        db = DatabaseManager()

        # Double-check DB to close the TOCTOU gap between the handler's
        # check_already_requested() call and this point.
        if self.exclude_requested and db.check_request_exists(media_type, tmdb_id):
            self.logger.debug(
                "Skipping %s (ID: %s): already in DB (concurrent submission).", media_type, tmdb_id
            )
            return False

        # Mark in-memory to short-circuit further calls within this run
        self.pending_requests.add((media_type, tmdb_id, user_id))

        payload = self._build_seer_payload(media_type, media, source=source, user=user,
                                           is_anime=is_anime, rationale=rationale)

        if user:
            db.save_user(user)

        # Persist metadata immediately while the full objects are available in memory,
        # so the payload stored in the queue table stays compact (no large text blobs).
        try:
            db.save_metadata(media, media_type)
        except Exception:
            pass  # non-critical — metadata is display-only cache
        if source and is_tmdb_metadata_source_id(source.get("id")):
            try:
                db.save_metadata(source, media_type)
            except Exception:
                pass

        context = self.queue_context
        if context.get('_replacement_for') is not None:
            payload['_replacement_for'] = context['_replacement_for']
        payload['_backend'] = self.BACKEND
        payload.update(self._job_profile_overrides(context, media_type))
        payload['_seer_identity_mode'] = context.get('seer_identity_mode', 'technical_user')
        env = load_env_vars()
        if self.BACKEND != 'seer':
            pass  # direct delivery has no Seer users to attribute the request to
        elif (context.get('seer_identity_mode') == 'matching_user'
                and context.get('job_type') == 'recommendation'
                and env.get('SELECTED_SERVICE') in ('jellyfin', 'emby')):
            seer_user_id = await self._resolve_jellyfin_seer_user_id(user_id) if user_id else None
            if seer_user_id is not None:
                payload['userId'] = seer_user_id
        elif context.get('seer_identity_mode') in ('matching_user', 'admin_user') and context.get('owner_id'):
            owner = db.get_auth_user_by_id(context['owner_id']) or {}
            if owner.get('seer_user_id') is not None:
                payload['userId'] = owner['seer_user_id']
        approval_default = env.get('REQUIRE_REQUEST_APPROVAL', False)
        status = 'awaiting_approval' if requires_request_approval(
            context.get('delivery_mode', 'inherit'), approval_default
        ) else 'queued'
        # A job without an owner scans several people's histories.  Its
        # suggestion belongs to the person it was made for — resolved now,
        # through a verified link only, and stored, so it does not move when
        # links change.  Unresolved ones stay unassigned.
        owner_id = context.get('owner_id')
        if owner_id is None and user_id is not None:
            owner_id = db.resolve_suggestion_owner(env.get('SELECTED_SERVICE'), user_id)
        enqueued = db.enqueue_request(tmdb_id, media_type, user_id, payload, status=status,
                                      job_id=context.get('job_id'), owner_id=owner_id,
                                      execution_id=context.get('execution_id'))
        if enqueued:
            self.logger.info("Enqueued %s tmdb:%s for Seer delivery.", media_type, tmdb_id)
        return enqueued

    def _already_in_seer(self):
        """Whether Seer's last answer was a duplicate: 409 "Request for this media already exists"."""
        return self._last_status == 409 or 'already exists' in (self._last_error or '').lower()

    async def submit_queued_request(self, payload: dict):
        """Perform the actual HTTP submission to Seer for a single queue row.

        Called by the queue worker.  Strips private meta-keys before sending.
        Validates ``profileId`` and ``rootFolder`` before the HTTP call, and
        attempts to resolve them from Jellyseerr server settings when either is
        absent or ``None``.

        :param payload: The JSON-decoded payload stored in pending_requests.
        :return: The Seer response on success, True when Seer already has the request (HTTP 409),
            False when Seer rejected it.
        :raises BackendUnavailableError: When Seer could not be reached or answered 502/503/504.
        """
        self._transport_failed = False
        # Build clean Seer body (drop private meta-keys)
        data = {k: v for k, v in payload.items() if not k.startswith('_')}
        media_type = data.get('mediaType', 'unknown')
        media_id = data.get('mediaId')

        # Attempt to fill missing profileId / rootFolder from Jellyseerr server settings
        if data.get('profileId') is None or data.get('rootFolder') is None:
            server_id = data.get('serverId')
            self.logger.warning(
                "profileId or rootFolder missing for %s tmdb:%s (serverId=%s) — "
                "fetching defaults from Jellyseerr.",
                media_type, media_id, server_id,
            )
            defaults = await self._fetch_server_defaults(media_type, server_id)
            if data.get('profileId') is None:
                data['profileId'] = defaults.get('profileId')
            if data.get('rootFolder') is None:
                data['rootFolder'] = defaults.get('rootFolder')

        # Abort if required fields are still absent after the fallback
        if self._transport_failed and (data.get('profileId') is None or data.get('rootFolder') is None):
            raise BackendUnavailableError("Seer could not be reached to fetch the default profile", "Seer")
        if data.get('profileId') is None:
            self.logger.error(
                "Cannot submit Jellyseerr request for %s tmdb:%s — "
                "profileId is missing (serverId=%s, rootFolder=%s). "
                "Configure a valid profileId in your anime/default profile settings.",
                media_type, media_id, data.get('serverId'), data.get('rootFolder'),
            )
            return False
        if data.get('rootFolder') is None:
            self.logger.error(
                "Cannot submit Jellyseerr request for %s tmdb:%s — "
                "rootFolder is missing (serverId=%s, profileId=%s). "
                "Configure a valid rootFolder in your anime/default profile settings.",
                media_type, media_id, data.get('serverId'), data.get('profileId'),
            )
            return False

        self.logger.debug("Sending Jellyseerr request: %s", data)
        # Saved cookies can expire or belong to a previously selected user.
        # Refresh when credentials exist so queued jobs run as the configured
        # Jellyseerr user instead of silently falling back to a stale session.
        if data.get('userId') is None and self.username and self.password:
            await self.login()
            if not self.session_token:
                if self._transport_failed:
                    raise BackendUnavailableError("Seer did not answer the login", "Seer")
                self.logger.error(
                    "Cannot submit Jellyseerr request for %s tmdb:%s — "
                    "configured Seer user login failed. Re-authenticate the Seer user in settings.",
                    media_type, media_id,
                )
                return False

        self._last_status = self._last_error = None
        try:
            # Act as the mapped user via X-Api-User: a body userId under the admin key
            # makes Seer apply the admin's auto-approve permission (issue #535).
            if data.get('userId') is not None:
                api_user = data.pop('userId')
                response = await self._make_request('POST', 'api/v1/request', data=data, use_cookie=False,
                                                     api_user=api_user)
            else:
                response = await self._post_request_as_configured_user(data)
        except SeerPermissionError as exc:
            self.logger.error(
                "Configured Seer user cannot submit requests (%s).",
                exc,
            )
            return False
        if response and 'error' not in response:
            self.logger.debug("Seer submission successful: %s", response)
            return response
        if self._already_in_seer():
            # Requested in Seer itself, or by an earlier attempt whose answer was lost: a retry cannot succeed.
            self.logger.info("%s tmdb:%s is already requested in Seer.", media_type, media_id)
            return True

        if self._transport_failed:
            raise BackendUnavailableError("Seer is unreachable or answered 502/503/504", "Seer")
        self.logger.error(
            "Jellyseerr request failed for %s tmdb:%s | "
            "response=%s | payload=%s",
            media_type, media_id, response, data,
        )
        return False
            
    async def request_seasons(self, tmdb_id, tvdb_id, seasons):
        """Request specific seasons of a show right away, as the configured Seer user.

        Used by the next-season follow-up, which retries on its next run instead of queueing.

        :param tmdb_id: TMDb id of the show.
        :param tvdb_id: TVDB id of the show, or None.
        :param seasons: Season numbers to request.
        :return: True when Seer accepted the request or already has it (HTTP 409), else False.
        :raises BackendUnavailableError: When Seer could not be reached.
        """
        payload = {'mediaType': 'tv', 'mediaId': int(tmdb_id), 'seasons': [int(n) for n in seasons]}
        if tvdb_id:
            payload['tvdbId'] = int(tvdb_id)
        self._last_status = self._last_error = None
        self._transport_failed = False
        # Seer fills the server, profile and root folder from its own defaults when they are left out.
        if self.username and self.password:
            await self.login()
            if not self.session_token:
                if self._transport_failed:
                    raise BackendUnavailableError("Seer did not answer the login", "Seer")
                self.logger.error("Season follow-up: the configured Seer user could not log in.")
                return False
        try:
            # One attempt only: the job's next run is the retry, so SEER_REQUEST_DELAY always holds.
            use_cookie = bool(self.session_token)
            response = await self._make_request('POST', 'api/v1/request', data=payload, use_cookie=use_cookie,
                                                raise_on_permission=use_cookie, retries=1)
        except SeerPermissionError as exc:
            self.logger.error("Configured Seer user cannot request seasons (%s).", exc)
            return False
        if response and 'error' not in response:
            return True
        if self._already_in_seer():
            return True
        if self._transport_failed:
            raise BackendUnavailableError("Seer is unreachable or answered 502/503/504", "Seer")
        return False

    async def _post_request_as_configured_user(self, data: dict):
        """POST a request to Seer as the configured user, retrying once on a 403.

        A 403 right after login can be transient (the session was not stored
        yet), so one retry after ``PERMISSION_RETRY_DELAY`` keeps the request
        owned by the configured user instead of falling back to the API key.
        Without a session token the request goes out with the API key directly.

        :param data: The Seer request body.
        :return: The decoded response, or None on failure.
        :raises SeerPermissionError: When the configured user is still denied
            after the retry.
        """
        use_cookie = bool(self.session_token)
        kwargs = dict(data=data, use_cookie=use_cookie, raise_on_permission=use_cookie)
        try:
            return await self._make_request("POST", "api/v1/request", **kwargs)
        except SeerPermissionError as exc:
            self.logger.debug(
                "Seer denied the request for the configured user (%s); retrying once in %ss.",
                exc, self.PERMISSION_RETRY_DELAY,
            )
            await asyncio.sleep(self.PERMISSION_RETRY_DELAY)
            return await self._make_request("POST", "api/v1/request", **kwargs)

    async def check_already_requested(self, tmdb_id, media_type):
        """Check if a media request is cached in the current cycle."""
        if self.exclude_requested:
            self.logger.debug("Checking if media already requested: tmdb_id=%s, media_type=%s", tmdb_id, media_type)

            try:
                result = DatabaseManager().check_request_exists(media_type, tmdb_id)

                if not isinstance(result, bool):
                    self.logger.warning("Unexpected return value from check_request_exists: %s", result)
                    return False

                return result
            except Exception as e:
                self.logger.error("Error checking if media already requested: %s", e, exc_info=True)
        else:
            self.logger.info("Skipping check for already requested media.")
        
        return False

    async def request_expiry_action(self, request_id, *, decline=False):
        """Use admin API-key auth and retain statuses needed for safe expiry decisions."""
        endpoint = f'api/v1/request/{int(request_id)}' + ('/decline' if decline else '')
        headers, cookies = self._get_auth_headers(False)
        session = await self._get_session()
        try:
            async with session.request(
                'POST' if decline else 'GET', f'{self.api_url}/{endpoint}',
                headers=headers, cookies=cookies, timeout=self.REQUEST_TIMEOUT,
                allow_redirects=False,
            ) as response:
                data = await response.json() if response.status == 200 else None
                return response.status, data
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
            return 0, None

    async def check_requests_exist_batch(self, media_type: str, tmdb_ids: List[str]) -> Set[str]:
        """Check which of the provided TMDB IDs already have requests in the database."""
        if not self.exclude_requested or not tmdb_ids:
            return set()
        
        try:
            return DatabaseManager().check_requests_exist_batch(media_type, tmdb_ids)
        except Exception as e:
            self.logger.error("Error in bulk check requests: %s", e)
            return set()

    async def _load_media_pages(self):
        """Read every page of Seer's media list (all statuses).

        :return: List of decoded pages (a page that failed is None), or None when
            the first page could not be read at all.
        """
        first_page = await self._fetch_available_media_page(0)
        if first_page is None:
            return None
        total = (first_page.get('pageInfo') or {}).get('results') or 0
        pages = [first_page]
        if total > MEDIA_PAGE_SIZE:
            pages.extend(await asyncio.gather(*[
                self._fetch_available_media_page(skip)
                for skip in range(MEDIA_PAGE_SIZE, total, MEDIA_PAGE_SIZE)
            ]))
        return pages

    async def get_available_tmdb_ids(self) -> Dict[str, Set[str]]:
        """Fetch the TMDB IDs that Seer reports as available or partially available.

        Seer tracks availability by scanning the media server and matches items by
        TMDB, TVDB or IMDb ID, so this also covers library items whose media-server
        metadata has no TMDB ID (for example shows matched only through TVDB).
        A title counts when either its regular or its 4K copy is available. Seer's
        ``filter=allavailable`` only checks the regular status, so the media list is
        read unfiltered and both statuses are checked here.

        Best-effort: when Seer cannot be reached the returned sets are empty and the
        caller falls back to the media-server library alone.

        :return: Dict with 'movie' and 'tv' keys mapping to sets of TMDB ID strings.
        """
        available = {'movie': set(), 'tv': set()}

        pages = await self._load_media_pages()
        if pages is None:
            self.logger.warning(
                "Could not load available media from Seer; "
                "already-in-library checks will use the media server library only."
            )
            return available

        for page in pages:
            if page is None:
                self.logger.warning("A page of available media from Seer failed to load; results may be incomplete.")
                continue
            for media in page.get('results') or []:
                media_type = media.get('mediaType')
                tmdb_id = media.get('tmdbId')
                is_available = (
                    media.get('status') in AVAILABLE_MEDIA_STATUSES
                    or media.get('status4k') in AVAILABLE_MEDIA_STATUSES
                )
                if media_type in available and tmdb_id and is_available:
                    available[media_type].add(str(tmdb_id))

        self.logger.info(
            "Seer reports %d movies and %d TV shows as available.",
            len(available['movie']), len(available['tv']),
        )
        return available

    async def get_application_url(self):
        """Seer's public address ("Application URL" in its settings), when set.

        :return: An http(s) URL without trailing slash, or None.
        """
        data = await self._make_request("GET", "api/v1/settings/main", retries=1)
        url = (data or {}).get('applicationUrl') if isinstance(data, dict) else None
        if isinstance(url, str) and urlsplit(url.strip()).scheme.lower() in ('http', 'https'):
            return url.strip().rstrip('/')
        return None

    async def get_media_statuses(self):
        """Where each title Seer knows about stands, from requested to in the library.

        The regular and 4K copies are tracked separately; the further along of the
        two wins, so a title available in either counts as available. Available
        titles also carry Seer's link to play them on the media server.

        :return: Dict mapping ``(media_type, tmdb_id)`` to ``{'status', 'url'}``, where
            status is one of MEDIA_STATUS_ORDER's values and url is an http(s) link or
            None; or None when Seer could not be read completely (a partial read must
            not make titles look as if they had left Seer).
        """
        pages = await self._load_media_pages()
        if pages is None or any(page is None for page in pages):
            self.logger.warning("Could not read Seer's media list completely; availability not updated.")
            return None
        statuses = {}
        for page in pages:
            for media in page.get('results') or []:
                media_type, tmdb_id = media.get('mediaType'), media.get('tmdbId')
                ranks = [MEDIA_STATUS_RANK.get(media.get(key), 0) for key in ('status', 'status4k')]
                best = max(ranks)
                if media_type in ('movie', 'tv') and tmdb_id and best:
                    statuses[(media_type, str(tmdb_id))] = {
                        'status': MEDIA_STATUS_ORDER[best], 'url': media_play_url(media),
                    }
        return statuses

    async def _fetch_available_media_page(self, skip):
        """Fetch one page of Seer's media list (all statuses; filtered by the caller).

        :param skip: Number of items to skip (page offset).
        :return: Decoded JSON page, or None when the request failed.
        """
        self.logger.debug("Fetching available media from Seer starting at skip=%d", skip)
        try:
            return await self._make_request(
                "GET", f"api/v1/media?take={MEDIA_PAGE_SIZE}&skip={skip}"
            )
        except Exception as e:  # timeouts are not aiohttp.ClientError, so _make_request lets them through
            self.logger.error("Failed to fetch available media from Seer at skip %d: %s", skip, e)
            return None

    async def check_already_downloaded(self, tmdb_id, media_type, local_content=None):
        """Check if a media item has already been downloaded based on local content."""
        if self.exclude_downloaded:
            self.logger.debug("Checking if media already downloaded: tmdb_id=%s, media_type=%s", tmdb_id, media_type)

            if local_content is None:
                self.logger.warning("local_content is None, skipping downloaded check")
                return False

            # Optimization: If local_content is a list, we should ideally have a set for O(1) lookup.
            # However, since this is called per item, we'll check if we can optimize the caller side later.
            # For now, let's at least make sure we don't do redundant work here.
            items = local_content.get(media_type, [])
            if isinstance(items, set):
                return str(tmdb_id) in items
            
            if not isinstance(items, list):
                self.logger.warning("Expected list or set for media_type '%s', but got %s", media_type, type(items))
                return False

            for item in items:
                if isinstance(item, dict) and item.get('tmdb_id') == str(tmdb_id):
                    return True
                if isinstance(item, str) and item == str(tmdb_id):
                    return True
        else:
            self.logger.info("Skipping check for already downloaded media.")

        return False

    async def get_metadata(self, media_id, media_type):
        """Retrieve metadata for a specific media item."""
        self.logger.debug("Getting metadata for media_id=%s, media_type=%s", media_id, media_type)
        return DatabaseManager().get_metadata(media_id, media_type)

    async def lookup_seer_media_id(self, tmdb_id, media_type, use_cookie=None):
        """Resolve TMDB id to Seer's internal mediaInfo.id (None if not present in Seer)."""
        endpoint = f"api/v1/{'movie' if media_type == 'movie' else 'tv'}/{int(tmdb_id)}"
        if use_cookie is None:
            use_cookie = bool(self.session_token)
        data = await self._make_request("GET", endpoint, use_cookie=use_cookie)
        if not data:
            return None
        media_info = data.get("mediaInfo") or {}
        return media_info.get("id")

    async def delete_media_file_by_tmdb(self, tmdb_id, media_type):
        """Delete files (via arr) for the Seer media matching tmdb_id. Returns True on success."""
        # File deletion requires Seer ADMIN permission, so do not use a selected user's cookie.
        seer_media_id = await self.lookup_seer_media_id(tmdb_id, media_type, use_cookie=False)
        if not seer_media_id:
            self.logger.warning("Unable to resolve Seer media for tmdb_id=%s media_type=%s; nothing deleted.", tmdb_id, media_type)
            return False
        url = f"{self.api_url}/api/v1/media/{int(seer_media_id)}/file"
        headers, cookies = self._get_auth_headers(False)
        session = await self._get_session()
        try:
            async with session.delete(url, headers=headers, cookies=cookies, timeout=self.REQUEST_TIMEOUT) as response:
                if response.status in (200, 202, 204):
                    self.logger.info("Deleted Seer media file for tmdb_id=%s (seer_media_id=%s)", tmdb_id, seer_media_id)
                    return True
                body = ""
                try:
                    body = await response.text()
                except Exception:
                    pass
                self.logger.error("Failed to delete Seer media file: status=%s body=%s", response.status, body[:200])
                return False
        except aiohttp.ClientError as exc:
            self.logger.error("Client error deleting Seer media file: %s", exc)
            return False
