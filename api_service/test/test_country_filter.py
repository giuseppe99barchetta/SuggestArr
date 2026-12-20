"""Country-of-origin job filters (issue #602).

Covers the include/exclude rule, the deferred lookup for items that carry no country (movie
recommendations and search results), the TMDb recommendation, AI, Trakt/list import and discover
paths, the countries endpoint and the job route validation.
"""

import json
import logging
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api_service.jobs.list_import_automation import ListImportAutomation
from api_service.jobs.trakt_recommendations_automation import TraktRecommendationsAutomation
from api_service.services.filter_normalization import normalize_country_codes, validate_country_codes
from api_service.services.tmdb.tmdb_client import TMDbClient
from api_service.services.tmdb.tmdb_discover import TMDbDiscover
from api_service.test.test_trakt_client import FakeResponse, FakeSession

API_KEY = 'fake_tmdb_key'

# Shapes as TMDb returns them (verified against the live API): movie recommendations carry no
# origin_country, TV ones do.
MOVIE_ITEM = {'id': 27205, 'title': 'Inception', 'vote_average': 8.4, 'vote_count': 30000,
              'release_date': '2010-07-15', 'original_language': 'en', 'genre_ids': [28]}
TV_ITEM = {'id': 1399, 'name': 'Game of Thrones', 'vote_average': 8.5, 'vote_count': 20000,
           'first_air_date': '2011-04-17', 'original_language': 'en', 'genre_ids': [18],
           'origin_country': ['US']}


def make_client(include=None, exclude=None, **kwargs):
    """A TMDbClient with no other filter, so only the country decides."""
    return TMDbClient(API_KEY, 5, 0, 0, True, 0, [], [], None, [],
                      filter_countries_include=include, filter_countries_exclude=exclude, **kwargs)


def details_with(countries):
    """What ``_get_item_details`` returns for a title from these countries."""
    return {'runtime': 120, 'imdb_id': None, 'keywords': [], 'countries': countries}


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def test_stored_shapes_are_normalised():
    assert normalize_country_codes('gb, ie') == ['GB', 'IE']
    assert normalize_country_codes([{'iso_3166_1': 'us'}, 'US', 'usa', 3, None]) == ['US']
    assert normalize_country_codes(None) == []


def test_client_values_are_validated_strictly():
    assert validate_country_codes(None, 'f') == []
    assert validate_country_codes(['gb', 'GB', 'ie'], 'f') == ['GB', 'IE']
    for bad in (['USA'], [3], 'GB', {'GB': 1}, ['G1'], ['ÉÉ'], [' GB '], ['ıe']):
        with pytest.raises(ValueError):
            validate_country_codes(bad, 'f')


# ---------------------------------------------------------------------------
# The rule
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('include,exclude,countries,passed', [
    (['GB'], None, ['US', 'GB'], True),      # Inception: any included country is enough
    (None, ['US'], ['US', 'GB'], False),     # ... and any excluded one drops it
    (['GB', 'IE'], None, ['US'], False),
    (None, ['US'], ['GB'], True),
    (['GB'], ['US'], ['GB'], True),
    (['GB'], None, [], False),               # no country: include fails
    (None, ['US'], [], True),                # no country: exclude passes
])
def test_country_rule(include, exclude, countries, passed):
    result = make_client(include, exclude)._country_result(countries)
    assert result['passed'] is passed
    assert result['label'] == 'Country'
    assert passed or result['reason']


def test_production_countries_are_the_fallback_for_an_empty_origin():
    data = {'origin_country': [], 'production_countries': [{'iso_3166_1': 'GB', 'name': 'UK'}]}
    assert TMDbClient._item_countries(data) == ['GB']
    assert TMDbClient._item_countries({'origin_country': ['US'], 'production_countries': [
        {'iso_3166_1': 'GB'}]}) == ['US']


def test_partial_items_are_not_judged_without_complete_details():
    client = make_client(exclude=['US'])
    # A formatted movie result always carries origin_country: [] ("unknown", not "none").
    formatted = client._format_result(MOVIE_ITEM, 'movie')
    assert formatted['origin_country'] == []
    assert 'country' not in client._apply_filters(formatted, 'movie')
    assert client.needs_country_details(formatted)
    # A complete details response without countries is judged as "no country".
    include = make_client(include=['GB'])
    assert include._apply_filters({**MOVIE_ITEM}, 'movie', complete_details=True)['passed'] is False


def test_no_country_filter_means_no_lookup_and_no_entry():
    client = make_client()
    assert not client.needs_country_details(MOVIE_ITEM)
    assert 'country' not in client._apply_filters(TV_ITEM, 'tv')


# ---------------------------------------------------------------------------
# TMDb recommendation jobs
# ---------------------------------------------------------------------------

async def _recommend(client, item, media_type, details=None, dry_run=False):
    with patch.object(client, '_fetch_page_data', AsyncMock(return_value={'results': [deepcopy(item)]})), \
         patch.object(client, '_get_item_details', AsyncMock(return_value=details)) as get_details:
        results = await client._fetch_recommendations(1, media_type, dry_run=dry_run)
    return results, get_details


@pytest.mark.asyncio
async def test_movie_country_comes_from_details():
    results, get_details = await _recommend(make_client(exclude=['US']), MOVIE_ITEM, 'movie',
                                            details_with(['US', 'GB']))
    assert results == [] and get_details.await_count == 1
    results, _ = await _recommend(make_client(include=['GB']), MOVIE_ITEM, 'movie', details_with(['US', 'GB']))
    assert [r['id'] for r in results] == [MOVIE_ITEM['id']]


@pytest.mark.asyncio
async def test_tv_country_comes_from_the_item_without_a_details_call():
    results, get_details = await _recommend(make_client(exclude=['US']), TV_ITEM, 'tv')
    assert results == []
    get_details.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_lookup_is_skipped_and_shown_in_dry_run():
    results, _ = await _recommend(make_client(include=['GB']), MOVIE_ITEM, 'movie', None)
    assert results == []
    [result], _ = await _recommend(make_client(include=['GB']), MOVIE_ITEM, 'movie', None, dry_run=True)
    assert result['filter_results']['passed'] is False
    assert result['filter_results']['country'] == {'passed': False, 'label': 'Country',
                                                   'reason': 'TMDb details unavailable'}


@pytest.mark.asyncio
async def test_dry_run_shows_the_country_result():
    [result], _ = await _recommend(make_client(exclude=['US']), MOVIE_ITEM, 'movie', details_with(['US']),
                                   dry_run=True)
    country = result['filter_results']['country']
    assert country['passed'] is False and country['value'] == 'US' and 'US' in country['reason']
    assert result['filter_results']['passed'] is False


@pytest.mark.asyncio
async def test_other_detail_filters_do_not_add_or_overwrite_a_country_entry():
    # Runtime-only job: a details call happens but no Country entry appears.
    [result], _ = await _recommend(make_client(filter_min_runtime=60), MOVIE_ITEM, 'movie',
                                   details_with(['US']), dry_run=True)
    assert 'country' not in result['filter_results']
    # TV item judged from its own origin keeps that result after a runtime details call.
    [result], _ = await _recommend(make_client(include=['US'], filter_min_runtime=60), TV_ITEM, 'tv',
                                   details_with(['GB']), dry_run=True)
    assert result['filter_results']['country']['passed'] is True
    assert result['filter_results']['country']['value'] == 'US'


@pytest.mark.asyncio
async def test_tv_with_empty_origin_survives_a_broken_external_ids_body():
    # Country resolved from the details; a malformed /external_ids body must not abort the batch.
    client = make_client(include=['GB'])
    broken = FakeResponse(200)
    broken.json = AsyncMock(side_effect=json.JSONDecodeError('bad', '', 0))
    item = {**TV_ITEM, 'origin_country': []}
    session = FakeSession([FakeResponse(200, {'episode_run_time': [50], 'origin_country': ['GB']}), broken])
    with patch.object(client, '_fetch_page_data', AsyncMock(return_value={'results': [item]})), \
         patch.object(client, '_get_session', AsyncMock(return_value=session)):
        results = await client._fetch_recommendations(1, 'tv')
    assert [r['id'] for r in results] == [TV_ITEM['id']]
    assert len(session.calls) == 2


@pytest.mark.asyncio
async def test_discover_lookup_errors_never_log_the_request_url(caplog):
    import aiohttp
    caplog.set_level(logging.DEBUG)
    url = f'https://api.themoviedb.org/3/movie/1?api_key={API_KEY}'
    error = aiohttp.ContentTypeError(MagicMock(real_url=url), (), message=f'unexpected mimetype for {url}')
    broken = FakeResponse(200)
    broken.json = AsyncMock(side_effect=error)
    ids, _ = await _discover('movie', [MOVIE_ITEM], {'without_origin_country': ['US']}, [broken])
    assert ids == []
    assert 'api.themoviedb.org' not in caplog.text and API_KEY not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize('body', [json.JSONDecodeError('bad', '', 0), ['not', 'an', 'object']])
async def test_a_malformed_details_body_skips_only_that_title(body):
    client = make_client(include=['GB'])
    bad = FakeResponse(200)
    bad.json = AsyncMock(side_effect=body) if isinstance(body, Exception) else AsyncMock(return_value=body)
    good = FakeResponse(200, {'runtime': 100, 'origin_country': ['GB']})
    second = {**MOVIE_ITEM, 'id': 2, 'title': 'Paddington'}
    with patch.object(client, '_fetch_page_data', AsyncMock(return_value={'results': [dict(MOVIE_ITEM), second]})), \
         patch.object(client, '_get_session', AsyncMock(return_value=FakeSession([bad, good]))):
        results = await client._fetch_recommendations(1, 'movie', dry_run=True)
    by_id = {r['id']: r['filter_results'] for r in results}
    assert by_id[MOVIE_ITEM['id']]['country']['reason'] == 'TMDb details unavailable'
    assert by_id[2]['country']['passed'] is True


# ---------------------------------------------------------------------------
# AI recommendation jobs
# ---------------------------------------------------------------------------

@pytest.fixture
def llm_logger(caplog):
    logger = logging.getLogger('test.country.llm')
    caplog.set_level(logging.INFO, logger='test.country.llm')
    return logger


async def _llm_run(client, logger, details):
    from api_service.test.test_media_handler_integration import FakeSeerClient, RecordingHandler
    handler = RecordingHandler(FakeSeerClient(), client, logger)
    handler._resolve_llm_source = AsyncMock(return_value=None)
    llm = AsyncMock(return_value=[{'title': 'Inception', 'year': 2010, 'source_title': 'Tenet'}])
    with patch('api_service.handler.base_handler.get_recommendations_from_history', llm), \
         patch.object(client, 'search_movie', AsyncMock(return_value=[client._format_result(MOVIE_ITEM, 'movie')])), \
         patch.object(client, '_get_item_details', AsyncMock(return_value=details)) as get_details:
        await handler.process_llm_recommendations([{'title': 'Tenet', 'year': 2020}], 'movie', 1)
    return handler.recorded_requests, get_details


@pytest.mark.asyncio
async def test_ai_recommendation_is_checked_against_its_details(llm_logger):
    requests, get_details = await _llm_run(make_client(exclude=['US']), llm_logger, details_with(['US']))
    assert requests == [] and get_details.await_count == 1
    requests, _ = await _llm_run(make_client(include=['GB']), llm_logger, details_with(['US', 'GB']))
    assert [r['media']['id'] for r in requests] == [MOVIE_ITEM['id']]
    requests, _ = await _llm_run(make_client(include=['GB']), llm_logger, None)
    assert requests == []


@pytest.mark.asyncio
async def test_ai_keywords_and_country_share_one_details_call(llm_logger):
    client = make_client(include=['GB'], filter_keywords_exclude=[{'id': 9, 'name': 'x'}])
    requests, get_details = await _llm_run(client, llm_logger, details_with(['GB']))
    assert len(requests) == 1 and get_details.await_count == 1


# ---------------------------------------------------------------------------
# Trakt recommendations and list import (real details projection)
# ---------------------------------------------------------------------------

def _trakt(automation_cls, client, response):
    automation = automation_cls()
    automation.tmdb_client = client
    client._get_session = AsyncMock(return_value=FakeSession([response]))
    return automation


@pytest.mark.asyncio
@pytest.mark.parametrize('include,exclude,payload,kept', [
    (None, ['US'], {'origin_country': ['US']}, False),
    (['GB'], None, {'origin_country': [], 'production_countries': [{'iso_3166_1': 'GB'}]}, True),
    (['GB'], None, {}, False),       # complete details with no country: include rejects
    (None, ['US'], {}, True),        # ... and exclude accepts
])
async def test_trakt_details_keep_the_countries(include, exclude, payload, kept):
    body = {'id': 27205, 'title': 'Inception', 'vote_average': 8.4, 'vote_count': 30000,
            'release_date': '2010-07-15', 'genres': [], **payload}
    automation = _trakt(TraktRecommendationsAutomation, make_client(include, exclude), FakeResponse(200, body))
    result = await automation._enrich_and_filter_item({'media_type': 'movie', 'tmdb_id': 27205,
                                                       'title': 'Inception'})
    assert (result is not None) is kept


@pytest.mark.asyncio
async def test_list_import_still_stops_on_a_rate_limited_details_call():
    # The country adds no lookup, so a 429 keeps stopping the run before the cursor advances.
    automation = _trakt(ListImportAutomation, make_client(exclude=['US']), FakeResponse(429))
    with pytest.raises(RuntimeError):
        await automation._enrich_and_filter_item({'media_type': 'movie', 'tmdb_id': 1, 'title': 'X'})


# ---------------------------------------------------------------------------
# Discover jobs
# ---------------------------------------------------------------------------

def test_discover_sends_included_countries_as_an_or_list():
    discover = TMDbDiscover(API_KEY)
    assert discover._build_query_params({'with_origin_country': ['GB', 'IE']})['with_origin_country'] == 'GB|IE'
    assert discover._build_query_params({'with_origin_country': 'gb,ie'})['with_origin_country'] == 'GB|IE'
    assert 'with_origin_country' not in discover._build_query_params({'with_origin_country': []})
    assert 'without_origin_country' not in discover._build_query_params({'without_origin_country': ['US']})


async def _discover(media_type, items, filters, details_responses=()):
    discover = TMDbDiscover(API_KEY)
    session = FakeSession(list(details_responses))
    with patch.object(discover, '_fetch_discover_page',
                      AsyncMock(return_value={'results': deepcopy(items), 'total_pages': 1})), \
         patch.object(discover, '_get_session', AsyncMock(return_value=session)), \
         patch('api_service.services.tmdb.tmdb_discover.asyncio.sleep', AsyncMock()):
        results = await discover._discover(media_type, filters, 20)
    return [r['id'] for r in results], session


@pytest.mark.asyncio
async def test_discover_excludes_tv_by_its_own_origin_without_a_lookup():
    other = {**TV_ITEM, 'id': 2, 'origin_country': ['GB']}
    ids, session = await _discover('tv', [TV_ITEM, other], {'without_origin_country': ['US']})
    assert ids == [2] and session.calls == []


@pytest.mark.asyncio
async def test_discover_excludes_movies_through_details():
    uk = {**MOVIE_ITEM, 'id': 2}
    fallback = {**MOVIE_ITEM, 'id': 3}
    ids, session = await _discover('movie', [MOVIE_ITEM, uk, fallback],
                                   {'without_origin_country': [{'iso_3166_1': 'us'}]},
                                   [FakeResponse(200, {'origin_country': ['US', 'GB']}),
                                    FakeResponse(200, {'origin_country': ['GB']}),
                                    FakeResponse(200, {'origin_country': [],
                                                       'production_countries': [{'iso_3166_1': 'US'}]})])
    assert ids == [2] and len(session.calls) == 3


@pytest.mark.asyncio
async def test_discover_skips_a_title_whose_country_cannot_be_read(caplog):
    caplog.set_level(logging.DEBUG)
    broken = FakeResponse(200)
    broken.json = AsyncMock(side_effect=ValueError(f'bad body from ?api_key={API_KEY}'))
    ids, _ = await _discover('movie', [MOVIE_ITEM, {**MOVIE_ITEM, 'id': 2}], {'without_origin_country': ['US']},
                             [FakeResponse(500), broken])
    assert ids == []
    assert API_KEY not in caplog.text


@pytest.mark.asyncio
async def test_countries_catalog_is_sorted_and_never_logs_the_key(caplog):
    discover = TMDbDiscover(API_KEY)
    payload = [{'iso_3166_1': 'GB', 'english_name': 'United Kingdom'},
               {'iso_3166_1': 'AD', 'english_name': 'Andorra'}, 'junk']
    with patch.object(discover, '_get_session', AsyncMock(return_value=FakeSession([FakeResponse(200, payload)]))):
        assert [c['iso_3166_1'] for c in await discover.get_countries()] == ['AD', 'GB']
    html = FakeResponse(200)
    html.json = AsyncMock(side_effect=ValueError(f'unexpected mimetype for url ?api_key={API_KEY}'))
    with patch.object(discover, '_get_session', AsyncMock(return_value=FakeSession([html]))):
        assert await discover.get_countries() == []
    assert API_KEY not in caplog.text


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

@pytest.fixture
def jobs_client():
    from flask import Flask, g
    from api_service.blueprints.jobs.routes import jobs_bp
    app = Flask(__name__)
    app.config['TESTING'] = True

    @app.before_request
    def as_admin():
        g.current_user = {'id': 1, 'role': 'admin'}

    app.register_blueprint(jobs_bp, url_prefix='/api/jobs')
    return app.test_client()


JOB = {'name': 'UK films', 'media_type': 'movie', 'job_type': 'discover',
       'schedule_type': 'preset', 'schedule_value': 'daily'}


@pytest.mark.parametrize('filters', [[], None, 'GB'])
def test_create_requires_a_filters_object(jobs_client, filters):
    with patch('api_service.blueprints.jobs.routes.JobRepository') as repo:
        response = jobs_client.post('/api/jobs', json={**JOB, 'filters': filters})
    assert response.status_code == 400
    repo.return_value.create_job.assert_not_called()


@pytest.mark.parametrize('value', [['USA'], [3], 'GB', {'GB': True}])
def test_create_rejects_malformed_country_lists(jobs_client, value):
    with patch('api_service.blueprints.jobs.routes.JobRepository') as repo:
        response = jobs_client.post('/api/jobs', json={**JOB, 'filters': {'without_origin_country': value}})
    assert response.status_code == 400
    assert 'without_origin_country' in response.get_json()['message']
    repo.return_value.create_job.assert_not_called()


def test_create_stores_normalised_country_lists(jobs_client):
    with patch('api_service.blueprints.jobs.routes.JobRepository') as repo:
        repo.return_value.create_job.return_value = 7
        repo.return_value.get_job.return_value = {'id': 7}
        response = jobs_client.post('/api/jobs', json={**JOB, 'enabled': False,
                                                       'filters': {'with_origin_country': ['gb', 'GB', 'ie'],
                                                                   'without_origin_country': None}})
    assert response.status_code == 201, response.get_json()
    stored = repo.return_value.create_job.call_args.args[0]['filters']
    assert stored['with_origin_country'] == ['GB', 'IE']
    assert stored['without_origin_country'] == []


def test_update_validates_filters_only_when_sent(jobs_client):
    existing = {'id': 7, 'job_type': 'discover', 'owner_id': 1, 'filters': {}}
    with patch('api_service.blueprints.jobs.routes.JobRepository') as repo:
        repo.return_value.get_job.return_value = existing
        assert jobs_client.put('/api/jobs/7', json={'filters': []}).status_code == 400
        assert jobs_client.put('/api/jobs/7', json={'filters': {'with_origin_country': ['USA']}}).status_code == 400
        repo.return_value.update_job.assert_not_called()


@pytest.mark.parametrize('path', ['/api/jobs/lists/preview', '/api/jobs/lists/import'])
def test_list_routes_reject_a_malformed_country_before_starting(jobs_client, path):
    body = {'media_type': 'movie', 'filters': {'list_provider': 'trakt',
                                               'list_url': 'https://trakt.tv/users/alice/lists/favorites',
                                               'without_origin_country': ['USA']}}
    with patch('api_service.blueprints.jobs.routes.start_import') as start, \
         patch('api_service.blueprints.jobs.routes.ListImportRepository') as imports:
        response = jobs_client.post(path, json=body)
    assert response.status_code == 400
    assert 'without_origin_country' in response.get_json()['message']
    start.assert_not_called()
    imports.return_value.reserve.assert_not_called()


def test_countries_endpoint(jobs_client):
    countries = [{'iso_3166_1': 'GB', 'english_name': 'United Kingdom'}]
    with patch('api_service.blueprints.jobs.routes.load_env_vars', return_value={'TMDB_API_KEY': 'k'}), \
         patch.object(TMDbDiscover, 'get_countries', AsyncMock(return_value=countries)):
        response = jobs_client.get('/api/jobs/countries')
    assert response.status_code == 200
    assert response.get_json() == {'status': 'success', 'countries': countries}


@pytest.mark.asyncio
async def test_null_keywords_in_details_skip_nothing_else():
    # A details object with keywords: null must not abort the batch for a country-only job.
    client = make_client(include=['GB'])
    second = {**MOVIE_ITEM, 'id': 2}
    session = FakeSession([FakeResponse(200, {'origin_country': ['GB'], 'keywords': None}),
                           FakeResponse(200, {'origin_country': ['GB']})])
    with patch.object(client, '_fetch_page_data', AsyncMock(return_value={'results': [dict(MOVIE_ITEM), second]})), \
         patch.object(client, '_get_session', AsyncMock(return_value=session)):
        results = await client._fetch_recommendations(1, 'movie')
    assert sorted(r['id'] for r in results) == [2, MOVIE_ITEM['id']]


@pytest.mark.asyncio
async def test_discover_reuses_movie_details_for_the_imdb_filter():
    discover = TMDbDiscover(API_KEY, omdb_client=MagicMock(get_rating=AsyncMock(return_value={'imdbRating': '8.0',
                                                                                              'imdbVotes': '5,000'})))
    session = FakeSession([FakeResponse(200, {'origin_country': ['GB'], 'imdb_id': 'tt0000001'})])
    with patch.object(discover, '_fetch_discover_page',
                      AsyncMock(return_value={'results': [dict(MOVIE_ITEM)], 'total_pages': 1})), \
         patch.object(discover, '_get_session', AsyncMock(return_value=session)):
        results = await discover._discover('movie', {'without_origin_country': ['US'], 'rating_source': 'imdb',
                                                     'imdb_rating_gte': 5, 'imdb_min_votes': 10}, 20)
    assert [r['id'] for r in results] == [MOVIE_ITEM['id']]
    assert len(session.calls) == 1   # one details request, not a second one for the IMDb ID
    discover.omdb_client.get_rating.assert_awaited_once_with('tt0000001')


@pytest.mark.asyncio
async def test_discover_page_errors_never_log_the_request_url(caplog):
    import aiohttp
    caplog.set_level(logging.DEBUG)
    discover = TMDbDiscover(API_KEY)
    url = f'https://api.themoviedb.org/3/discover/movie?with_origin_country=GB&api_key={API_KEY}'
    broken = FakeResponse(200)
    broken.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(real_url=url), (),
                                                                message=f'unexpected mimetype for {url}'))
    with patch.object(discover, '_get_session', AsyncMock(return_value=FakeSession([broken]))):
        assert await discover._fetch_discover_page('movie', {'with_origin_country': ['GB']}, 1) is None
    assert 'api.themoviedb.org' not in caplog.text and API_KEY not in caplog.text


def test_validate_country_filters_returns_a_fixed_message_instead_of_raising():
    from api_service.blueprints.jobs.routes import _validate_country_filters
    assert _validate_country_filters([]) == 'filters must be an object'
    assert _validate_country_filters({'with_origin_country': ['USA']}) == \
        'with_origin_country must be a list of two-letter country codes'
    filters = {'with_origin_country': ['gb']}
    assert _validate_country_filters(filters) is None and filters['with_origin_country'] == ['GB']
