"""Plex watchlist backend: configuration rules, TMDb -> Plex mapping, delivery, queue routing."""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from flask import Flask

from api_service.blueprints.ai_search.routes import ai_search_request
from api_service.config.config import (delivers_via_arr, delivers_via_seer, delivers_via_watchlist,
                                       validate_request_backend)
from api_service.db.database_manager import DatabaseManager
from api_service.exceptions.api_exceptions import BackendUnavailableError
from api_service.jobs.availability_sync import sync_availability
from api_service.jobs.job_manager import JobManager
from api_service.jobs.queue_worker import _run_worker
from api_service.jobs.request_expiry import execute_request_expiry
from api_service.jobs.season_followup import execute_season_followup
from api_service.services.plex.watchlist_client import DISCOVER_URL, PlexWatchlistClient
from api_service.utils.clients import build_request_client

ENV = {'REQUEST_BACKEND': 'plex_watchlist', 'PLEX_TOKEN': 'tok'}
MOVIE_MATCH = {'MediaContainer': {'totalSize': 1, 'Metadata': [
    {'ratingKey': '5d77682854f42c001f8c2c44', 'type': 'movie', 'title': 'Kindergarten Cop'}]}}
SHOW_MATCH = {'MediaContainer': {'totalSize': 1, 'Metadata': [
    {'ratingKey': '5d9c086b705e7a001e6dbda3', 'type': 'show', 'title': 'How I Met Your Mother'}]}}
NO_MATCH = {'MediaContainer': {'totalSize': 0}}
MOVIE_PAYLOAD = {'mediaType': 'movie', 'mediaId': 951}
TV_PAYLOAD = {'mediaType': 'tv', 'mediaId': 1100}


class _Response:
    def __init__(self, status, payload=None):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload


class _Session:
    """Minimal stand-in for GuardedSession: records calls and replays queued answers."""

    def __init__(self, *answers):
        self._answers = list(answers)
        self.calls = []

    @asynccontextmanager
    async def _answer(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs.get('params')))
        answer = self._answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        yield answer

    def get(self, url, **kwargs):
        return self._answer('GET', url, **kwargs)

    def put(self, url, **kwargs):
        return self._answer('PUT', url, **kwargs)


def _client(*answers, env=None):
    client = PlexWatchlistClient(env if env is not None else ENV)
    session = _Session(*answers)
    client._get_session = AsyncMock(return_value=session)
    return client, session


# --- configuration ---------------------------------------------------------

def test_the_watchlist_backend_needs_a_plex_token():
    with pytest.raises(ValueError, match='Plex token'):
        validate_request_backend({'REQUEST_BACKEND': 'plex_watchlist'}, {'SETUP_COMPLETED': True})


def test_a_plex_token_is_all_the_watchlist_backend_needs():
    # Deliberately no Seer, Radarr or Sonarr: the watchlist needs none of them.
    validate_request_backend(ENV, {})


def test_losing_the_token_of_the_active_watchlist_backend_is_rejected():
    current = {**ENV, 'SETUP_COMPLETED': True}
    with pytest.raises(ValueError, match='Plex token'):
        validate_request_backend({**current, 'PLEX_TOKEN': ''}, current)


def test_the_backend_choice_builds_the_watchlist_client():
    client = build_request_client(ENV, 'all', True, True, False)
    assert isinstance(client, PlexWatchlistClient) and client.BACKEND == 'plex_watchlist'


def test_discover_is_allowed_but_never_treated_as_private():
    # Marking a public host private would let the SSRF guard accept private addresses for it.
    client = PlexWatchlistClient(ENV)
    assert client.allowed_urls == (DISCOVER_URL,) and client.private_urls == ()


# --- TMDb -> Plex mapping --------------------------------------------------

@pytest.mark.parametrize('media_type,answer,expected_type,rating_key', [
    ('movie', MOVIE_MATCH, 1, '5d77682854f42c001f8c2c44'),
    ('tv', SHOW_MATCH, 2, '5d9c086b705e7a001e6dbda3'),
])
def test_titles_are_matched_by_tmdb_id_not_by_title(media_type, answer, expected_type, rating_key):
    client, session = _client(_Response(200, answer))
    assert asyncio.run(client.resolve_rating_key(media_type, 951)) == rating_key
    method, url, params = session.calls[0]
    assert (method, url) == ('GET', f'{DISCOVER_URL}/library/metadata/matches')
    assert params == {'type': expected_type, 'guid': 'tmdb://951'}


def test_a_title_plex_does_not_know_maps_to_nothing():
    client, _ = _client(_Response(200, NO_MATCH))
    assert asyncio.run(client.resolve_rating_key('movie', 999999999)) is None


def test_a_match_of_the_wrong_kind_is_refused():
    """Only a match of the kind asked for may be watchlisted, so a movie coming back for
    a TV lookup is discarded rather than delivered as a show."""
    client, _ = _client(_Response(200, MOVIE_MATCH))
    assert asyncio.run(client.resolve_rating_key('tv', 951)) is None


def test_an_unreachable_discover_is_not_a_verdict_on_the_request():
    client, _ = _client(_Response(503))
    with pytest.raises(BackendUnavailableError):
        asyncio.run(client.resolve_rating_key('movie', 951))


def test_a_refused_token_does_not_strand_the_lookup():
    client, _ = _client(_Response(401))
    assert asyncio.run(client.resolve_rating_key('movie', 951)) is None


# --- delivery --------------------------------------------------------------

def test_a_delivered_title_is_put_on_the_watchlist():
    client, session = _client(_Response(200, MOVIE_MATCH), _Response(200))
    assert asyncio.run(client.submit_queued_request(MOVIE_PAYLOAD)) is True
    method, url, params = session.calls[1]
    assert (method, url) == ('PUT', f'{DISCOVER_URL}/actions/addToWatchlist')
    assert params == {'ratingKey': '5d77682854f42c001f8c2c44'}


def test_a_show_is_delivered_whole_without_season_or_profile_fields():
    client, session = _client(_Response(200, SHOW_MATCH), _Response(200))
    assert asyncio.run(client.submit_queued_request(TV_PAYLOAD)) is True
    assert session.calls[1][2] == {'ratingKey': '5d9c086b705e7a001e6dbda3'}
    assert PlexWatchlistClient._job_profile_overrides({'request_profiles': {'tv': {'profileId': 6}}}, 'tv') == {}


def test_a_title_plex_does_not_know_is_a_rejection_not_a_retry():
    client, session = _client(_Response(200, NO_MATCH))
    assert asyncio.run(client.submit_queued_request(MOVIE_PAYLOAD)) is False
    assert len(session.calls) == 1  # nothing was added


def test_a_missing_token_leaves_the_request_queued():
    client, _ = _client(env={'REQUEST_BACKEND': 'plex_watchlist'})
    with pytest.raises(BackendUnavailableError):
        asyncio.run(client.submit_queued_request(MOVIE_PAYLOAD))


def test_a_token_refused_at_delivery_leaves_the_request_queued():
    client, _ = _client(_Response(200, MOVIE_MATCH), _Response(403))
    with pytest.raises(BackendUnavailableError):
        asyncio.run(client.submit_queued_request(MOVIE_PAYLOAD))


def test_a_transport_failure_leaves_the_request_queued():
    client, _ = _client(_Response(200, MOVIE_MATCH), TimeoutError('timed out'))
    with pytest.raises(BackendUnavailableError):
        asyncio.run(client.submit_queued_request(MOVIE_PAYLOAD))


def test_plex_refusing_the_title_is_a_rejection():
    client, _ = _client(_Response(200, MOVIE_MATCH), _Response(422))
    assert asyncio.run(client.submit_queued_request(MOVIE_PAYLOAD)) is False


def test_a_media_type_plex_has_no_watchlist_for_is_refused():
    client, _ = _client()
    assert asyncio.run(client.submit_queued_request({'mediaType': 'person', 'mediaId': 1})) is False
    assert client._can_enqueue('person') is False


# --- what the watchlist is not --------------------------------------------

def test_a_watchlist_has_no_queue_and_no_library_of_its_own():
    client, _ = _client()
    # Nothing to synchronise, nothing to pause for, and availability still comes from the libraries.
    assert asyncio.run(client.init()) is None
    assert asyncio.run(client.has_pending_requests()) is False
    assert asyncio.run(client.get_available_tmdb_ids()) == {}


def test_delivery_is_gated_on_a_configured_token():
    assert PlexWatchlistClient(ENV)._can_enqueue('movie') is True
    assert PlexWatchlistClient({'REQUEST_BACKEND': 'plex_watchlist'})._can_enqueue('movie') is False


# --- queue routing ---------------------------------------------------------

class _Client:
    def __init__(self, result):
        self.submit_queued_request = AsyncMock(return_value=result)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def init(self):
        return None


def _row(row_id, backend):
    payload = '{"mediaType": "movie", "_backend": "%s"}' % backend
    return {'id': row_id, 'tmdb_id': str(row_id), 'media_type': 'movie', 'retry_count': 0,
            'job_id': 1, 'payload': payload}


def test_a_watchlist_row_is_delivered_to_the_watchlist_and_never_to_seer():
    """The queue worker picks the client per row, so it has to know this backend too.

    Without it a plex_watchlist row falls through to Seer and is downloaded — the exact
    opposite of what the backend is for.
    """
    watchlist, seer = _Client(True), _Client({'id': 5, 'createdAt': '2026-01-01T00:00:00.000Z'})
    db = MagicMock()
    db.expire_pending_approvals.return_value = 0
    db.check_request_exists.return_value = False
    db.get_due_requests.return_value = [_row(1, 'plex_watchlist')]
    env = {**ENV, 'SEER_API_URL': 'http://seer:5055', 'SEER_TOKEN': 'k'}  # stale Seer credentials present
    with patch('api_service.jobs.queue_worker.DatabaseManager', return_value=db), \
            patch('api_service.jobs.queue_worker.ConfigService.get_runtime_config', return_value=env), \
            patch('api_service.jobs.queue_worker.SeerClient', return_value=seer), \
            patch('api_service.jobs.queue_worker.PlexWatchlistClient', return_value=watchlist):
        assert asyncio.run(_run_worker()) == 1

    assert watchlist.submit_queued_request.await_count == 1
    assert seer.submit_queued_request.await_count == 0
    # Nothing remote to track: the watchlist returns no request id.
    assert db.track_seer_request.call_count == 0


# ---------------------------------------------------------------------------
# Every other dispatch site, with Seer credentials still saved from an earlier
# backend. A two-way "arr, or else Seer" branch anywhere here hands the title to
# Seer, which requests it for real — the opposite of what this backend is for.
# ---------------------------------------------------------------------------

STALE = {**ENV, 'SEER_API_URL': 'http://seer:5055', 'SEER_TOKEN': 'k', 'SEER_USER_NAME': 'u',
         'SEER_USER_PSW': 'p', 'SEER_SESSION_TOKEN': 's'}


@pytest.mark.parametrize('backend,seer,arr,watchlist', [
    ('seer', True, False, False),
    ('arr', False, True, False),
    ('both', True, True, False),
    ('plex_watchlist', False, False, True),
    (None, True, False, False),  # unset means Seer, as the setting's default does
])
def test_the_backend_predicates_keep_both_on_seer_and_put_the_watchlist_on_neither(backend, seer, arr, watchlist):
    """Every dispatch site routes through these, so these answers are the whole contract.

    'both' answering True to *both* predicates is why they are always tested Seer-first: that
    is what keeps 'both' delivering through Seer, as it did before the predicates existed.
    """
    config = {'REQUEST_BACKEND': backend}
    assert delivers_via_seer(config) is seer
    assert delivers_via_arr(config) is arr
    assert delivers_via_watchlist(config) is watchlist


def test_the_season_followup_skips_the_watchlist_instead_of_requesting_the_next_season():
    """The show is already on the watchlist, and this backend downloads nothing.

    It returns before reading any play history: skipping per show would mark nothing as
    requested, so every run would re-scan every account and re-query TMDb, forever.
    """
    env = {**STALE, 'SEASON_FOLLOWUP_ENABLED': True, 'SELECTED_SERVICE': 'plex',
           'PLEX_API_URL': 'http://plex:32400', 'TMDB_API_KEY': 'k'}
    # Deep enough that the job would run to a real delivery if it did not return early: a
    # shallower set of mocks fails for its own reasons and proves nothing about Seer.
    db = MagicMock()
    db.get_scan_watermark.return_value = None
    db.season_followup_candidates.return_value = [{'tmdb_id': 1100, 'season': 2, 'episode': 20}]
    db.get_requested_media_keys.return_value = set()
    plays = MagicMock()
    plays.return_value.read = AsyncMock(return_value=([], False, None))
    tmdb = MagicMock()
    tmdb.get_tv_seasons = AsyncMock(return_value={'seasons': [], 'tvdb_id': 7})
    tmdb.close = AsyncMock()

    with patch('api_service.jobs.season_followup.ConfigService.get_runtime_config', return_value=env), \
            patch('api_service.jobs.season_followup.DatabaseManager', return_value=db), \
            patch('api_service.jobs.season_followup.SeasonPlays', plays), \
            patch('api_service.jobs.season_followup._tmdb_client', return_value=tmdb), \
            patch('api_service.jobs.season_followup.next_season', return_value=3), \
            patch('api_service.jobs.season_followup.SeerClient') as seer, \
            patch('api_service.jobs.season_followup.ArrClient') as arr:
        # Awaitable, so a regression fails on the assertion below rather than on a mock.
        for client in (seer, arr):
            client.return_value.request_seasons = AsyncMock(return_value=True)
            client.return_value.request_season = AsyncMock(return_value=True)
            client.return_value.close = AsyncMock()
        result = asyncio.run(execute_season_followup())

    assert result['status'] == 'disabled_backend'
    assert result['requested'] == 0
    seer.assert_not_called()  # the request that would really download season 3
    arr.assert_not_called()
    plays.assert_not_called()  # and no play history re-read on every run
    db.mark_season_requested.assert_not_called()


def test_an_ai_search_request_is_watchlisted_and_never_sent_to_seer():
    """AI Search delivers on its own, so it needs the backend too.

    With Seer configured the title would be requested there; without it the user would be
    told "Seer is not configured" for a backend that does not need Seer at all.
    """
    client = MagicMock()
    client.submit_queued_request = AsyncMock(return_value=True)
    holder = MagicMock()
    holder.__aenter__ = AsyncMock(return_value=client)
    holder.__aexit__ = AsyncMock(return_value=False)

    with Flask(__name__).test_request_context(json={'tmdb_id': 951, 'media_type': 'movie'}), \
            patch('api_service.blueprints.ai_search.routes.ConfigService.get_runtime_config', return_value=STALE), \
            patch('api_service.blueprints.ai_search.routes.DatabaseManager'), \
            patch('api_service.blueprints.ai_search.routes.PlexWatchlistClient', return_value=holder), \
            patch('api_service.blueprints.ai_search.routes.ArrClient') as arr, \
            patch('api_service.blueprints.ai_search.routes.aiohttp.ClientSession') as session:
        response, status = asyncio.run(ai_search_request.__wrapped__())

    assert status == 200
    assert client.submit_queued_request.await_args.args[0] == {'mediaType': 'movie', 'mediaId': 951}
    session.assert_not_called()  # no Seer HTTP at all, though its credentials are still saved
    arr.assert_not_called()


def test_an_ai_search_title_plex_does_not_know_is_reported_not_silently_recorded():
    client = MagicMock()
    client.submit_queued_request = AsyncMock(return_value=False)
    holder = MagicMock()
    holder.__aenter__ = AsyncMock(return_value=client)
    holder.__aexit__ = AsyncMock(return_value=False)

    with Flask(__name__).test_request_context(json={'tmdb_id': 404, 'media_type': 'movie'}), \
            patch('api_service.blueprints.ai_search.routes.ConfigService.get_runtime_config', return_value=STALE), \
            patch('api_service.blueprints.ai_search.routes.DatabaseManager') as database, \
            patch('api_service.blueprints.ai_search.routes.PlexWatchlistClient', return_value=holder):
        response, status = asyncio.run(ai_search_request.__wrapped__())

    assert status == 400
    assert 'watchlisted' in response.get_json()['message']
    database.return_value.save_metadata.assert_not_called()


def test_a_job_never_pauses_for_pending_requests_on_the_watchlist_backend():
    """A watchlist has no queue and no approval step, so this rule could never fire.

    Before, the "not arr" branch built a Seer client on whatever SEER_API_URL was left in
    config. That key is always present (load_env_vars materialises every default), so it was
    never a KeyError: the request simply failed, the failure was swallowed, and the job ran.
    """
    with patch('api_service.jobs.job_manager.ConfigService.get_runtime_config', return_value=STALE), \
            patch('api_service.jobs.job_manager.SeerClient') as seer, \
            patch('api_service.jobs.job_manager.ArrRequestClient') as arr:
        paused = asyncio.run(JobManager._should_pause_for_pending_requests(
            MagicMock(), {'pause_if_pending_requests': True}))

    assert paused is False
    seer.assert_not_called()
    arr.assert_not_called()


def test_the_seer_only_jobs_report_the_backend_instead_of_reading_stale_seer_state():
    """Request expiry and availability sync follow a Seer request; there is none to follow."""
    with patch('api_service.jobs.request_expiry.ConfigService.get_runtime_config', return_value=STALE), \
            patch('api_service.jobs.request_expiry.SeerClient') as expiry_seer, \
            patch('api_service.jobs.request_expiry.DatabaseManager') as expiry_db:
        assert asyncio.run(execute_request_expiry())['status'] == 'disabled_backend'
    expiry_seer.assert_not_called()
    expiry_db.assert_not_called()

    with patch('api_service.jobs.availability_sync.ConfigService.get_runtime_config', return_value=STALE), \
            patch('api_service.jobs.availability_sync.SeerClient') as sync_seer, \
            patch('api_service.jobs.availability_sync.DatabaseManager') as sync_db:
        assert asyncio.run(sync_availability())['status'] == 'disabled_backend'
    sync_seer.assert_not_called()
    sync_db.assert_not_called()


def test_a_watchlist_row_rejected_in_the_queue_still_opens_a_replacement():
    """Only Seer rejections are observed remotely. Every other backend is rejected in
    SuggestArr's own approval queue, so the replacement is opened here or never at all."""
    cursor = MagicMock()
    cursor.fetchall.return_value = [(7, 1, '{"_backend": "plex_watchlist"}')]
    DatabaseManager._open_replacements_for_rejected(
        MagicMock(db_type='sqlite'), cursor, '?', [7])
    assert cursor.execute.call_count == 3  # the SELECT, then the insert and the reopen
