"""
This module provides the JellyfinClient class for interacting with the Jellyfin API.
The client can retrieve users, recent items, and provider IDs for media content.

Classes:
    - JellyfinClient: A class that handles communication with the Jellyfin API.
"""
import aiohttp
import asyncio
from api_service.utils.ssrf_guard import normalize_base_url
from api_service.services.http.base_client import BaseHTTPClient
from api_service.config.logger_manager import LoggerManager
from api_service.exceptions.api_exceptions import LibraryUnreadError

# Constants
LIBRARY_FETCH_TIMEOUT = 120  # Timeout in seconds for full-library bulk fetches
RECENT_ITEMS_CONCURRENCY = 5


class JellyfinClient(BaseHTTPClient):
    """
    A client to interact with the Jellyfin API, allowing the retrieval of users, recent items,
    and media provider IDs.
    """

    # AI history rotation samples seeds from a wider pool than max_content (the handler trims it).
    rotate_history = False
    ROTATION_POOL_FACTOR = 5
    ROTATION_POOL_MIN = 100
    ROTATION_POOL_MAX = 200

    @property
    def keep_limit(self):
        """Titles kept per request: ``max_content``, or a wider history pool when rotating."""
        limit = int(self.max_content_fetch)
        if not self.rotate_history:
            return limit
        pool = min(max(limit * self.ROTATION_POOL_FACTOR, self.ROTATION_POOL_MIN), self.ROTATION_POOL_MAX)
        return max(limit, pool)

    def __init__(self, api_url, token, max_content=10, library_ids=None):
        """
        Initializes the JellyfinClient with the provided API URL and token.
        :param api_url: The base URL for the Jellyfin API.
        :param token: The authentication token for Jellyfin.
        """
        super().__init__()
        self.max_content_fetch = int(max_content)
        # Strip trailing slash and whitespace so URL joins never produce double-slash paths.
        self.api_url = normalize_base_url(api_url.strip())
        self.guard_outbound = True
        self.private_urls = self.allowed_urls = (self.api_url,)
        self.libraries = library_ids
        # Strip whitespace from token to avoid 401s from copy-paste artefacts.
        self.api_token = token.strip() if token else token
        self.headers = {
            "X-Emby-Token": self.api_token,
            "Authorization": f'MediaBrowser Token="{self.api_token}"'
        }
        self.existing_content = {}
        self._series_provider_ids_cache = {}
        self._library_user_id = None

    async def init_existing_content(self):
        self.logger.info('Initializing existing content.')
        self.existing_content = await self.get_all_library_items()
        self.logger.debug(f'Existing content initialized: {self.existing_content}')

    async def get_all_users(self):
        """
        Retrieves a list of all users from the Jellyfin server asynchronously.
        :return: A list of users in JSON format if successful, otherwise an empty list.
        """
        url = f"{self.api_url}/Users"
        self.logger.debug(f'Requesting all users from {url}')
        try:
            session = await self._get_session()
            async with session.get(url, headers=self.headers, timeout=self.REQUEST_TIMEOUT) as response:
                if response.status == 200:
                    data = await response.json()
                    self.logger.debug(f'Users retrieved: {data}')
                    return [{"id": user["Id"], "name": user["Name"], "policy": user["Policy"]} for user in data]
                self.logger.error("Failed to retrieve users: %d", response.status)
        except aiohttp.ClientError as e:
            self.logger.error("An error occurred while retrieving users: %s", str(e))

        return []

    async def get_all_library_items(self):
        """
        Retrieves all Movie and Series items from the specified libraries.
        Returns a dict with keys: 'movie' and 'tv'.
        :raises LibraryUnreadError: When a library could not be read; it carries what the others returned.
        """
        results_by_library = {"movie": [], "tv": []}

        if not self.libraries:
            raw = await self.get_libraries()
            if raw is None:
                raise LibraryUnreadError("Jellyfin/Emby: could not list the libraries")
            # get_libraries() returns raw Jellyfin VirtualFolders format (ItemId/Name).
            # Normalize to the internal {id, name} shape expected by all callers so
            # that get_recent_items() works correctly when libraries weren't pre-configured.
            self.libraries = [
                {"id": lib["ItemId"], "name": lib["Name"]}
                for lib in raw
                if lib.get("ItemId") and lib.get("Name")
            ]
        libraries = self.libraries
        self.logger.debug(f"Libraries type: {type(libraries)}, content: {libraries}")

        if not libraries:
            self.logger.error("No libraries found.")
            return None

        # Resolve the user context once, before the concurrent per-library fetches.
        user_id = await self._get_library_user_id()

        session = await self._get_session()
        tasks = [
            self._fetch_library_items(session, library, results_by_library, user_id)
            for library in libraries
        ]
        unread = [name for name in await asyncio.gather(*tasks) if name]
        if unread:
            raise LibraryUnreadError(f"Jellyfin/Emby: could not read {', '.join(unread)}", results_by_library)

        return results_by_library

    async def _get_library_user_id(self):
        """
        Resolves the user ID used to scope full-library queries.

        Without a userId, Jellyfin's /Items endpoint can return only a subset of a
        library's items, causing content already on the server to be treated as
        missing. An administrator is preferred since it can see every library;
        otherwise the first available user is used. The result is cached.
        :return: The user ID, or None if no user could be retrieved.
        """
        if self._library_user_id:
            return self._library_user_id

        users = await self.get_all_users()
        if not users:
            self.logger.warning(
                "No Jellyfin users found; library items will be queried without a userId "
                "and may be incomplete."
            )
            return None

        admin = next(
            (u for u in users if (u.get('policy') or {}).get('IsAdministrator')),
            None
        )
        chosen = admin or users[0]
        self._library_user_id = chosen['id']
        self.logger.debug(
            "Using Jellyfin user %s (id=%s, admin=%s) to scope library queries.",
            chosen.get('name'), chosen['id'], admin is not None
        )
        return self._library_user_id

    async def _fetch_library_items(self, session, library, results_by_library, user_id=None):
        """
        Fetch items for a single library and update results_by_library.
        :param session: The aiohttp session to use.
        :param library: Dict with 'id' and 'name' keys for the library.
        :param results_by_library: Dict with 'movie' and 'tv' lists to populate.
        :param user_id: Optional Jellyfin user ID to scope the query; without it
            Jellyfin may return only part of the library.
        :return: The library's name when it could not be read, None when it was or it no longer exists.
        """
        library_id = library.get('id') if isinstance(library, dict) else None
        library_name = library.get('name') if isinstance(library, dict) else None

        if not library_id:
            self.logger.error(f"Library item is missing 'id': {library}")
            return

        params = {
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Series",
            # User-scoped queries can otherwise replace collection members with BoxSets.
            "CollapseBoxSetItems": "false",
            "Fields": "ProviderIds",
            "ParentID": library_id
        }
        if user_id:
            params["userId"] = user_id

        self.logger.debug(f"Requesting items for library {library_name} with params: {params}")

        try:
            async with session.get(
                f"{self.api_url}/Items",
                headers=self.headers,
                params=params,
                timeout=aiohttp.ClientTimeout(total=LIBRARY_FETCH_TIMEOUT)
            ) as response:
                if response.status != 200:
                    self.logger.error("Failed to get items for library %s: %d", library_name, response.status)
                    return None if response.status == 404 else str(library_name or library_id)

                data = await response.json()
                items = data.get("Items", [])

                added = 0
                for item in items:
                    item_type = item.get("Type")
                    if item_type not in ("Movie", "Series"):
                        continue

                    tmdb_id = item.get("ProviderIds", {}).get("Tmdb")
                    if not tmdb_id:
                        continue

                    item["tmdb_id"] = tmdb_id
                    bucket = "tv" if item_type == "Series" else "movie"
                    results_by_library[bucket].append(item)
                    added += 1

                self.logger.info("Retrieved %d valid items in %s", added, library_name)

        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error("Error retrieving items for library %s: %s", library_name, str(e) or type(e).__name__)
            return str(library_name or library_id)

    async def get_recent_items(self, user):
        """
        Retrieves a list of recently played items for a given user from specific libraries asynchronously.
        Uses the user-scoped endpoint /Users/{userId}/Items to respect per-user library visibility.
        Falls back to a simpler query if the primary request returns 404 (e.g. Collections library).
        :param user: Dict with 'id' and 'name' keys for the target user.
        :return: A combined dict of recent items keyed by library name, or None if nothing retrieved.
        """
        results_by_library = {}
        seen_series = set()  # Track seen series to avoid duplicates

        user_id = user['id']
        user_name = user.get('name', user_id)

        self.logger.debug(f'Fetching recent items for user {user_name} (id={user_id})')

        async def fetch_library(library):
            library_id = library.get('id')
            library_name = library.get('name', library_id)

            # Use the proper user-scoped endpoint so Jellyfin enforces per-user library
            # visibility correctly. Using /Items?userId=... on the admin endpoint caused
            # 404 for users whose library visibility excludes certain virtual folders
            # (e.g. Collections) in Jellyfin 10.9+.
            url = f"{self.api_url}/Users/{user_id}/Items"
            # Over-fetch from the API by a factor of 10 so that the client-side
            # per-series deduplication below can still yield max_content_fetch
            # *unique* series even when the user recently binge-watched a few shows
            # (each episode would otherwise consume one Limit slot, leaving very
            # few unique series after dedup if the Limit equals max_content_fetch).
            api_fetch_limit = max(self.max_content_fetch * 5, 100, self.keep_limit)
            params = {
                "SortBy": "DatePlayed",
                "SortOrder": "Descending",
                "IsPlayed": "true",
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Episode",
                "Limit": api_fetch_limit,
                "ParentId": library_id,
                "Fields": "ProviderIds,SeriesProviderIds",
                "EnableUserData": "true",
            }

            self.logger.debug(
                "[library=%s] [userId=%s] GET %s params=%s",
                library_name, user_id, url, params
            )

            try:
                session = await self._get_session()
                async with session.get(url, headers=self.headers, params=params, timeout=self.REQUEST_TIMEOUT) as response:
                    if response.status == 200:
                        library_items = await response.json()
                        items = library_items.get('Items', [])
                        self.logger.debug(
                            "[library=%s] [user=%s] Raw item count: %d",
                            library_name, user_name, len(items)
                        )

                        return items

                    elif response.status == 404:
                        raw_body = await response.text()
                        self.logger.warning(
                            "[library=%s] [user=%s] Recent items returned 404 — library may not be "
                            "visible to this user or does not support DatePlayed sorting. "
                            "URL=%s body=%.300s. Trying fallback query.",
                            library_name, user_name, url, raw_body
                        )
                        return await self._fallback_recent_items(
                            user_id, user_name, library_id, library_name
                        )

                    else:
                        self.logger.error(
                            "Failed to get recent items for library %s (user %s): %d",
                            library_name, user_name, response.status
                        )

            except aiohttp.ClientError as e:
                self.logger.error(
                    "An error occurred while retrieving recent items for library %s (user %s): %s",
                    library_name, user_name, str(e)
                )
            except Exception as e:
                self.logger.error(
                    "Unexpected error retrieving recent items for library %s (user %s): %s",
                    library_name, user_name, str(e)
                )

        semaphore = asyncio.Semaphore(RECENT_ITEMS_CONCURRENCY)

        async def fetch_with_limit(library):
            async with semaphore:
                return await fetch_library(library)

        libraries = self.libraries or []
        library_results = await asyncio.gather(*(fetch_with_limit(library) for library in libraries))
        # Merge in configured library order so concurrency cannot change which
        # episode represents a series appearing in multiple libraries.
        for library, items in zip(libraries, library_results):
            if items is None:
                continue
            library_name = library.get('name', library.get('id'))
            filtered_items = []
            try:
                for item in items:
                    if len(filtered_items) >= self.keep_limit:
                        break
                    if item['Type'] == 'Episode':
                        series_title = item['SeriesName']
                        if series_title in seen_series:
                            continue
                        seen_series.add(series_title)
                    filtered_items.append(item)
            except (KeyError, TypeError):
                self.logger.warning("Invalid recent items in library %s for user %s", library_name, user_name)
                continue
            results_by_library[library_name] = filtered_items
            self.logger.info(
                "Retrieved %d watched items in %s for user %s",
                len(filtered_items), library_name, user_name
            )

        return results_by_library if results_by_library else None

    async def _fallback_recent_items(self, user_id, user_name, library_id, library_name):
        """
        Fallback for when the primary recent-items query returns 404.
        Omits SortBy=DatePlayed, which some virtual libraries (e.g. Collections) do not support.
        Uses /Users/{userId}/Items?ParentId=...&IsPlayed=true without date sorting.
        :return: List of items, or None if the fallback also fails.
        """
        url = f"{self.api_url}/Users/{user_id}/Items"
        api_fetch_limit = max(self.max_content_fetch * 5, 100, self.keep_limit)
        params = {
            "IsPlayed": "true",
            "Recursive": "true",
            "IncludeItemTypes": "Movie,Episode",
            "Limit": api_fetch_limit,
            "ParentId": library_id,
            "Fields": "ProviderIds,SeriesProviderIds",
            "EnableUserData": "true",
        }

        self.logger.debug(
            "[library=%s] [userId=%s] Fallback GET %s params=%s",
            library_name, user_id, url, params
        )

        try:
            session = await self._get_session()
            async with session.get(url, headers=self.headers, params=params, timeout=self.REQUEST_TIMEOUT) as response:
                if response.status == 200:
                    data = await response.json()
                    items = data.get('Items', [])
                    self.logger.info(
                        "[library=%s] [user=%s] Fallback retrieved %d items",
                        library_name, user_name, len(items)
                    )
                    return items
                else:
                    raw_body = await response.text()
                    self.logger.warning(
                        "[library=%s] [user=%s] Fallback also failed: %d body=%.300s — skipping library.",
                        library_name, user_name, response.status, raw_body
                    )
                    return None
        except Exception as e:
            self.logger.error(
                "[library=%s] [user=%s] Fallback error: %s",
                library_name, user_name, str(e)
            )
            return None

    async def get_series_provider_ids(self, series_id):
        """
        Retrieves provider IDs from a parent series item.
        Jellyfin episode items do not always include the series TMDb ID.
        """
        if not series_id:
            return {}

        if series_id in self._series_provider_ids_cache:
            return self._series_provider_ids_cache[series_id]

        url = f"{self.api_url}/Items"
        params = {"Fields": "ProviderIds", "Ids": series_id}
        self.logger.debug("Requesting series provider IDs for %s", series_id)

        try:
            session = await self._get_session()
            async with session.get(
                url,
                headers=self.headers,
                params=params,
                timeout=self.REQUEST_TIMEOUT
            ) as response:
                if response.status != 200:
                    self.logger.warning(
                        "Failed to get series provider IDs for %s: %d",
                        series_id,
                        response.status
                    )
                    return {}

                data = await response.json()
                items = data.get("Items") or []
                provider_ids = data.get("ProviderIds") or (
                    (items[0].get("ProviderIds") or {}) if items else {}
                )
                self._series_provider_ids_cache[series_id] = provider_ids
                return provider_ids
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error(
                "Error retrieving series provider IDs for %s: %s",
                series_id,
                str(e)
            )
            return {}

    async def get_libraries(self):
        """
        Retrieves list of libraries asynchronously.

        Tries /Library/VirtualFolders first (works with user session tokens on all
        Jellyfin versions). If that returns an empty list, falls back to
        /Library/MediaFolders which works with system API keys on Jellyfin 10.10+.
        The MediaFolders response is normalized to the VirtualFolders format
        (list of dicts with ItemId/Name/CollectionType keys).
        """
        self.logger.info("Searching Jellyfin libraries.")

        auth_attempts = [
            {
                "name": "X-Emby-Token header",
                "headers": {
                    "X-Emby-Token": self.api_token,
                    "Authorization": f'MediaBrowser Token="{self.api_token}"'
                },
                "params": None,
            },
            {
                "name": "MediaBrowser Authorization header",
                "headers": {"Authorization": f'MediaBrowser Token="{self.api_token}"'},
                "params": None,
            },
            {
                "name": "api_key query parameter",
                "headers": None,
                "params": {"api_key": self.api_token},
            },
        ]

        def _sanitize_headers(headers):
            if not headers:
                return {}
            sanitized = {}
            for key, value in headers.items():
                key_lower = key.lower()
                if key_lower.endswith("token") or key_lower == "authorization":
                    sanitized[key] = "***"
                else:
                    sanitized[key] = value
            return sanitized

        # Try /Library/VirtualFolders first
        libraries = await self._fetch_libraries_from_endpoint(
            "/Library/VirtualFolders", auth_attempts, _sanitize_headers
        )

        if libraries:
            return libraries

        # VirtualFolders returned empty or failed — fall back to /Library/MediaFolders
        # which works with system API keys on Jellyfin 10.10+.
        self.logger.info(
            "VirtualFolders returned no libraries, trying /Library/MediaFolders fallback."
        )
        libraries = await self._fetch_libraries_from_endpoint(
            "/Library/MediaFolders", auth_attempts, _sanitize_headers
        )

        if libraries is None:
            return None

        # Normalize MediaFolders response format.
        # MediaFolders returns {"Items": [...]} with "Id" keys,
        # while VirtualFolders returns a flat list with "ItemId" keys.
        if isinstance(libraries, dict) and "Items" in libraries:
            libraries = [
                {"ItemId": lib["Id"], "Name": lib["Name"], "CollectionType": lib.get("CollectionType")}
                for lib in libraries["Items"]
                if lib.get("Id") and lib.get("Name")
            ]

        return libraries if libraries else None

    async def _fetch_libraries_from_endpoint(self, endpoint, auth_attempts, _sanitize_headers):
        """
        Attempts to fetch libraries from the given endpoint using multiple auth methods.
        Returns the parsed JSON response on success, or None on failure.
        """
        url = f"{self.api_url}{endpoint}"
        last_failure = None

        try:
            session = await self._get_session()
            first_attempt_unauthorized = False

            for index, attempt in enumerate(auth_attempts):
                headers = attempt["headers"]
                params = attempt["params"]

                self.logger.debug(
                    "Jellyfin request prepared: base_url=%s endpoint=%s url=%s headers=%s token_length=%d",
                    self.api_url,
                    endpoint,
                    url,
                    _sanitize_headers(headers),
                    len(self.api_token) if self.api_token else 0,
                )

                if index == 1:
                    self.logger.debug("Retrying Jellyfin request using MediaBrowser Authorization header")
                elif index == 2:
                    self.logger.debug("Retrying Jellyfin request using api_key query parameter")

                try:
                    request_cm = session.get(
                        url,
                        headers=headers,
                        params=params,
                        timeout=self.REQUEST_TIMEOUT,
                    )
                except StopIteration:
                    self.logger.error(
                        "Unexpected termination while retrieving libraries from %s",
                        endpoint,
                    )
                    return None

                async with request_cm as response:
                    if response.status == 200:
                        libraries = await response.json()
                        self.logger.debug(
                            "Jellyfin libraries request succeeded using auth method: %s (endpoint: %s)",
                            attempt["name"],
                            endpoint,
                        )
                        self.logger.debug(f'Libraries retrieved: {libraries}')
                        return libraries

                    raw_body = await response.text()
                    last_failure = {
                        "status": response.status,
                        "headers": response.headers,
                        "body": raw_body,
                        "method": attempt["name"],
                    }

                    if index == 0 and response.status == 401:
                        first_attempt_unauthorized = True
                        self.logger.warning(
                            "Jellyfin libraries request unauthorized with %s. "
                            "Will retry with alternate authentication methods.",
                            attempt["name"],
                        )
                        continue

                    if index == 0 and response.status != 401:
                        self.logger.error(
                            "Failed to get libraries %d URL=%s body=%.300s",
                            response.status,
                            url,
                            raw_body,
                        )
                        return None

            if first_attempt_unauthorized and last_failure is not None:
                self.logger.error(
                    "Jellyfin auth failed after all methods. status=%s headers=%s body=%s",
                    last_failure["status"],
                    last_failure["headers"],
                    last_failure["body"],
                )
            elif last_failure is not None:
                self.logger.error(
                    "Failed to get libraries %s URL=%s body=%.300s",
                    last_failure["status"],
                    url,
                    last_failure["body"],
                )
        except StopIteration:
            self.logger.error(
                "Unexpected termination while retrieving libraries from %s",
                endpoint,
            )
        except RuntimeError as e:
            if isinstance(e.__cause__, StopIteration):
                self.logger.error(
                    "Unexpected termination while retrieving libraries from %s",
                    endpoint,
                )
            else:
                raise
        except aiohttp.ClientError as e:
            self.logger.error(
                "An error occurred while retrieving libraries: %s", str(e))

        return None
