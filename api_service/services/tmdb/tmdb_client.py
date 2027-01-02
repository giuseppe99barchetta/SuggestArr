"""
This module provides a client for interacting with The Movie Database (TMDb) API.
It includes functionality to retrieve similar movies, similar TV shows, and convert
TVDb IDs to TMDb IDs.

Classes:
    - TMDbClient: A class to interact with the TMDb API.
"""

import aiohttp
import asyncio
from contextlib import asynccontextmanager
from api_service.services.http.base_client import BaseHTTPClient
from api_service.config.logger_manager import LoggerManager
from api_service.services.filter_normalization import normalize_country_codes
from api_service.services.tmdb.logos import LOGO_URL, pick_logo

# Constants for HTTP status codes and timeout
HTTP_OK = {200, 201}
REQUEST_TIMEOUT = 10   # Timeout in seconds for HTTP requests
CONTENT_PER_PAGE = 20  # Number of content items per page in TMDb API responses
RATE_LIMIT_SLEEP = 0.3 # Delay between requests to avoid rate limiting
MAX_CONCURRENT_REQUESTS = 8  # Per client: seeds run concurrently and each checks items in batches
RATE_LIMIT_RETRIES = 3       # Extra attempts after an HTTP 429
MAX_RETRY_AFTER = 10         # Seconds; caps a large or missing Retry-After

class TMDbClient(BaseHTTPClient):
    """
    A client to interact with The Movie Database (TMDb) API to retrieve information
    related to movies, TV shows, and external IDs.
    """

    def __init__(self, api_key, search_size, tmdb_threshold, tmdb_min_votes,
                include_no_ratings, filter_release_year, filter_language, filter_genre,
                filter_region_provider, filter_streaming_services, filter_min_runtime=None,
                rating_source='tmdb', imdb_threshold=None, imdb_min_votes=None,
                omdb_client=None, include_tvod=False, filter_release_year_to=None,
                filter_genres_include=None, only_first_movie_in_collection=False,
                filter_keywords_exclude=None, filter_countries_include=None,
                filter_countries_exclude=None
                ):
        """
        Initializes the TMDbClient with the provided API key.
        :param api_key: API key to authenticate requests to TMDb.
        :param filter_min_runtime: Minimum runtime in minutes; items shorter than this are excluded.
        :param rating_source: Which rating source to use for filtering ('tmdb', 'imdb', or 'both').
        :param imdb_threshold: Minimum IMDB rating threshold (0-100 scale).
        :param imdb_min_votes: Minimum IMDB vote count.
        :param omdb_client: OmdbClient instance for IMDB rating lookups, or None.
        :param include_tvod: If True, also check rent/buy availability when matching streaming providers.
                             If False (default), only subscription-based (flatrate) providers are checked.
        :param filter_countries_include: Country codes of origin; a title must come from one of them.
        :param filter_countries_exclude: Country codes of origin; a title from any of them is skipped.
        """
        super().__init__()
        self.api_key = api_key
        self.search_size = search_size
        self.tmdb_threshold = tmdb_threshold
        self.tmdb_min_votes = tmdb_min_votes
        self.include_no_ratings = include_no_ratings
        # Legacy/imported configs may store FILTER_LANGUAGE as a bare "es" string; iterating it would yield chars.
        if isinstance(filter_language, str):
            filter_language = [code.strip() for code in filter_language.split(',') if code.strip()]
        self.language_filter = filter_language
        self.release_year_filter = filter_release_year
        self.release_year_filter_to = int(filter_release_year_to) if filter_release_year_to is not None else None
        self.genre_filter = filter_genre
        self.included_genres = filter_genres_include or []
        self.excluded_keyword_ids = {
            int(keyword.get('id') if isinstance(keyword, dict) else keyword)
            for keyword in (filter_keywords_exclude or [])
            if str(keyword.get('id') if isinstance(keyword, dict) else keyword).isdigit()
        }
        self.included_countries = set(normalize_country_codes(filter_countries_include))
        self.excluded_countries = set(normalize_country_codes(filter_countries_exclude))
        self.pages = (self.search_size + CONTENT_PER_PAGE - 1) // CONTENT_PER_PAGE
        self.region_provider = filter_region_provider
        self.excluded_streaming_services = filter_streaming_services
        self.filter_min_runtime = int(filter_min_runtime) if filter_min_runtime else None
        self.rating_source = rating_source
        self.imdb_threshold = int(imdb_threshold) if imdb_threshold is not None else 60
        self.imdb_min_votes = int(imdb_min_votes) if imdb_min_votes is not None else 100
        self.omdb_client = omdb_client
        self.include_tvod = include_tvod
        self.only_first_movie_in_collection = bool(only_first_movie_in_collection)
        self._collection_first_movie_ids = {}
        self.tmdb_api_url = "https://api.themoviedb.org/3"
        self._request_slots = None  # Created on first use, inside the event loop that runs the job
        self.logger.debug("TMDbClient initialized with API key: ***")

    @staticmethod
    def _retry_after(value, attempt):
        """Seconds to wait before retrying a 429: TMDb's ``Retry-After``, else exponential backoff.

        :param value: The ``Retry-After`` header value, or None.
        :param attempt: Zero-based attempt that was rate limited.
        :return: Delay in seconds, between 0 and MAX_RETRY_AFTER.
        """
        try:
            delay = float(value)
        except (TypeError, ValueError):
            delay = 2 ** attempt
        return min(max(delay, 0.0), MAX_RETRY_AFTER)

    @asynccontextmanager
    async def _tmdb_get(self, url):
        """GET a TMDb URL with at most MAX_CONCURRENT_REQUESTS in flight, retrying HTTP 429.

        Yields the response; when the retries run out, the last 429 is yielded so the caller
        handles it like any other error status. Network errors propagate to the caller.
        The slot is held while the caller reads the body, so callers must not start another
        TMDb request inside the ``async with`` block.

        :param url: Full TMDb URL, including the API key.
        """
        if self._request_slots is None:
            self._request_slots = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        session = await self._get_session()
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            async with self._request_slots:
                async with session.get(url, timeout=self.REQUEST_TIMEOUT) as response:
                    if response.status != 429 or attempt == RATE_LIMIT_RETRIES:
                        yield response
                        return
                    delay = self._retry_after(response.headers.get('Retry-After'), attempt)
            self.logger.debug("TMDb rate limit hit; retrying in %.1fs (attempt %d of %d)",
                              delay, attempt + 1, RATE_LIMIT_RETRIES)
            await asyncio.sleep(delay)

    async def _fetch_recommendations(self, content_id, content_type, dry_run=False):
        """
        Fetches recommendations for a specific movie or TV show by applying filters.

        :param dry_run: When True, returns ALL candidates (including those that fail filters)
                        with a 'filter_results' dict attached to each item so the caller can
                        display which filters passed or failed. The search_size cap is not
                        applied in dry-run mode (all items from the fetched pages are returned).
        """
        self.logger.debug("Fetching recommendations for %s with ID %s (dry_run=%s)", content_type, content_id, dry_run)
        search = []
        async def process_item(item):
            filter_result = self._apply_filters(item, content_type)
            core_passed = filter_result['passed']

            # In normal mode skip failing items early (no detail API calls wasted)
            if not dry_run and not core_passed:
                return None

            # Decided once: a title already judged from its own countries keeps that result.
            country_pending = self.needs_country_details(item)
            needs_detail_call = (
                self.filter_min_runtime
                or self.rating_source in ('imdb', 'both')
                or (content_type == 'movie' and self.only_first_movie_in_collection)
                or self.excluded_keyword_ids
                or country_pending
            )
            runtime = None
            imdb_id = None
            details = None

            # Only make detail API calls when the item passes core filters or we're in
            # dry-run mode (so we can show runtime/IMDB results for passing items).
            if needs_detail_call and (core_passed or dry_run):
                details = await self._get_item_details(item['id'], content_type)
                if details is None:
                    # Fail closed: the detail filters cannot be checked, so the title waits for a later run.
                    if not dry_run:
                        self._log_exclusion_reason(item, 'TMDb details unavailable', content_type)
                        return None
                    filter_result['details'] = {'passed': False, 'label': 'TMDb details',
                                                'reason': 'TMDb details unavailable'}
                    filter_result['passed'] = False
                    if country_pending:
                        filter_result['country'] = {'passed': False, 'label': 'Country',
                                                    'reason': 'TMDb details unavailable'}
                runtime = details.get('runtime') if details else None
                imdb_id = details.get('imdb_id') if details else None

                if country_pending and details is not None:
                    country = self._country_result(details.get('countries') or [])
                    if dry_run:
                        filter_result['country'] = country
                        if not country['passed']:
                            filter_result['passed'] = False
                    elif not country['passed']:
                        self._log_exclusion_reason(item, f"country of origin: {country['reason']}", content_type)
                        return None

            if content_type == 'movie' and self.only_first_movie_in_collection:
                is_first = await self.is_first_movie_in_collection(item['id'], details)
                if dry_run:
                    filter_result['movie_collection'] = {
                        'passed': bool(is_first), 'label': 'Movie collection',
                        'reason': None if is_first else ('Not the first movie in its collection' if is_first is False
                                                         else 'Collection could not be checked'),
                    }
                    if not is_first:
                        filter_result['passed'] = False
                elif not is_first:
                    self._log_exclusion_reason(item, 'not the first movie in its collection' if is_first is False
                                               else 'collection could not be checked', content_type)
                    return None

            # Runtime check
            if self.filter_min_runtime:
                if runtime is not None:
                    runtime_passed = runtime >= self.filter_min_runtime
                    if dry_run:
                        filter_result['runtime'] = {
                            'passed': runtime_passed, 'label': 'Runtime',
                            'value': f'{runtime}min',
                            'reason': f'Below {self.filter_min_runtime}min' if not runtime_passed else None,
                        }
                        if not runtime_passed:
                            filter_result['passed'] = False
                    elif not runtime_passed:
                        self._log_exclusion_reason(
                            item,
                            f"runtime {runtime}min below minimum {self.filter_min_runtime}min",
                            content_type,
                        )
                        return None
                elif dry_run and core_passed:
                    filter_result['runtime'] = {'passed': None, 'label': 'Runtime', 'reason': 'Unknown runtime'}

            if self.excluded_keyword_ids:
                excluded_keywords = self._get_excluded_keywords(details)
                if excluded_keywords:
                    names = ', '.join(keyword.get('name', str(keyword['id'])) for keyword in excluded_keywords)
                    if dry_run:
                        filter_result['keywords'] = {
                            'passed': False, 'label': 'TMDb keywords', 'reason': f'Excluded: {names}',
                        }
                        filter_result['passed'] = False
                    else:
                        self._log_exclusion_reason(item, f"excluded TMDb keywords: {names}", content_type)
                        return None
                elif dry_run and core_passed:
                    filter_result['keywords'] = {'passed': True, 'label': 'TMDb keywords'}

            # IMDB rating check
            if self.rating_source in ('imdb', 'both') and self.omdb_client:
                if imdb_id:
                    imdb_data = await self.omdb_client.get_rating(imdb_id)
                    if dry_run:
                        imdb_result = self._get_imdb_filter_result(imdb_data)
                        filter_result['imdb_rating'] = imdb_result
                        if not imdb_result['passed']:
                            filter_result['passed'] = False
                    elif not self._apply_imdb_filter(imdb_data, item, content_type):
                        return None
                else:
                    if not self.include_no_ratings:
                        if dry_run:
                            filter_result['imdb_rating'] = {
                                'passed': False, 'label': 'IMDB',
                                'reason': 'No IMDB ID found',
                            }
                            filter_result['passed'] = False
                        else:
                            self._log_exclusion_reason(item, "no IMDB ID found", content_type)
                            return None
                    elif dry_run and core_passed:
                        filter_result['imdb_rating'] = {
                            'passed': None, 'label': 'IMDB',
                            'reason': 'No IMDB ID',
                        }

            formatted = self._format_result(item, content_type)
            if dry_run:
                formatted['filter_results'] = filter_result
            return formatted

        for page in range(1, self.pages + 1):
            self.logger.debug("Fetching page %d of recommendations", page)
            data = await self._fetch_page_data(content_id, content_type, page)
            if not data:
                self.logger.debug("No data returned for page %d", page)
                break

            # Process items in batches to avoid over-fetching while still benefiting from concurrency
            batch_size = 5
            for i in range(0, len(data['results']), batch_size):
                batch = data['results'][i:i + batch_size]
                results = await asyncio.gather(*[process_item(item) for item in batch])

                for res in results:
                    if res is not None:
                        search.append(res)
                        if not dry_run and len(search) >= self.search_size:
                            break

                if not dry_run and len(search) >= self.search_size:
                    self.logger.debug("Reached search size limit of %d", self.search_size)
                    break

            if not dry_run and len(search) >= self.search_size:
                break

            # Sleep to avoid rate limiting
            if page < self.pages:
                self.logger.debug("Sleeping for %f seconds to avoid rate limiting", RATE_LIMIT_SLEEP)
                await asyncio.sleep(RATE_LIMIT_SLEEP)

        self.logger.debug("Returning %d recommendations (dry_run=%s)", len(search), dry_run)
        return search if dry_run else search[:self.search_size]

    async def _fetch_page_data(self, content_id, content_type, page):
        """
        Fetches a single page of recommendations from TMDb API.
        """
        url = f"{self.tmdb_api_url}/{content_type}/{content_id}/recommendations?api_key={self.api_key}&page={page}"
        self.logger.debug("Fetching TMDb recommendations for %s %s page %s", content_type, content_id, page)
        try:
            async with self._tmdb_get(url) as response:
                if response.status in HTTP_OK:
                    self.logger.debug("Successfully fetched data for page %d", page)
                    return await response.json()
                else:
                    self.logger.error("Error retrieving %s recommendations: %d", content_type, response.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error("An error occurred while requesting %s recommendations: %s", content_type, str(e).replace(self.api_key, "***"))
        return None
    
    async def get_tv_seasons(self, tmdb_id):
        """Return a show's TVDB id, status and the episode count of each regular season.

        :param tmdb_id: TMDb id of the show.
        :return: ``{'tvdb_id': int | None, 'status': str | None, 'seasons': {season_number: episode_count}}`` (specials,
            season 0, are left out; an unknown count is None), or None when TMDb did not answer.
        """
        url = f"{self.tmdb_api_url}/tv/{int(tmdb_id)}?api_key={self.api_key}&append_to_response=external_ids"
        try:
            async with self._tmdb_get(url) as response:
                if response.status not in HTTP_OK:
                    self.logger.warning("TMDb returned %d for the seasons of tv:%s", response.status, tmdb_id)
                    return None
                data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error("Could not fetch the seasons of tv:%s: %s", tmdb_id,
                              str(e).replace(self.api_key, "***"))
            return None
        seasons = {}
        for season in data.get('seasons') or []:
            number = season.get('season_number')
            if isinstance(number, int) and number > 0:
                count = season.get('episode_count')
                seasons[number] = count if type(count) is int else None  # a bool is not a count
        tvdb_id = (data.get('external_ids') or {}).get('tvdb_id')
        return {'tvdb_id': tvdb_id if isinstance(tvdb_id, int) else None, 'status': data.get('status'),
                'seasons': seasons}

    async def get_episode_numbers(self, tmdb_id, seasons):
        """Return the episode numbers TMDb lists for some seasons of a show.

        :param tmdb_id: TMDb id of the show.
        :param seasons: Season numbers to read.
        :return: ``{season_number: {episode_number}}``, or None when TMDb did not answer for all of them
            or an episode has no valid number.
        """
        seasons, numbers = list(seasons), {}
        for start in range(0, len(seasons), CONTENT_PER_PAGE):  # TMDb appends at most 20 per request
            chunk = seasons[start:start + CONTENT_PER_PAGE]
            url = (f"{self.tmdb_api_url}/tv/{int(tmdb_id)}?api_key={self.api_key}&append_to_response="
                   + ','.join(f'season/{number}' for number in chunk))
            try:
                async with self._tmdb_get(url) as response:
                    if response.status not in HTTP_OK:
                        self.logger.warning("TMDb returned %d for the episodes of tv:%s", response.status, tmdb_id)
                        return None
                    data = await response.json()
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.logger.error("Could not fetch the episodes of tv:%s: %s", tmdb_id,
                                  str(e).replace(self.api_key, "***"))
                return None
            for number in chunk:
                episodes = (data.get(f'season/{number}') or {}).get('episodes')
                # type(), not isinstance: True would pass for episode 1.
                if episodes is None or any(type(episode.get('episode_number')) is not int for episode in episodes):
                    return None
                numbers[number] = {episode['episode_number'] for episode in episodes}
        return numbers

    async def get_metadata(self, tmdb_id, content_type):
        """
        Fetch metadata for a movie or TV show by its TMDb ID.
        :param tmdb_id: The TMDb ID of the movie or TV show.
        :param content_type: The type of content ('movie' or 'tv').
        :return: A dictionary with metadata details or None if not found.
        """
        url = f"{self.tmdb_api_url}/{content_type}/{tmdb_id}?api_key={self.api_key}"
        images_url = f"{self.tmdb_api_url}/{content_type}/{tmdb_id}/images?api_key={self.api_key}"
        self.logger.debug("Fetching metadata for %s with ID %s", content_type, tmdb_id)
        
        try:
            async with self._tmdb_get(url) as details_response:
                if details_response.status in HTTP_OK:
                    data = await details_response.json()
                    metadata = self._format_result(data, content_type)
                    self.logger.debug("Successfully fetched metadata for %s with ID %s", content_type, tmdb_id)
                else:
                    self.logger.error("Failed to retrieve metadata for TMDb ID %s: %d", tmdb_id, details_response.status)
                    return None

            # Fetch images for logo
            async with self._tmdb_get(images_url) as images_response:
                if images_response.status in HTTP_OK:
                    images_data = await images_response.json()
                    logo_path = pick_logo(images_data.get("logos"))
                    if logo_path:
                        metadata["logo_path"] = LOGO_URL.format(logo_path)
                    self.logger.debug("Successfully fetched logo for %s with ID %s", content_type, tmdb_id)
                else:
                    self.logger.warning("Failed to retrieve logos for TMDb ID %s: %d", tmdb_id, images_response.status)
                    metadata["logo_path"] = None

            return metadata

        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error("An error occurred while fetching metadata for TMDb ID %s: %s", tmdb_id, str(e).replace(self.api_key, "***"))
        
        return None

    @staticmethod
    def _item_countries(data):
        """Countries a title comes from: TMDb ``origin_country``, else its production countries.

        :param data: A TMDb list item, search result or details response.
        :return: Upper-case codes; ``[]`` when the data carries none.
        """
        origin = normalize_country_codes((data or {}).get('origin_country'))
        if origin:
            return origin
        return normalize_country_codes((data or {}).get('production_countries'))

    def _country_filter_set(self):
        """Whether the job keeps or skips titles by country of origin."""
        return bool(self.included_countries or self.excluded_countries)

    def needs_country_details(self, item):
        """Whether the country check must wait for a TMDb details call.

        A partial item (movie recommendations and search results, or a formatted result, which always
        carries ``origin_country: []``) has no usable country, so empty means "look it up".
        """
        return self._country_filter_set() and not self._item_countries(item)

    def _country_result(self, countries):
        """Judge a title's countries against the job's include and exclude lists.

        Any match counts: an included country keeps a title, an excluded one drops it. A title with no
        known country fails an include list and passes an exclude list.

        :param countries: The title's country codes.
        :return: Filter result dict with ``passed``, ``label``, ``value`` and, on failure, ``reason``.
        """
        found = set(countries)
        value = ', '.join(countries) or None
        if self.included_countries and not found & self.included_countries:
            wanted = ', '.join(sorted(self.included_countries))
            return {'passed': False, 'label': 'Country', 'value': value, 'reason': f'Not from [{wanted}]'}
        excluded = sorted(found & self.excluded_countries)
        if excluded:
            return {'passed': False, 'label': 'Country', 'value': value,
                    'reason': f'Excluded: {", ".join(excluded)}'}
        return {'passed': True, 'label': 'Country', 'value': value}

    def _apply_filters(self, item, content_type, complete_details=False):
        """
        Applies rating, language, release year, and genre filters to a content item.
        Returns a dict with per-filter results and an overall 'passed' key.

        Each filter entry has at minimum {'passed': bool|None, 'label': str}.
        Optional keys: 'value' (current value), 'reason' (why it failed).
        'passed' is None when the filter is not configured / not applicable.

        When rating_source is 'imdb', TMDB vote_average/vote_count checks are skipped
        (IMDB rating will be checked separately via OMDb). All other TMDB filters
        (language, genre, year) are always applied.

        The country of origin is judged here only when the item carries it, or when
        ``complete_details`` says the item is a full TMDb details response (so no country means none).
        Otherwise the caller checks it after a details call (see ``needs_country_details``).
        """
        results = {}
        overall = True

        # Support both raw TMDB API keys (vote_average / vote_count) and the
        # formatted keys produced by _format_result (rating / votes).
        rating = item.get('vote_average') if item.get('vote_average') is not None else item.get('rating')
        votes = item.get('vote_count') if item.get('vote_count') is not None else item.get('votes')

        # TMDB rating / votes — only when TMDB ratings are used
        if self.rating_source != 'imdb':
            if not self.include_no_ratings and (rating is None or votes is None):
                self._log_exclusion_reason(item, "missing rating or votes", content_type)
                results['tmdb_rating'] = {'passed': False, 'label': 'Rating', 'reason': 'Missing rating/votes'}
                overall = False
            else:
                rating_pass = rating is None or rating >= self.tmdb_threshold / 10
                votes_pass = votes is None or votes >= self.tmdb_min_votes

                if not rating_pass:
                    self._log_exclusion_reason(item, f"TMDB rating below threshold of {int(self.tmdb_threshold)}%", content_type)
                    results['tmdb_rating'] = {
                        'passed': False, 'label': 'Rating',
                        'value': round(rating, 1),
                        'reason': f'Below {self.tmdb_threshold}%',
                    }
                    overall = False
                else:
                    results['tmdb_rating'] = {
                        'passed': True, 'label': 'Rating',
                        'value': round(rating, 1) if rating is not None else None,
                    }

                if not votes_pass:
                    self._log_exclusion_reason(item, f"TMDB votes below minimum threshold of {self.tmdb_min_votes}", content_type)
                    results['tmdb_votes'] = {
                        'passed': False, 'label': 'Votes',
                        'value': votes,
                        'reason': f'Below {self.tmdb_min_votes}',
                    }
                    overall = False
                else:
                    results['tmdb_votes'] = {
                        'passed': True, 'label': 'Votes',
                        'value': votes,
                    }

        # Language filter
        original_language = item.get('original_language')
        if self.language_filter:
            selected_language_ids = []
            selected_language_names = []
            for lang in self.language_filter:
                if isinstance(lang, dict):
                    selected_language_ids.append(lang.get('id', lang.get('iso_639_1')))
                    selected_language_names.append(lang.get('english_name', lang.get('name', str(lang))))
                else:
                    selected_language_ids.append(lang)
                    selected_language_names.append(str(lang))

            if original_language not in selected_language_ids:
                names_str = ', '.join(selected_language_names)
                self._log_exclusion_reason(
                    item,
                    f"language '{original_language}' not in selected languages: {names_str}",
                    content_type,
                )
                results['language'] = {
                    'passed': False, 'label': 'Language',
                    'value': original_language,
                    'reason': f'Not in [{names_str}]',
                }
                overall = False
            else:
                results['language'] = {'passed': True, 'label': 'Language', 'value': original_language}

        # Country of origin filter
        if self._country_filter_set() and (complete_details or self._item_countries(item)):
            country = self._country_result(self._item_countries(item))
            results['country'] = country
            if not country['passed']:
                self._log_exclusion_reason(item, f"country of origin: {country['reason']}", content_type)
                overall = False

        # Release year filter
        release_date = item.get('release_date') if content_type == 'movie' else item.get('first_air_date')
        if release_date:
            year_str = release_date[:4]
            if int(year_str) < self.release_year_filter:
                self._log_exclusion_reason(item, f"release year {year_str} before {self.release_year_filter}", content_type)
                results['release_year'] = {
                    'passed': False, 'label': 'Year',
                    'value': year_str,
                    'reason': f'Before {self.release_year_filter}',
                }
                overall = False
            elif self.release_year_filter_to is not None and int(year_str) > self.release_year_filter_to:
                self._log_exclusion_reason(item, f"release year {year_str} after {self.release_year_filter_to}", content_type)
                results['release_year'] = {
                    'passed': False, 'label': 'Year',
                    'value': year_str,
                    'reason': f'After {self.release_year_filter_to}',
                }
                overall = False
            else:
                results['release_year'] = {'passed': True, 'label': 'Year', 'value': year_str}

        # Genre filters
        item_genres = item.get('genre_ids', [])
        if self.included_genres:
            included = {int(genre.get('id')) if isinstance(genre, dict) else int(genre)
                        for genre in self.included_genres}
            if not included.intersection(item_genres):
                self._log_exclusion_reason(item, "no included genre matched", content_type)
                results['genres'] = {
                    'passed': False, 'label': 'Genres',
                    'reason': 'Does not match an included genre',
                }
                overall = False

        if self.genre_filter:
            genre_ids_to_exclude = []
            excluded_genres_names = []

            for genre in self.genre_filter:
                if isinstance(genre, dict):
                    genre_id = genre.get('id')
                    genre_ids_to_exclude.append(genre_id)
                    if genre_id in item_genres:
                        excluded_genres_names.append(genre.get('name', str(genre_id)))
                else:
                    try:
                        genre_id = int(genre)
                        genre_ids_to_exclude.append(genre_id)
                        if genre_id in item_genres:
                            excluded_genres_names.append(str(genre_id))
                    except (ValueError, TypeError):
                        pass

            if any(genre_id in item_genres for genre_id in genre_ids_to_exclude):
                self._log_exclusion_reason(item, f"excluded genres: {', '.join(excluded_genres_names)}", content_type)
                results['genres'] = {
                    'passed': False, 'label': 'Genres',
                    'reason': f'Excluded: {", ".join(excluded_genres_names)}',
                }
                overall = False
            else:
                # Keep a failed include list visible in the preview.
                results.setdefault('genres', {'passed': True, 'label': 'Genres'})

        results['passed'] = overall
        return results

    async def _get_item_details(self, content_id, content_type):
        """
        Fetches runtime and IMDB ID for a movie or TV show from TMDb in a single call.

        For movies, uses the standard details endpoint which includes both 'runtime'
        and 'imdb_id'. For TV shows, the details endpoint provides 'episode_run_time'
        but not the IMDB ID — a separate '/external_ids' call is made to retrieve it.

        :param content_id: The TMDb ID of the content item.
        :param content_type: Either 'movie' or 'tv'.
        :return: dict with 'runtime' (int|None) and 'imdb_id' (str|None), or None when TMDb
            could not be read, so callers can tell missing data from a failed lookup.
        """
        append_keywords = '&append_to_response=keywords' if self.excluded_keyword_ids else ''
        url = f"{self.tmdb_api_url}/{content_type}/{content_id}?api_key={self.api_key}{append_keywords}"
        self.logger.debug("Fetching details for %s ID %s", content_type, content_id)
        try:
            async with self._tmdb_get(url) as response:
                if response.status not in HTTP_OK:
                    self.logger.warning("Failed to fetch details for %s ID %s: HTTP %d",
                                        content_type, content_id, response.status)
                    return None
                data = await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            # ValueError: a body that is not valid JSON. One bad response skips only this title.
            self.logger.warning("Error fetching details for %s ID %s: %s",
                                content_type, content_id, str(e).replace(self.api_key, "***"))
            return None
        if not isinstance(data, dict):
            self.logger.warning("Unexpected details response for %s ID %s", content_type, content_id)
            return None
        if content_type == 'movie':
            return {
                'runtime': data.get('runtime'),
                'imdb_id': data.get('imdb_id'),
                'belongs_to_collection': data.get('belongs_to_collection'),
                'keywords': (data.get('keywords') or {}).get('keywords') or [],
                'countries': self._item_countries(data),
            }
        run_times = data.get('episode_run_time', [])
        return {
            'runtime': run_times[0] if run_times else None,
            # TV details don't include imdb_id; fetched outside the block above so it takes its own slot
            'imdb_id': await self._get_tv_imdb_id(content_id),
            'keywords': (data.get('keywords') or {}).get('results') or [],
            'countries': self._item_countries(data),
        }

    def _get_excluded_keywords(self, details):
        """Return selected TMDb keywords present in a details response."""
        keywords = details.get('keywords', []) if details else []
        return [keyword for keyword in keywords if keyword.get('id') in self.excluded_keyword_ids]

    async def is_first_movie_in_collection(self, movie_id, details=None):
        """Return True for standalone movies or the earliest released collection entry.

        :return: True or False, or None when TMDb could not be read. Callers treat None as
            "not first" (fail closed), so a rate-limited lookup never lets a sequel through.
        """
        details = details or await self._get_item_details(movie_id, 'movie')
        if not details:
            return None
        collection = details.get('belongs_to_collection')
        if not collection:
            return True

        collection_id = collection.get('id')
        if collection_id not in self._collection_first_movie_ids:
            url = f"{self.tmdb_api_url}/collection/{collection_id}?api_key={self.api_key}"
            try:
                async with self._tmdb_get(url) as response:
                    if response.status not in HTTP_OK:
                        self.logger.warning("Failed to fetch collection %s: HTTP %d", collection_id, response.status)
                        return None
                    parts = (await response.json()).get('parts', [])
            except (aiohttp.ClientError, asyncio.TimeoutError):
                self.logger.warning("Error fetching collection %s", collection_id)
                return None

            released = [
                part for part in parts
                if part.get('id') is not None and part.get('release_date')
            ]
            if not released:
                return True
            self._collection_first_movie_ids[collection_id] = min(
                released, key=lambda part: part['release_date']
            )['id']

        return int(movie_id) == int(self._collection_first_movie_ids[collection_id])

    async def _get_tv_imdb_id(self, tv_id):
        """
        Fetches the IMDB ID for a TV show from TMDb's external_ids endpoint.

        :param tv_id: The TMDb ID of the TV show.
        :return: IMDB ID string (e.g. 'tt1234567') or None if not available.
        """
        url = f"{self.tmdb_api_url}/tv/{tv_id}/external_ids?api_key={self.api_key}"
        self.logger.debug("Fetching external IDs for TV ID %s", tv_id)
        try:
            async with self._tmdb_get(url) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    return data.get('imdb_id') if isinstance(data, dict) else None
                else:
                    self.logger.warning("Failed to fetch external IDs for TV ID %s: HTTP %d",
                                        tv_id, response.status)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as e:
            # ValueError: a body that is not valid JSON; the details already read stay usable.
            self.logger.warning("Error fetching external IDs for TV ID %s: %s", tv_id, str(e).replace(self.api_key, "***"))
        return None

    def _get_imdb_filter_result(self, imdb_data):
        """
        Returns a filter-result dict for the IMDB rating check (used in dry-run mode).

        :param imdb_data: Result from OmdbClient.get_rating(); may be None.
        :return: dict with 'passed' (bool|None), 'label', and optional 'value'/'reason'.
        """
        if imdb_data is None:
            if not self.include_no_ratings:
                return {'passed': False, 'label': 'IMDB', 'reason': 'No IMDB data available'}
            return {'passed': None, 'label': 'IMDB', 'reason': 'No data (allowed)'}

        imdb_rating = imdb_data.get('imdb_rating')
        imdb_votes = imdb_data.get('imdb_votes')
        raw_rating = imdb_data.get('imdb_rating_raw')

        if imdb_rating is None:
            if not self.include_no_ratings:
                reason = (
                    f"OMDb returned imdbRating={raw_rating}"
                    if raw_rating not in (None, '')
                    else "OMDb returned missing imdbRating"
                )
                return {'passed': False, 'label': 'IMDB', 'reason': reason}
            return {'passed': None, 'label': 'IMDB', 'reason': 'Missing IMDB rating (allowed)'}

        if imdb_rating is not None and imdb_rating < self.imdb_threshold / 10:
            return {
                'passed': False, 'label': 'IMDB',
                'value': imdb_rating,
                'reason': f'Below {self.imdb_threshold / 10:.1f}',
            }

        if imdb_votes is not None and imdb_votes < self.imdb_min_votes:
            return {
                'passed': False, 'label': 'IMDB Votes',
                'value': imdb_votes,
                'reason': f'Below {self.imdb_min_votes}',
            }

        return {'passed': True, 'label': 'IMDB', 'value': imdb_rating}

    def _apply_imdb_filter(self, imdb_data, item, content_type):
        """
        Checks IMDB rating and vote count against configured thresholds.

        Args:
            imdb_data (dict | None): Result from OmdbClient.get_rating(); may be None.
            item (dict): The TMDb recommendation item (used for logging).
            content_type (str): 'movie' or 'tv'.

        Returns:
            bool: True if the item passes IMDB filters, False if it should be excluded.
        """
        if imdb_data is None:
            if not self.include_no_ratings:
                self._log_exclusion_reason(item, "no IMDB rating data available", content_type)
                return False
            return True

        imdb_rating = imdb_data.get('imdb_rating')
        imdb_votes = imdb_data.get('imdb_votes')
        raw_rating = imdb_data.get('imdb_rating_raw')
        normalized_raw_rating = str(raw_rating).strip().upper() if raw_rating is not None else None
        rating_missing = imdb_rating is None or normalized_raw_rating in ('N/A', '')

        if rating_missing:
            if not self.include_no_ratings:

                title = item.get('title' if content_type == 'movie' else 'name', 'Unknown')
                tmdb_id = item.get('id', 'unknown')
                rating_label = normalized_raw_rating if normalized_raw_rating not in (None, '') else 'missing'
                media_label = 'movie' if content_type == 'movie' else 'tv show'

                self.logger.debug(
                    "Skipping %s %s (tmdb:%s) - OMDb returned imdbRating=%s and include_content_without_imdb_rating=false",
                    media_label,
                    title,
                    tmdb_id,
                    rating_label,
                )

                return False

        if imdb_rating is not None and imdb_rating < self.imdb_threshold / 10:
            self._log_exclusion_reason(
                item,
                f"IMDB rating {imdb_rating} below threshold of {self.imdb_threshold / 10:.1f}",
                content_type
            )
            return False

        if imdb_votes is not None and imdb_votes < self.imdb_min_votes:
            self._log_exclusion_reason(
                item,
                f"IMDB votes {imdb_votes} below minimum of {self.imdb_min_votes}",
                content_type
            )
            return False

        return True

    def _log_exclusion_reason(self, item, reason, content_type):
        """
        Logs the reason for excluding a content item.
        """
        title = item.get('title') or item.get('name')
        self.logger.info(f"Excluding {title} due to {reason}.")

    def _format_result(self, item, content_type):
        """
        Formats a content item for the final search result.
        """
        return {
            'id': item['id'],
            'title': item['title' if content_type == 'movie' else 'name'],
            'original_title': item.get('original_title' if content_type == 'movie' else 'original_name'),
            'rating': item.get('vote_average'),
            'votes': item.get('vote_count'),
            'release_date': item.get('release_date') if content_type == 'movie' else item.get('first_air_date'),
            'origin_country': item.get('origin_country', []),
            'original_language': item.get('original_language', ''),
            'poster_path': f"https://image.tmdb.org/t/p/w500{item.get('poster_path', 0)}" if item.get('poster_path') else None,
            'overview': item.get('overview'),
            'genre_ids': item.get('genre_ids', []),
            'genres': item.get('genres', []),
            'backdrop_path': f"https://image.tmdb.org/t/p/w1280/{item.get('backdrop_path', 0)}" if item.get('backdrop_path') else None
        }


    async def find_similar_movies(self, movie_id, dry_run=False):
        """
        Finds movies similar to the one with the given movie_id.

        :param dry_run: When True, returns all candidates with filter metadata attached.
        """
        self.logger.debug("Finding similar movies for movie ID %s (dry_run=%s)", movie_id, dry_run)
        return await self._fetch_recommendations(movie_id, 'movie', dry_run=dry_run)

    async def find_similar_tvshows(self, tvshow_id, dry_run=False):
        """
        Finds TV shows similar to the one with the given tvshow_id.

        :param dry_run: When True, returns all candidates with filter metadata attached.
        """
        self.logger.debug("Finding similar TV shows for TV show ID %s (dry_run=%s)", tvshow_id, dry_run)
        return await self._fetch_recommendations(tvshow_id, 'tv', dry_run=dry_run)

    async def find_tmdb_id_from_tvdb(self, tvdb_id):
        """
        Finds the TMDb ID for a TV show using its TVDb ID asynchronously.
        :param tvdb_id: The TVDb ID to convert to TMDb ID.
        :return: The TMDb ID corresponding to the provided TVDb ID, or None if not found.
        """
        url = f"{self.tmdb_api_url}/find/{tvdb_id}?api_key={self.api_key}&external_source=tvdb_id"
        self.logger.debug("Finding TMDb ID for TVDb ID %s", tvdb_id)
        try:
            async with self._tmdb_get(url) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    if 'tv_results' in data and data['tv_results']:
                        self.logger.debug("Found TMDb ID %s for TVDb ID %s", data['tv_results'][0]['id'], tvdb_id)
                        return data['tv_results'][0]['id']
                    self.logger.warning("No results found on TMDb for TVDb ID: %s", tvdb_id)
                else:
                    self.logger.error("Error converting TVDb ID to TMDb ID: %d", response.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error("An error occurred while converting TVDb ID: %s", str(e).replace(self.api_key, "***"))

        return None
    
    async def get_watch_providers(self, content_id, content_type):
        """
        Retrieves the streaming providers for a specific movie or TV show.

        By default only subscription-based (flatrate) providers are checked.
        When include_tvod=True, rent and buy availability types are also checked.

        :param content_id: The TMDb ID of the movie or TV show.
        :param content_type: The type of content ('movie' or 'tv').
        :return: A tuple (is_excluded, provider_name), where:
                 - is_excluded: True if the content is in an excluded streaming service, False otherwise.
                 - provider_name: The name of the excluded streaming provider, or None if not excluded.
        """
        # Check if region_provider and excluded_streaming_services are set
        if not self.region_provider or not self.excluded_streaming_services:
            self.logger.debug("Skipping watch providers check: region_provider or excluded_streaming_services not set.")
            return False, None

        url = f"{self.tmdb_api_url}/{content_type}/{content_id}/watch/providers?api_key={self.api_key}"
        self.logger.debug("Fetching watch providers for %s with ID %s", content_type, content_id)

        # Build a set of excluded provider IDs once for O(1) lookups
        excluded_ids = {str(e['provider_id']) for e in self.excluded_streaming_services}

        try:
            async with self._tmdb_get(url) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    if "results" in data and self.region_provider in data["results"]:
                        region_data = data["results"][self.region_provider]

                        if self.logger.isEnabledFor(10):  # DEBUG level
                            self.logger.debug(
                                "watch_providers | content=%s/%s region=%s excluded_ids=%s raw=%s",
                                content_type, content_id, self.region_provider,
                                excluded_ids, region_data,
                            )

                        # Build the list of availability types to check.
                        # Always include subscription (flatrate); optionally include
                        # pay-per-view types (rent/buy) when include_tvod is enabled.
                        availability_types = ["flatrate"]
                        if self.include_tvod:
                            availability_types.extend(["rent", "buy"])

                        for availability_type in availability_types:
                            for provider in region_data.get(availability_type, []):
                                if str(provider['provider_id']) in excluded_ids:
                                    self.logger.debug(
                                        "Content ID %s excluded via '%s': provider=%s (id=%s)",
                                        content_id, availability_type,
                                        provider['provider_name'], provider['provider_id'],
                                    )
                                    return True, provider['provider_name']

                        self.logger.debug(
                            "Content ID %s not matched in any availability type for region %s. "
                            "Checked types: %s. Counts — flatrate:%d rent:%d buy:%d",
                            content_id, self.region_provider,
                            availability_types,
                            len(region_data.get('flatrate', [])),
                            len(region_data.get('rent', [])),
                            len(region_data.get('buy', [])),
                        )
                    else:
                        self.logger.debug("No watch providers found for content ID %s in region %s.", content_id, self.region_provider)
                        return False, None
                else:
                    self.logger.error("Failed to retrieve watch providers for content ID %s: %d", content_id, response.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error("An error occurred while fetching watch providers: %s", str(e).replace(self.api_key, "***"))

        return False, None

    async def search_movie(self, title, year=None):
        """
        Search for a movie by title and optionally release year.
        :param title: Movie title.
        :param year: Release year (optional).
        :return: List of formatted search results or empty list.
        """
        import urllib.parse
        encoded_title = urllib.parse.quote(str(title))
        url = f"{self.tmdb_api_url}/search/movie?api_key={self.api_key}&query={encoded_title}"
        if year:
            url += f"&year={year}"
            
        self.logger.debug("Searching TMDb for movie: %s (Year: %s)", title, year)
        return await self._execute_search(url, 'movie')

    async def search_tv(self, title, year=None):
        """
        Search for a TV show by name and optionally first air year.
        :param title: TV show name.
        :param year: First air year (optional).
        :return: List of formatted search results or empty list.
        """
        import urllib.parse
        encoded_title = urllib.parse.quote(str(title))
        url = f"{self.tmdb_api_url}/search/tv?api_key={self.api_key}&query={encoded_title}"
        if year:
            url += f"&first_air_date_year={year}"
            
        self.logger.debug("Searching TMDb for TV show: %s (Year: %s)", title, year)
        return await self._execute_search(url, 'tv')

    async def _execute_search(self, url, content_type):
        """Helper to execute search and format results."""
        try:
            async with self._tmdb_get(url) as response:
                if response.status in HTTP_OK:
                    data = await response.json()
                    results = []
                    for item in data.get('results', []):
                        # Ensure we don't crash if format_result fails on missing keys
                        try:
                            results.append(self._format_result(item, content_type))
                        except Exception as e:
                            self.logger.warning("Failed to format search result: %s", str(e))
                    return results
                else:
                    self.logger.error("Error searching TMDb: %d", response.status)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.logger.error("An error occurred while searching TMDb: %s", str(e).replace(self.api_key, "***"))
        return []

