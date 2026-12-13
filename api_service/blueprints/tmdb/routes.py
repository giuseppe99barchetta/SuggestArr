import asyncio
from collections import OrderedDict
import json
import threading
import time
from flask import Blueprint, g, request, jsonify
import aiohttp
from api_service.auth.middleware import require_role
from api_service.config.config import load_env_vars
from api_service.config.logger_manager import LoggerManager
from api_service.db.database_manager import DatabaseManager
from api_service.services.tmdb.localization import display_language
from api_service.utils.tmdb_trailers import youtube_trailer_url

tmdb_bp = Blueprint('tmdb', __name__)
logger = LoggerManager.get_logger("TMDBRoute")

TMDB_BASE_URL = "https://api.themoviedb.org/3"

# ── In-memory cache ───────────────────────────────────────────────────────────
_cache: OrderedDict = OrderedDict()
_cache_size = 0
_cache_lock = threading.Lock()


def _cache_settings() -> tuple[bool, int, int]:
    config = load_env_vars()
    enabled = config.get('ENABLE_API_CACHING', True) is not False
    ttl = max(1, int(config.get('CACHE_TTL', 24))) * 3600
    max_size = max(1, int(config.get('MAX_CACHE_SIZE', 100))) * 1024 * 1024
    return enabled, ttl, max_size


def _cache_get(key: str):
    """Return cached value if it exists and has not expired, else None."""
    global _cache_size
    enabled, ttl, _ = _cache_settings()
    with _cache_lock:
        if not enabled:
            _cache.clear()
            _cache_size = 0
            return None
        entry = _cache.get(key)
        if not entry:
            return None
        if time.time() - entry[1] >= ttl:
            _cache_size -= entry[2]
            del _cache[key]
            return None
        _cache.move_to_end(key)
        return entry[0]


def _cache_set(key: str, data) -> None:
    """Store data in the cache together with the current timestamp."""
    global _cache_size
    enabled, _, max_size = _cache_settings()
    if not enabled:
        return
    size = len(json.dumps(data, separators=(',', ':')).encode('utf-8'))
    if size > max_size:
        return
    with _cache_lock:
        previous = _cache.pop(key, None)
        if previous:
            _cache_size -= previous[2]
        while _cache and _cache_size + size > max_size:
            _, evicted = _cache.popitem(last=False)
            _cache_size -= evicted[2]
        _cache[key] = (data, time.time(), size)
        _cache_size += size


def clear_cache() -> int:
    """Clear cached TMDb responses and return the number removed."""
    global _cache_size
    with _cache_lock:
        count = len(_cache)
        _cache.clear()
        _cache_size = 0
        return count


# ── Helpers ───────────────────────────────────────────────────────────────────

def _get_api_key() -> str | None:
    """
    Load the TMDB API key from the integrations table.

    Returns:
        The api_key string, or None if TMDB is not configured.
    """
    integration = DatabaseManager().get_integration('tmdb')
    if not integration:
        return None
    return integration.get('api_key') or None


def _not_configured():
    """Standard 400 response when TMDB is not yet configured."""
    return jsonify({'message': 'TMDB is not configured', 'status': 'error'}), 400


async def _fetch_tmdb(path: str, api_key: str, params: dict | None = None):
    """
    Perform a GET request against the TMDB API.

    Args:
        path:    TMDB API path (e.g. '/movie/popular').
        api_key: TMDB API key to include as a query parameter.
        params:  Additional query parameters (without api_key).

    Returns:
        Tuple (data, http_status). data is None on non-200 responses.
    """
    qs = {'api_key': api_key}
    if params:
        qs.update(params)

    url = f"{TMDB_BASE_URL}{path}"
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, params=qs) as resp:
            if resp.status == 200:
                return await resp.json(), 200
            return None, resp.status


def _run(coro):
    """Run an async coroutine synchronously via the shared event-loop helper."""
    from api_service.blueprints.jobs.routes import run_async
    return run_async(coro)


# ── Routes ────────────────────────────────────────────────────────────────────

@tmdb_bp.route('/cache/clear', methods=['POST'])
@require_role('admin')
def clear_tmdb_cache():
    count = clear_cache()
    return jsonify({
        'status': 'success',
        'message': f'Cache cleared ({count} entries removed)',
    }), 200


@tmdb_bp.route('/test', methods=['POST'])
def test_tmdb_connection():
    """
    Test a TMDB API key provided in the request body (key not yet saved to DB).

    The key is sent in the POST body, never in the URL, and is not logged.
    The backend calls TMDB on behalf of the client — the key is not exposed
    to the browser.

    Request body:
        { "api_key": "<key>" }

    Returns:
        200 with { status: 'success', message, data } on success.
        400 with { status: 'error', message } on failure.
    """
    try:
        data = request.json
        if not data or 'api_key' not in data:
            return jsonify({'message': 'TMDB API key is required', 'status': 'error'}), 400

        api_key = data['api_key']

        async def _test():
            try:
                timeout = aiohttp.ClientTimeout(total=10)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(
                        f"{TMDB_BASE_URL}/movie/popular",
                        params={'api_key': api_key, 'page': 1},
                    ) as resp:
                        if resp.status == 200:
                            body = await resp.json()
                            return {
                                'status': 'success',
                                'message': 'TMDB API connection successful!',
                                'data': {
                                    'total_results': body.get('total_results', 0),
                                    'total_pages':   body.get('total_pages', 0),
                                },
                            }
                        if resp.status == 401:
                            return {'status': 'error', 'message': 'Invalid TMDB API key'}
                        return {'status': 'error', 'message': f'TMDB API returned status {resp.status}'}
            except asyncio.TimeoutError:
                return {'status': 'error', 'message': 'Connection to TMDB API timed out'}
            except aiohttp.ClientError as exc:
                logger.error("TMDB connection error: %s", exc)
                return {'status': 'error', 'message': 'Failed to connect to TMDB API'}
            except Exception as exc:
                logger.error("TMDB unexpected error: %s", exc, exc_info=True)
                return {'status': 'error', 'message': 'An unexpected error occurred'}

        result = _run(_test())
        return (jsonify(result), 200) if result['status'] == 'success' else (jsonify(result), 400)

    except Exception as exc:
        logger.error("Error testing TMDB connection: %s", exc, exc_info=True)
        return jsonify({'message': 'Error testing TMDB connection', 'status': 'error'}), 500


@tmdb_bp.route('/popular', methods=['GET'])
def get_popular_movies():
    """
    Proxy GET /movie/popular from TMDB.

    Loads the API key from the database — it is never sent to the client.
    Results are cached for the configured TTL per (page, include_adult) combination.

    Query params:
        page          (int, default 1)
        include_adult (str, default 'false')

    Returns:
        200 with { status, results: [{id, title, backdrop_path}], page, total_pages }
        400 if TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    page          = request.args.get('page', 1, type=int)
    include_adult = request.args.get('include_adult', 'false')
    cache_key     = f'popular:{page}:{include_adult}'

    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        data, status = _run(
            _fetch_tmdb('/movie/popular', api_key, {'page': page, 'include_adult': include_adult})
        )
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        # Only pass fields the frontend needs; never include the api_key.
        safe_results = [
            {
                'id':            m.get('id'),
                'title':         m.get('title'),
                'backdrop_path': m.get('backdrop_path'),
            }
            for m in data.get('results', [])
            if m.get('backdrop_path')
        ]
        payload = {
            'status':      'success',
            'results':     safe_results,
            'page':        data.get('page', page),
            'total_pages': data.get('total_pages', 1),
        }
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching popular movies: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching popular movies', 'status': 'error'}), 500


@tmdb_bp.route('/genres/movie', methods=['GET'])
def get_movie_genres():
    """
    Proxy GET /genre/movie/list from TMDB.

    API key is loaded from the database. Cached for the configured TTL.

    Returns:
        200 with { status, genres: [...] }
        400 if TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    cache_key = 'genres:movie'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        data, status = _run(_fetch_tmdb('/genre/movie/list', api_key, {'language': 'en-US'}))
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        payload = {'status': 'success', 'genres': data.get('genres', [])}
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching movie genres: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching movie genres', 'status': 'error'}), 500


@tmdb_bp.route('/genres/tv', methods=['GET'])
def get_tv_genres():
    """
    Proxy GET /genre/tv/list from TMDB.

    API key is loaded from the database. Cached for the configured TTL.

    Returns:
        200 with { status, genres: [...] }
        400 if TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    cache_key = 'genres:tv'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        data, status = _run(_fetch_tmdb('/genre/tv/list', api_key, {'language': 'en-US'}))
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        payload = {'status': 'success', 'genres': data.get('genres', [])}
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching TV genres: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching TV genres', 'status': 'error'}), 500


@tmdb_bp.route('/languages', methods=['GET'])
def get_languages():
    """
    Proxy GET /configuration/languages from TMDB.

    API key is loaded from the database. Cached for the configured TTL.

    Returns:
        200 with { status, languages: [...] }
        400 if TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    cache_key = 'languages'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        data, status = _run(_fetch_tmdb('/configuration/languages', api_key))
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        # TMDB returns a raw array for this endpoint
        payload = {'status': 'success', 'languages': data if isinstance(data, list) else []}
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching languages: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching languages', 'status': 'error'}), 500


@tmdb_bp.route('/providers/regions', methods=['GET'])
def get_provider_regions():
    """
    Proxy GET /watch/providers/regions from TMDB.

    API key is loaded from the database. Cached for the configured TTL.

    Returns:
        200 with { status, results: [...] }
        400 if TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    cache_key = 'providers:regions'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        data, status = _run(_fetch_tmdb('/watch/providers/regions', api_key))
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        payload = {'status': 'success', 'results': data.get('results', [])}
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching provider regions: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching provider regions', 'status': 'error'}), 500


@tmdb_bp.route('/providers/movie', methods=['GET'])
def get_movie_providers():
    """
    Proxy GET /watch/providers/movie from TMDB filtered by region.

    API key is loaded from the database. Cached for the configured TTL per region.

    Query params:
        watch_region (str, required) — ISO 3166-1 region code (e.g. 'US').

    Returns:
        200 with { status, results: [...] }
        400 if watch_region is missing or TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    watch_region = request.args.get('watch_region')
    if not watch_region:
        return jsonify({'message': 'watch_region is required', 'status': 'error'}), 400

    cache_key = f'providers:movie:{watch_region}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        data, status = _run(
            _fetch_tmdb('/watch/providers/movie', api_key, {'watch_region': watch_region})
        )
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        payload = {'status': 'success', 'results': data.get('results', [])}
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching movie providers: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching movie providers', 'status': 'error'}), 500


@tmdb_bp.route('/trailer/<media_type>/<int:tmdb_id>', methods=['GET'])
def get_trailer(media_type, tmdb_id):
    """
    Find the YouTube trailer of a movie or TV show, in the reader's language
    when TMDb lists one.

    API key is loaded from the database. Cached for the configured TTL per
    (media_type, tmdb_id, language).

    Path params:
        media_type (str) — 'movie' or 'tv'.
        tmdb_id    (int) — TMDb id of the title.

    Returns:
        200 with { status, url } — url is None when the title has no trailer.
        400 if media_type is invalid or TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    if media_type not in ('movie', 'tv'):
        return jsonify({'message': "media_type must be 'movie' or 'tv'", 'status': 'error'}), 400

    db = DatabaseManager()
    try:
        own = db.get_user_language(int(g.current_user['id']))
    except Exception:
        own = None
    language = display_language(own, load_env_vars())

    cache_key = f'trailer:{media_type}:{tmdb_id}:{language}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        spoken = language.split('-')[0]
        video_languages = ','.join(dict.fromkeys([spoken, 'en', 'null']))
        data, status = _run(_fetch_tmdb(
            f'/{media_type}/{tmdb_id}/videos', api_key,
            {'language': language, 'include_video_language': video_languages},
        ))
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        payload = {'status': 'success', 'url': youtube_trailer_url(data.get('results'), language)}
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching trailer: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching trailer', 'status': 'error'}), 500


def _resolve_user_language_and_region(env: dict) -> tuple[str, str]:
    """
    Resolve the reader's TMDb display language and ISO 3166-1 watch region.

    Args:
        env: Loaded environment configuration dictionary.

    Returns:
        Tuple ``(language, region)`` where ``region`` is an uppercase
        two-letter country code or an empty string if none is configured.
    """
    db = DatabaseManager()
    try:
        own = db.get_user_language(int(g.current_user['id']))
    except Exception:
        own = None
    language = display_language(own, env)
    region = (env.get('FILTER_REGION_PROVIDER') or (language.split('-')[1] if '-' in language else '')).upper()
    return language, region


def _configured_provider_ids(env: dict) -> list[int]:
    """
    Extract configured streaming provider IDs from ``FILTER_STREAMING_SERVICES``.

    Args:
        env: Loaded environment configuration dictionary.

    Returns:
        Deduplicated list of integer TMDb provider IDs.
    """
    raw = env.get('FILTER_STREAMING_SERVICES') or []
    ids: list[int] = []
    for entry in raw:
        val = entry.get('provider_id') if isinstance(entry, dict) else entry
        try:
            pid = int(val)
        except (TypeError, ValueError):
            continue
        if pid not in ids:
            ids.append(pid)
    return ids


def _extract_flatrate_providers(regional_data: dict) -> list[dict]:
    """
    Extract flatrate (subscription) providers from a single regional TMDb block.

    Args:
        regional_data: Regional dict from TMDb ``watch/providers`` results.

    Returns:
        List of dicts containing ``id``, ``name``, and ``logo_path``.
    """
    return [
        {
            'id': provider.get('provider_id'),
            'name': provider.get('provider_name'),
            'logo_path': provider.get('logo_path'),
        }
        for provider in (regional_data or {}).get('flatrate') or []
        if provider.get('provider_name')
    ]


def summarize_title_details(data, language, region):
    """
    Reduce a TMDb details response (with videos, credits and watch providers
    appended) to what the details modal shows.

    Args:
        data: TMDb '/{media_type}/{id}' response with append_to_response.
        language: TMDb language code of the reader, used to pick the trailer.
        region: ISO 3166-1 country code whose streaming providers are listed.

    Returns:
        Dict with trailer_url, genres, runtime (minutes or None), cast (up to six
        {name, character, profile_path}) and providers (subscription services, {name, logo_path}).
    """
    runtime = data.get('runtime') or next(iter(data.get('episode_run_time') or []), None)
    cast = [
        {'name': person.get('name'), 'character': person.get('character') or None,
         'profile_path': person.get('profile_path') or None}
        for person in ((data.get('credits') or {}).get('cast') or [])[:6]
        if person.get('name')
    ]
    regional = ((data.get('watch/providers') or {}).get('results') or {}).get(region) or {}
    providers = [
        {'name': provider['name'], 'logo_path': provider['logo_path']}
        for provider in _extract_flatrate_providers(regional)
    ]
    return {
        'trailer_url': youtube_trailer_url((data.get('videos') or {}).get('results'), language),
        'genres': [genre['name'] for genre in data.get('genres') or [] if genre.get('name')],
        'runtime': runtime,
        'cast': cast,
        'providers': providers,
    }


@tmdb_bp.route('/details/<media_type>/<int:tmdb_id>', methods=['GET'])
def get_title_details(media_type, tmdb_id):
    """
    Trailer, genres, runtime, main cast and streaming services of one title,
    fetched in a single TMDb call for the details modal.

    Providers are listed for the configured FILTER_REGION_PROVIDER, falling
    back to the country of the reader's language. Cached for the configured
    TTL per (media_type, tmdb_id, language, region).

    Path params:
        media_type (str) — 'movie' or 'tv'.
        tmdb_id    (int) — TMDb id of the title.

    Returns:
        200 with { status, trailer_url, genres, runtime, cast, providers, region }.
        400 if media_type is invalid or TMDB is not configured.
        502 if TMDB upstream returns an error.
    """
    if media_type not in ('movie', 'tv'):
        return jsonify({'message': "media_type must be 'movie' or 'tv'", 'status': 'error'}), 400

    env = load_env_vars()
    language, region = _resolve_user_language_and_region(env)

    cache_key = f'details:{media_type}:{tmdb_id}:{language}:{region}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    api_key = _get_api_key()
    if not api_key:
        return _not_configured()

    try:
        spoken = language.split('-')[0]
        data, status = _run(_fetch_tmdb(f'/{media_type}/{tmdb_id}', api_key, {
            'language': language,
            'append_to_response': 'videos,credits,watch/providers',
            'include_video_language': ','.join(dict.fromkeys([spoken, 'en', 'null'])),
        }))
        if status != 200:
            return jsonify({'message': f'TMDB returned {status}', 'status': 'error'}), 502

        payload = {'status': 'success', 'region': region or None, **summarize_title_details(data, language, region)}
        _cache_set(cache_key, payload)
        return jsonify(payload), 200

    except Exception as exc:
        logger.error("Error fetching title details: %s", exc, exc_info=True)
        return jsonify({'message': 'Error fetching title details', 'status': 'error'}), 500


async def _fetch_flatrate_providers_for_item(
    media_type: str,
    tmdb_id: int,
    api_key: str,
    region: str,
    semaphore: asyncio.Semaphore,
) -> tuple[str, list[dict], bool]:
    """
    Fetch regional flatrate providers for a single title with bounded concurrency.

    Args:
        media_type: ``'movie'`` or ``'tv'``.
        tmdb_id: TMDb numeric identifier.
        api_key: TMDb API key.
        region: Uppercase ISO 3166-1 country code.
        semaphore: Concurrency limiter shared across the batch.

    Returns:
        Tuple ``(item_key, providers, should_cache)``.
    """
    key = f'{media_type}:{tmdb_id}'
    async with semaphore:
        try:
            data, status = await _fetch_tmdb(f'/{media_type}/{tmdb_id}/watch/providers', api_key, {})
        except Exception as exc:
            logger.debug("Failed to fetch watch providers for %s: %s", key, exc)
            return key, [], False

    if status != 200 or not isinstance(data, dict):
        return key, [], False

    regional = ((data.get('results') or {}).get(region) or {})
    return key, _extract_flatrate_providers(regional), True


@tmdb_bp.route('/watch-providers/batch', methods=['POST'])
def get_watch_providers_batch():
    """
    Fetch regional flatrate streaming providers for up to 50 titles in one call.

    Request body:
        ``{ "items": [ { "media_type": "movie" | "tv", "tmdb_id": int }, ... ] }``

    Returns:
        200 with ``{ status, region, configured_provider_ids, providers }`` where
        ``providers`` maps ``"<media_type>:<tmdb_id>"`` to a list of
        ``{ id, name, logo_path }`` and ``configured_provider_ids`` reflects the
        global ``FILTER_STREAMING_SERVICES`` setting (not per-job overrides).
        400 if ``items`` is not a list or exceeds 50 entries.
    """
    payload = request.get_json(silent=True) or {}
    raw_items = payload.get('items')
    if not isinstance(raw_items, list):
        return jsonify({'message': 'items must be a list', 'status': 'error'}), 400
    if len(raw_items) > 50:
        return jsonify({'message': 'items cannot exceed 50 entries', 'status': 'error'}), 400

    unique_items: list[tuple[str, int]] = []
    seen_keys: set[str] = set()
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        media_type = entry.get('media_type')
        if media_type not in ('movie', 'tv'):
            continue
        try:
            tmdb_id = int(entry.get('tmdb_id'))
        except (TypeError, ValueError):
            continue
        if tmdb_id <= 0:
            continue
        key = f'{media_type}:{tmdb_id}'
        if key not in seen_keys:
            seen_keys.add(key)
            unique_items.append((media_type, tmdb_id))

    env = load_env_vars()
    _, region = _resolve_user_language_and_region(env)
    configured_ids = _configured_provider_ids(env)
    api_key = _get_api_key()

    if not region or not api_key or not unique_items:
        return jsonify({
            'status': 'success',
            'region': region or None,
            'configured_provider_ids': configured_ids,
            'providers': {},
        }), 200

    results: dict[str, list[dict]] = {}
    uncached: list[tuple[str, int]] = []
    for media_type, tmdb_id in unique_items:
        key = f'{media_type}:{tmdb_id}'
        cached = _cache_get(f'providers:{key}:{region}')
        if cached is not None:
            results[key] = cached
        else:
            uncached.append((media_type, tmdb_id))

    if uncached:
        async def _fetch_all():
            """Fetch uncached watch-provider entries concurrently."""
            semaphore = asyncio.Semaphore(5)
            return await asyncio.gather(*[
                _fetch_flatrate_providers_for_item(media_type, tmdb_id, api_key, region, semaphore)
                for media_type, tmdb_id in uncached
            ])

        for key, providers, should_cache in _run(_fetch_all()):
            if should_cache:
                results[key] = providers
                _cache_set(f'providers:{key}:{region}', providers)

    return jsonify({
        'status': 'success',
        'region': region,
        'configured_provider_ids': configured_ids,
        'providers': results,
    }), 200
