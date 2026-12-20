"""
TMDb Discover API client for searching content with filters.
Provides functionality to discover movies and TV shows using various filter criteria.
"""
import aiohttp
import asyncio
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from api_service.config.logger_manager import LoggerManager
from api_service.observability.metrics import integration_error
from api_service.services.filter_normalization import build_tmdb_params, normalize_country_codes, normalize_filters

# Constants
HTTP_OK = {200, 201}
REQUEST_TIMEOUT = 10
CONTENT_PER_PAGE = 20
RATE_LIMIT_SLEEP = 0.3


class TMDbDiscover:
    """
    Client for TMDb Discover API endpoints.
    Allows searching for movies and TV shows using various filters.
    """

    def __init__(self, api_key: str, omdb_client=None):
        """
        Initialize the TMDb Discover client.

        Args:
            api_key: TMDb API key for authentication.
            omdb_client: Optional OmdbClient for per-job IMDB rating filtering.
        """
        self.logger = LoggerManager.get_logger(self.__class__.__name__)
        self.api_key = api_key
        self.omdb_client = omdb_client
        self.tmdb_api_url = "https://api.themoviedb.org/3"
        self.session = None
        self.logger.debug("TMDbDiscover initialized")

    async def _get_session(self) -> aiohttp.ClientSession:
        if self.session is None or self.session.closed:
            self.session = aiohttp.ClientSession()
        return self.session

    async def close(self):
        if self.session and not self.session.closed:
            await self.session.close()

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.close()

    async def discover_movies(
        self,
        filters: Dict[str, Any],
        max_results: int = 20
    ) -> List[Dict[str, Any]]:
        """
        Discover movies using the TMDb Discover API with filters.

        Args:
            filters: Dictionary of filter parameters.
            max_results: Maximum number of results to return.

        Returns:
            List of movie dictionaries matching the filters.
        """
        normalized_filters = normalize_filters(filters)
        self.logger.debug(f"Discovering movies with normalized filters: {normalized_filters}")
        return await self._discover('movie', {**(filters or {}), **normalized_filters}, max_results)

    async def discover_tv(
        self,
        filters: Dict[str, Any],
        max_results: int = 20
    ) -> List[Dict[str, Any]]:
        """
        Discover TV shows using the TMDb Discover API with filters.

        Args:
            filters: Dictionary of filter parameters.
            max_results: Maximum number of results to return.

        Returns:
            List of TV show dictionaries matching the filters.
        """
        normalized_filters = normalize_filters(filters)
        self.logger.debug(f"Discovering TV shows with normalized filters: {normalized_filters}")
        return await self._discover('tv', {**(filters or {}), **normalized_filters}, max_results)

    async def _discover(
        self,
        media_type: str,
        filters: Dict[str, Any],
        max_results: int
    ) -> List[Dict[str, Any]]:
        """
        Internal method to perform discover API calls.

        Args:
            media_type: 'movie' or 'tv'.
            filters: Dictionary of filter parameters.
            max_results: Maximum number of results to return.

        Returns:
            List of content dictionaries.
        """
        results = []
        pages_needed = (max_results + CONTENT_PER_PAGE - 1) // CONTENT_PER_PAGE

        # Extract per-job IMDB filter params (not sent to TMDB API)
        rating_source = filters.get('rating_source', 'tmdb')
        imdb_rating_gte = filters.get('imdb_rating_gte')   # 0–10 scale from the UI slider
        imdb_min_votes = filters.get('imdb_min_votes')
        include_no_rating = filters.get('include_no_rating', True)
        use_imdb = rating_source in ('imdb', 'both') and self.omdb_client is not None
        # TMDb ignores without_origin_country, so excluded countries are checked here.
        excluded_countries = set(normalize_country_codes(filters.get('without_origin_country')))

        if use_imdb:
            self.logger.info(
                "IMDB filtering enabled for %s discover (source=%s, rating>=%s, votes>=%s)",
                media_type, rating_source, imdb_rating_gte, imdb_min_votes
            )

        async def process_item(item):
            if excluded_countries and not await self._passes_country_exclusion(item, media_type, excluded_countries):
                return None
            if use_imdb:
                # A movie whose country came from its details already carries its IMDb ID.
                imdb_id = (item.pop('_details_imdb_id') if '_details_imdb_id' in item
                           else await self._get_imdb_id(item['id'], media_type))
                if imdb_id:
                    imdb_data = await self.omdb_client.get_rating(imdb_id)
                    if not self._check_imdb_filter(
                        imdb_data, item, imdb_rating_gte, imdb_min_votes, include_no_rating
                    ):
                        return None
                elif not include_no_rating:
                    title = item.get('title') or item.get('name', 'Unknown')
                    self.logger.debug("Excluding %s: no IMDB ID found in TMDB data", title)
                    return None

            return self._format_result(item, media_type)

        for page in range(1, pages_needed + 1):
            self.logger.debug(f"Fetching discover page {page} for {media_type}")

            data = await self._fetch_discover_page(media_type, filters, page)
            if not data or 'results' not in data:
                self.logger.warning(f"No data returned for page {page}")
                break

            # Process items in batches to avoid over-fetching while benefiting from concurrency
            batch_size = 5
            for i in range(0, len(data['results']), batch_size):
                batch = data['results'][i:i + batch_size]
                batch_results = await asyncio.gather(*[process_item(item) for item in batch])

                for res in batch_results:
                    if res is not None:
                        results.append(res)
                        if len(results) >= max_results:
                            break

                if len(results) >= max_results:
                    break

            if len(results) >= max_results:
                break

            # Check if there are more pages
            if page >= data.get('total_pages', 1):
                break

            # Rate limit delay
            if page < pages_needed:
                await asyncio.sleep(RATE_LIMIT_SLEEP)

        self.logger.info(f"Discovered {len(results)} {media_type} items")
        return results[:max_results]

    async def _fetch_discover_page(
        self,
        media_type: str,
        filters: Dict[str, Any],
        page: int
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch a single page from the TMDb Discover API.

        Args:
            media_type: 'movie' or 'tv'.
            filters: Dictionary of filter parameters.
            page: Page number to fetch.

        Returns:
            API response data or None on error.
        """
        normalized_filters = normalize_filters(filters)
        merged_filters = {**(filters or {}), **normalized_filters}

        query_params = self._build_query_params(merged_filters)
        # The normalized year aliases add both movie and TV date keys. TMDb's
        # discover endpoints only accept the date keys for their own media type.
        invalid_date_keys = (
            ('primary_release_date.gte', 'primary_release_date.lte')
            if media_type == 'tv'
            else ('first_air_date.gte', 'first_air_date.lte')
        )
        for key in invalid_date_keys:
            query_params.pop(key, None)
        query_params['page'] = page

        self.logger.debug("Discover filters: %s", merged_filters)
        self.logger.debug("TMDb params: %s", query_params)
        query_params['api_key'] = self.api_key

        # Build query string
        query_string = '&'.join(f"{k}={v}" for k, v in query_params.items())
        url = f"{self.tmdb_api_url}/discover/{media_type}?{query_string}"

        self.logger.debug("Fetching TMDb discover/%s page %s", media_type, page)

        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status in HTTP_OK:
                    return await response.json()
                else:
                    integration_error("tmdb")
                    self.logger.error(
                        f"Error fetching discover {media_type}: {response.status}"
                    )
        except aiohttp.ClientError as e:
            integration_error("tmdb")
            self.logger.error(f"HTTP error during discover: {type(e).__name__}")
        except asyncio.TimeoutError:
            integration_error("tmdb")
            self.logger.error("Timeout during discover request")

        return None

    async def _passes_country_exclusion(self, item: Dict[str, Any], media_type: str, excluded: set) -> bool:
        """
        Whether a discovered title comes from none of the excluded countries.

        TV results carry ``origin_country``; movie results do not, so their countries come from a
        details call (origin, else production countries). A failed lookup skips the title.

        Args:
            item: Raw TMDb discover result.
            media_type: 'movie' or 'tv'.
            excluded: Upper-case country codes to skip.

        Returns:
            True when the title may be requested.
        """
        title = item.get('title') or item.get('name') or 'Unknown'
        countries = normalize_country_codes(item.get('origin_country'))
        if not countries:
            countries = await self._get_title_countries(item, media_type)
            if countries is None:
                self.logger.debug("Skipping %s: country of origin could not be checked", title)
                return False
        matched = sorted(set(countries) & excluded)
        if matched:
            self.logger.debug("Skipping %s: excluded country of origin %s", title, ', '.join(matched))
            return False
        return True

    async def _get_title_countries(self, item: Dict[str, Any], media_type: str) -> Optional[List[str]]:
        """
        Countries a title comes from, read from its TMDb details.

        For a movie the details also hold the IMDb ID, kept on the item as ``_details_imdb_id`` so
        the IMDb filter does not fetch the same details again.

        Args:
            item: Raw TMDb discover result.
            media_type: 'movie' or 'tv'.

        Returns:
            Upper-case codes (origin, else production countries; ``[]`` when TMDb has none), or None
            when the details could not be read.
        """
        tmdb_id = item['id']
        url = f"{self.tmdb_api_url}/{media_type}/{tmdb_id}?api_key={self.api_key}"
        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status not in HTTP_OK:
                    self.logger.debug("Details for %s %s returned HTTP %s", media_type, tmdb_id, response.status)
                    return None
                data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            # The error text can carry the request URL with the API key: log its type only.
            self.logger.debug("Failed to fetch details for %s %s: %s", media_type, tmdb_id, type(e).__name__)
            return None
        if not isinstance(data, dict):
            return None
        if media_type == 'movie':
            item['_details_imdb_id'] = data.get('imdb_id')
        return (normalize_country_codes(data.get('origin_country'))
                or normalize_country_codes(data.get('production_countries')))

    async def _get_imdb_id(self, tmdb_id: int, media_type: str) -> Optional[str]:
        """
        Fetch IMDB ID from TMDB for a movie or TV show.

        Args:
            tmdb_id: TMDB content ID.
            media_type: 'movie' or 'tv'.

        Returns:
            IMDB ID string (e.g. 'tt0816692') or None if unavailable.
        """
        try:
            if media_type == 'movie':
                url = f"{self.tmdb_api_url}/movie/{tmdb_id}?api_key={self.api_key}"
            else:
                url = f"{self.tmdb_api_url}/tv/{tmdb_id}/external_ids?api_key={self.api_key}"

            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    return data.get('imdb_id')
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.debug("Failed to fetch IMDB ID for %s %s: %s", media_type, tmdb_id, type(e).__name__)
        return None

    def _check_imdb_filter(
        self,
        imdb_data: Optional[Dict[str, Any]],
        item: Dict[str, Any],
        imdb_rating_gte: Optional[float],
        imdb_min_votes: Optional[int],
        include_no_rating: bool
    ) -> bool:
        """
        Return True if item should be included based on IMDB rating data.

        Args:
            imdb_data: Dict with 'imdb_rating' and 'imdb_votes', or None.
            item: Raw TMDB result item (for logging).
            imdb_rating_gte: Minimum IMDB rating on 0–10 scale, or None.
            imdb_min_votes: Minimum IMDB vote count, or None.
            include_no_rating: If True, pass through items with no IMDB data.

        Returns:
            True if the item passes the filter, False otherwise.
        """
        title = item.get('title') or item.get('name', 'Unknown')
        tmdb_id = item.get('id', 'unknown')

        if not imdb_data:
            if include_no_rating:
                return True
            self.logger.debug("Excluding %s: no IMDB rating data available", title)
            return False

        rating = imdb_data.get('imdb_rating')
        votes = imdb_data.get('imdb_votes')

        if rating is None:
            if include_no_rating:
                return True

            raw_rating = imdb_data.get('imdb_rating_raw')
            rating_label = raw_rating if raw_rating not in (None, '') else 'missing'
            media_label = 'movie' if item.get('title') else 'tv show'
            self.logger.debug(
                "Skipping %s %s (tmdb:%s) - OMDb returned imdbRating=%s and include_content_without_imdb_rating=false",
                media_label,
                title,
                tmdb_id,
                rating_label,
            )
            return False

        if imdb_rating_gte is not None and rating < float(imdb_rating_gte):
            self.logger.debug(
                "Excluding %s: IMDB rating %.1f below threshold %.1f", title, rating, imdb_rating_gte
            )
            return False

        if imdb_min_votes is not None and (votes is None or votes < int(imdb_min_votes)):
            self.logger.debug(
                "Excluding %s: IMDB votes %s below minimum %d", title, votes, imdb_min_votes
            )
            return False

        return True

    def _build_query_params(self, filters: Dict[str, Any]) -> Dict[str, Any]:
        """
        Build TMDb API query parameters from filter dictionary.

        Supported filters:
        - vote_average_gte: Minimum rating (0-10)
        - vote_average_lte: Maximum rating (0-10)
        - vote_count_gte: Minimum vote count
        - primary_release_date_gte: Release date from (YYYY-MM-DD)
        - primary_release_date_lte: Release date to (YYYY-MM-DD)
        - first_air_date_gte: First air date from (YYYY-MM-DD) for TV
        - first_air_date_lte: First air date to (YYYY-MM-DD) for TV
        - with_genres: Include genres (comma-separated IDs)
        - without_genres: Exclude genres (comma-separated IDs)
        - with_original_language: Language code (en, it, ja, etc.)
        - watch_region: ISO 3166-1 country code for streaming providers
        - with_watch_providers: Providers to exclude in the selected region, sent as
          without_watch_providers. TMDb matches every availability type, so rent/buy
          counts too and include_tvod does not apply.
        - sort_by: Sort order (popularity.desc, vote_average.desc, etc.)
        - include_adult: Include adult content (default False)

        Args:
            filters: Dictionary of filter parameters.

        Returns:
            Dictionary of TMDb API query parameters.
        """
        params = {}
        normalized_filters = normalize_filters(filters)

        # Canonical filters are converted centrally, then adapted to TMDb API key format.
        canonical_tmdb_params = build_tmdb_params(normalized_filters)
        tmdb_key_mapping = {
            'primary_release_date_gte': 'primary_release_date.gte',
            'primary_release_date_lte': 'primary_release_date.lte',
            'vote_average_gte': 'vote_average.gte',
            'with_original_language': 'with_original_language',
            'with_genres': 'with_genres',
        }
        for source_key, target_key in tmdb_key_mapping.items():
            if source_key in canonical_tmdb_params:
                params[target_key] = canonical_tmdb_params[source_key]

        year_from = normalized_filters.get('year_from')
        if year_from is not None and 'first_air_date_gte' not in filters:
            params['first_air_date.gte'] = f"{year_from}-01-01"

        year_to = normalized_filters.get('year_to')
        if year_to is not None and 'first_air_date_lte' not in filters:
            params['first_air_date.lte'] = f"{year_to}-12-31"

        # Determine if TMDB rating/vote filters should be skipped
        # (when IMDB-only source is selected, TMDB rating checks are replaced by IMDB checks)
        rating_source = filters.get('rating_source', 'tmdb')
        skip_tmdb_rating = rating_source == 'imdb'
        if skip_tmdb_rating:
            params.pop('vote_average.gte', None)

        # Direct parameter mapping (internal IMDB keys are intentionally excluded)
        param_mapping = {
            'vote_average_gte': 'vote_average.gte',
            'vote_average_lte': 'vote_average.lte',
            'vote_count_gte': 'vote_count.gte',
            'vote_count_lte': 'vote_count.lte',
            'primary_release_date_gte': 'primary_release_date.gte',
            'primary_release_date_lte': 'primary_release_date.lte',
            'first_air_date_gte': 'first_air_date.gte',
            'first_air_date_lte': 'first_air_date.lte',
            'with_original_language': 'with_original_language',
            'sort_by': 'sort_by',
            'include_adult': 'include_adult',
            'with_runtime_gte': 'with_runtime.gte',
            'with_runtime_lte': 'with_runtime.lte',
            'min_runtime': 'with_runtime.gte',
        }

        for filter_key, api_key in param_mapping.items():
            if skip_tmdb_rating and filter_key in ('vote_average_gte', 'vote_count_gte'):
                continue
            if filter_key not in filters:
                continue

            value = filters[filter_key]
            if value is None:
                continue
            if isinstance(value, str) and not value.strip():
                continue

            if filter_key == 'with_original_language':
                normalized = self._normalize_language_code(value)
                if not normalized:
                    continue
                params[api_key] = normalized
                continue

            params[api_key] = value

        if 'without_genres' in filters and filters['without_genres']:
            genres = filters['without_genres']
            if isinstance(genres, list):
                params['without_genres'] = ','.join(str(g) for g in genres)
            else:
                params['without_genres'] = str(genres)

        if filters.get('without_keywords'):
            keyword_ids = []
            for keyword in filters['without_keywords']:
                try:
                    keyword_ids.append(str(int(keyword.get('id') if isinstance(keyword, dict) else keyword)))
                except (TypeError, ValueError):
                    continue
            if keyword_ids:
                params['without_keywords'] = ','.join(dict.fromkeys(keyword_ids))

        included_countries = normalize_country_codes(filters.get('with_origin_country'))
        if included_countries:
            # Pipe means OR: a title from any of these countries.
            params['with_origin_country'] = '|'.join(included_countries)

        watch_region = filters.get('watch_region')
        if isinstance(watch_region, str):
            region = watch_region.strip()
            if len(region) == 2 and region.isascii() and region.isalpha():
                params['watch_region'] = region.upper()

        excluded_providers = filters.get('with_watch_providers')
        if 'watch_region' in params and isinstance(excluded_providers, list):
            provider_ids = []
            for provider in excluded_providers:
                provider_id = provider.get('provider_id') if isinstance(provider, dict) else provider
                provider_id = str(provider_id).strip()
                if provider_id.isascii() and provider_id.isdecimal():
                    provider_ids.append(provider_id)
            if provider_ids:
                params['without_watch_providers'] = '|'.join(dict.fromkeys(provider_ids))

        # Default sort if not specified
        if 'sort_by' not in params:
            params['sort_by'] = 'popularity.desc'

        # Default to exclude adult content
        if 'include_adult' not in params:
            params['include_adult'] = 'false'

        self.logger.debug(f"Built query params: {params}")
        return params

    @staticmethod
    def _normalize_language_code(value: Any) -> Optional[str]:
        """Normalize language filter values to ISO 639-1/2 code when possible."""
        if isinstance(value, dict):
            for key in ('iso_639_1', 'id', 'code'):
                if key in value:
                    return TMDbDiscover._normalize_language_code(value.get(key))
            return None

        if isinstance(value, list):
            if not value:
                return None
            return TMDbDiscover._normalize_language_code(value[0])

        if not isinstance(value, str):
            return None

        normalized = value.strip().lower()
        if not normalized:
            return None
        if normalized in ('any language', 'any', 'all'):
            return None
        if not normalized.isalpha() or len(normalized) not in (2, 3):
            return None
        return normalized

    def _format_result(self, item: Dict[str, Any], media_type: str) -> Dict[str, Any]:
        """
        Format a TMDb API result item.

        Args:
            item: Raw API result item.
            media_type: 'movie' or 'tv'.

        Returns:
            Formatted result dictionary.
        """
        return {
            'id': item['id'],
            'title': item.get('title') if media_type == 'movie' else item.get('name'),
            'media_type': media_type,
            'rating': item.get('vote_average'),
            'votes': item.get('vote_count'),
            'release_date': (
                item.get('release_date') if media_type == 'movie'
                else item.get('first_air_date')
            ),
            'origin_country': item.get('origin_country', []),
            'original_language': item.get('original_language', ''),
            'poster_path': (
                f"https://image.tmdb.org/t/p/w500{item.get('poster_path')}"
                if item.get('poster_path') else None
            ),
            'backdrop_path': (
                f"https://image.tmdb.org/t/p/w1280{item.get('backdrop_path')}"
                if item.get('backdrop_path') else None
            ),
            'overview': item.get('overview'),
            'genre_ids': item.get('genre_ids', []),
            'popularity': item.get('popularity'),
        }

    async def get_genres(self, media_type: str) -> List[Dict[str, Any]]:
        """
        Get the list of available genres from TMDb.

        Args:
            media_type: 'movie' or 'tv'.

        Returns:
            List of genre dictionaries with id and name.
        """
        url = f"{self.tmdb_api_url}/genre/{media_type}/list?api_key={self.api_key}"

        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    return data.get('genres', [])
                else:
                    self.logger.error(f"Error fetching genres: {response.status}")
        except aiohttp.ClientError as e:
            self.logger.error(f"HTTP error fetching genres: {type(e).__name__}")

        return []

    async def search_keywords(self, query: str) -> List[Dict[str, Any]]:
        """Search TMDb keywords for the job-filter picker."""
        url = f"{self.tmdb_api_url}/search/keyword?api_key={self.api_key}&query={quote_plus(query)}"
        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status in HTTP_OK:
                    return [
                        {'id': keyword['id'], 'name': keyword['name']}
                        for keyword in (await response.json()).get('results', [])
                        if keyword.get('id') is not None and keyword.get('name')
                    ]
                self.logger.error("Error searching TMDb keywords: %s", response.status)
        except aiohttp.ClientError as exc:
            self.logger.error("HTTP error searching TMDb keywords: %s", exc)
        return []

    async def get_languages(self) -> List[Dict[str, Any]]:
        """
        Get the list of available languages from TMDb.

        Returns:
            List of language dictionaries.
        """
        url = f"{self.tmdb_api_url}/configuration/languages?api_key={self.api_key}"

        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status in HTTP_OK:
                    return await response.json()
                else:
                    self.logger.error(f"Error fetching languages: {response.status}")
        except aiohttp.ClientError as e:
            self.logger.error(f"HTTP error fetching languages: {type(e).__name__}")

        return []

    async def get_countries(self) -> List[Dict[str, Any]]:
        """
        Get every country TMDb knows, for the country-of-origin job filters.

        Returns:
            Country dicts with iso_3166_1 and english_name keys, sorted by English name; [] on error.
        """
        url = f"{self.tmdb_api_url}/configuration/countries?api_key={self.api_key}"
        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status not in HTTP_OK:
                    self.logger.error("Error fetching countries: HTTP %s", response.status)
                    return []
                data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            self.logger.error("Error fetching countries: %s", type(e).__name__)
            return []
        if not isinstance(data, list):
            self.logger.error("Error fetching countries: unexpected response")
            return []
        countries = [{'iso_3166_1': c['iso_3166_1'].upper(), 'english_name': c.get('english_name') or c['iso_3166_1']}
                     for c in data
                     if isinstance(c, dict) and isinstance(c.get('iso_3166_1'), str)]
        return sorted(countries, key=lambda c: c['english_name'])

    async def get_watch_regions(self) -> List[Dict[str, Any]]:
        """
        Get the list of available watch provider regions from TMDb.

        Returns:
            List of region dicts with iso_3166_1 and english_name keys.
        """
        url = f"{self.tmdb_api_url}/watch/providers/regions?api_key={self.api_key}"

        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    return sorted(data.get('results', []), key=lambda x: x.get('english_name', ''))
                else:
                    self.logger.error(f"Error fetching watch regions: {response.status}")
        except aiohttp.ClientError as e:
            self.logger.error(f"HTTP error fetching watch regions: {type(e).__name__}")

        return []

    async def get_streaming_providers(self, region: str) -> List[Dict[str, Any]]:
        """
        Get the list of available streaming providers for a region from TMDb.

        Args:
            region: ISO 3166-1 region code (e.g. 'IT', 'US').

        Returns:
            List of provider dicts with provider_id and provider_name keys.
        """
        url = f"{self.tmdb_api_url}/watch/providers/movie?api_key={self.api_key}&watch_region={region}"

        try:
            session = await self._get_session()
            async with session.get(url, timeout=REQUEST_TIMEOUT) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    return sorted(
                        data.get('results', []),
                        key=lambda x: x.get('display_priority', 999)
                    )
                else:
                    self.logger.error(f"Error fetching streaming providers: {response.status}")
        except aiohttp.ClientError as e:
            self.logger.error(f"HTTP error fetching streaming providers: {type(e).__name__}")

        return []
