"""
Tests for SeerClient.

Covers:
- _get_auth_headers(): api-key vs cookie mode
- _make_request(): success, 403 quota, 403 login-retry, 404 retry, client error
- login(): success with cookie, body consumed before return, non-200 failure
- get_all_users(): success, None data
- get_total_request(): success, None data
- check_already_requested(): exclude_requested=True/False, found/not-found, exception
- check_already_downloaded(): found, not found, None local_content, exclude=False
- get_available_tmdb_ids(): regular and 4K status filtering, pagination, Seer failures
- _apply_profile_config(): applies all keys, tv languageProfileId, empty profile
- _build_seer_payload(): movie / tv (all/numbered seasons), anime key, private meta-keys present
- request_media(): duplicate pending, already in DB, new enqueue
- submit_queued_request(): success (strips private keys), transient 403 retry as user, api-key fallback, failure
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from api_service.services.seer.seer_client import SeerClient, SeerPermissionError


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_client(**kwargs):
    defaults = dict(
        api_url='http://seer.local',
        api_key='fake_key',
        seer_user_name='admin',
        seer_password='secret',
    )
    defaults.update(kwargs)
    return SeerClient(**defaults)


def _mock_response(status=200, json_data=None, cookies=None):
    resp = AsyncMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_data if json_data is not None else {})
    resp.cookies = cookies or {}
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


def _mock_session(response=None):
    session = MagicMock()
    session.request = MagicMock(return_value=response or _mock_response())
    session.post = MagicMock(return_value=response or _mock_response())
    return session


# ---------------------------------------------------------------------------
# _get_auth_headers
# ---------------------------------------------------------------------------

class TestGetAuthHeaders(unittest.TestCase):

    def test_returns_api_key_header_when_not_using_cookie(self):
        client = _make_client()
        headers, cookies = client._get_auth_headers(use_cookie=False)
        self.assertIn('X-Api-Key', headers)
        self.assertEqual(headers['X-Api-Key'], 'fake_key')
        self.assertEqual(cookies, {})
        self.assertNotIn('X-Api-User', headers)

    def test_api_user_sets_x_api_user_header(self):
        client = _make_client()
        headers, _ = client._get_auth_headers(use_cookie=False, api_user=5)
        self.assertEqual(headers['X-Api-User'], '5')

    def test_returns_cookie_when_session_token_present(self):
        client = _make_client(session_token='tok123')
        headers, cookies = client._get_auth_headers(use_cookie=True)
        self.assertNotIn('X-Api-Key', headers)
        self.assertEqual(cookies.get('connect.sid'), 'tok123')

    def test_no_cookie_header_when_no_session_token(self):
        client = _make_client()
        headers, cookies = client._get_auth_headers(use_cookie=True)
        self.assertEqual(cookies, {})
        self.assertNotIn('X-Api-Key', headers)


# ---------------------------------------------------------------------------
# _make_request
# ---------------------------------------------------------------------------

class TestMakeRequest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_json_on_success_200(self):
        payload = {'results': []}
        resp = _mock_response(200, payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request('GET', 'api/v1/user')
        self.assertEqual(result, payload)

    async def test_returns_json_on_success_201(self):
        payload = {'id': 42}
        resp = _mock_response(201, payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request('POST', 'api/v1/request', data={'mediaType': 'movie'})
        self.assertEqual(result, payload)

    async def test_returns_none_on_403_quota_exceeded(self):
        resp = _mock_response(403, {'message': 'Request quota exceeded'})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request('POST', 'api/v1/request')
        self.assertIsNone(result)

    async def test_returns_none_after_all_retries_exhausted_on_403(self):
        resp = _mock_response(403, {'message': 'Forbidden'})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch.object(self.client, 'login', AsyncMock()), \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request('POST', 'api/v1/request', retries=2)
        self.assertIsNone(result)

    async def test_recomputes_cookie_after_login_retry(self):
        self.client.session_token = 'old-token'
        first = _mock_response(403, {'message': 'Session expired'})
        second = _mock_response(201, {'id': 42})
        session = MagicMock()
        session.request = MagicMock(side_effect=[first, second])

        async def refresh_login():
            self.client.session_token = 'new-token'

        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch.object(self.client, 'login', AsyncMock(side_effect=refresh_login)), \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request(
                'POST', 'api/v1/request', use_cookie=True, retries=2
            )

        self.assertEqual(result, {'id': 42})
        self.assertEqual(session.request.call_args_list[0].kwargs['cookies']['connect.sid'], 'old-token')
        self.assertEqual(session.request.call_args_list[1].kwargs['cookies']['connect.sid'], 'new-token')

    async def test_permission_403_does_not_retry_login(self):
        resp = _mock_response(403, {'message': 'You do not have permission to access this endpoint'})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch.object(self.client, 'login', AsyncMock()) as mock_login, \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request('POST', 'api/v1/request', retries=3)

        self.assertIsNone(result)
        mock_login.assert_not_awaited()
        self.assertEqual(session.request.call_count, 1)

    async def test_api_key_retries_do_not_attempt_local_login(self):
        self.client.session_token = 'technical-cookie'
        for status in (403, 404):
            with self.subTest(status=status):
                session = MagicMock()
                session.request = MagicMock(side_effect=[
                    _mock_response(status, {'message': 'Forbidden'}),
                    _mock_response(201, {'id': 42}),
                ])
                with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
                     patch.object(self.client, 'login', AsyncMock()) as login, \
                     patch('asyncio.sleep', AsyncMock()):
                    result = await self.client._make_request(
                        'POST', 'api/v1/request', data={'userId': 5}, use_cookie=False, retries=2)

                self.assertEqual(result, {'id': 42})
                login.assert_not_awaited()
                for call in session.request.call_args_list:
                    self.assertEqual(call.kwargs['headers']['X-Api-Key'], 'fake_key')
                    self.assertEqual(call.kwargs['cookies'], {})
                    self.assertEqual(call.kwargs['json']['userId'], 5)

    async def test_permission_403_can_be_reported_to_the_caller(self):
        resp = _mock_response(403, {'message': 'You do not have permission to access this endpoint'})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch('asyncio.sleep', AsyncMock()):
            with self.assertRaisesRegex(SeerPermissionError, 'permission'):
                await self.client._make_request(
                    'POST', 'api/v1/request', raise_on_permission=True,
                )

    async def test_returns_none_on_client_error(self):
        session = MagicMock()
        session.request = MagicMock(side_effect=aiohttp.ClientError('refused'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request('GET', 'api/v1/request/count', retries=1)
        self.assertIsNone(result)

    async def test_returns_none_when_all_retries_fail_on_500(self):
        resp = _mock_response(500, {'message': 'Internal Server Error'})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch('asyncio.sleep', AsyncMock()):
            result = await self.client._make_request('GET', 'api/v1/request', retries=1)
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# login
# ---------------------------------------------------------------------------

class TestLogin(unittest.IsolatedAsyncioTestCase):

    async def test_trailing_slash_does_not_create_double_slash_login_url(self):
        resp = AsyncMock()
        resp.status = 401
        resp.cookies = {}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)
        session = MagicMock()
        session.post = MagicMock(return_value=resp)
        client = _make_client(api_url='http://seer.local/')

        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            await client.login()

        session.post.assert_called_once_with(
            'http://seer.local/api/v1/auth/local',
            json={'email': client.username, 'password': client.password},
            timeout=client.REQUEST_TIMEOUT,
        )

    async def test_sets_session_token_on_success(self):
        cookie_mock = MagicMock()
        cookie_mock.value = 'session_xyz'

        resp = AsyncMock()
        resp.status = 200
        resp.cookies = {'connect.sid': cookie_mock}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)

        session = MagicMock()
        session.post = MagicMock(return_value=resp)
        client = _make_client()

        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            await client.login()

        self.assertEqual(client.session_token, 'session_xyz')
        self.assertTrue(client.is_logged_in)

    async def test_sets_session_token_on_success_created_status(self):
        cookie_mock = MagicMock()
        cookie_mock.value = 'session_xyz'

        resp = AsyncMock()
        resp.status = 201
        resp.cookies = {'connect.sid': cookie_mock}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)

        session = MagicMock()
        session.post = MagicMock(return_value=resp)
        client = _make_client()

        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            await client.login()

        self.assertEqual(client.session_token, 'session_xyz')
        self.assertTrue(client.is_logged_in)

    async def test_consumes_response_body_before_returning(self):
        """Seer finishes writing the session only once the login body has been
        fully sent; returning early lets the next request race that write."""
        cookie_mock = MagicMock()
        cookie_mock.value = 'session_xyz'

        resp = AsyncMock()
        resp.status = 200
        resp.cookies = {'connect.sid': cookie_mock}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)

        session = MagicMock()
        session.post = MagicMock(return_value=resp)
        client = _make_client()

        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            await client.login()

        resp.read.assert_awaited_once()
        self.assertEqual(client.session_token, 'session_xyz')
        self.assertTrue(client.is_logged_in)

    async def test_does_not_set_token_on_non_200(self):
        resp = AsyncMock()
        resp.status = 401
        resp.cookies = {}
        resp.__aenter__ = AsyncMock(return_value=resp)
        resp.__aexit__ = AsyncMock(return_value=False)

        session = MagicMock()
        session.post = MagicMock(return_value=resp)
        client = _make_client()

        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            await client.login()

        self.assertFalse(client.is_logged_in)
        self.assertIsNone(client.session_token)


# ---------------------------------------------------------------------------
# get_all_users
# ---------------------------------------------------------------------------

class TestGetAllUsers(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_formatted_user_list(self):
        api_payload = {
            'results': [
                {'id': 1, 'displayName': 'Alice', 'email': 'a@example.com', 'plexUsername': None, 'jellyfinUsername': None},
                {'id': 2, 'jellyfinUsername': 'bob',  'email': 'b@example.com', 'plexUsername': None},
            ]
        }
        with patch.object(self.client, '_make_request', AsyncMock(return_value=api_payload)):
            result = await self.client.get_all_users()

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0]['id'], 1)
        self.assertEqual(result[0]['name'], 'Alice')

    async def test_returns_empty_list_when_no_data(self):
        with patch.object(self.client, '_make_request', AsyncMock(return_value=None)):
            result = await self.client.get_all_users()
        self.assertEqual(result, [])


# ---------------------------------------------------------------------------
# get_total_request
# ---------------------------------------------------------------------------

class TestGetTotalRequest(unittest.IsolatedAsyncioTestCase):

    async def test_returns_total_count(self):
        client = _make_client()
        with patch.object(client, '_make_request', AsyncMock(return_value={'total': 42})):
            total = await client.get_total_request()
        self.assertEqual(total, 42)

    async def test_returns_zero_when_none_response(self):
        client = _make_client()
        with patch.object(client, '_make_request', AsyncMock(return_value=None)):
            total = await client.get_total_request()
        self.assertEqual(total, 0)


class TestPendingRequestDetection(unittest.IsolatedAsyncioTestCase):

    def test_detects_numeric_pending_status(self):
        self.assertTrue(SeerClient._is_pending_request({'status': 1}))

    def test_detects_string_pending_status(self):
        self.assertTrue(SeerClient._is_pending_request({'status': 'pending'}))

    def test_ignores_approved_status(self):
        self.assertFalse(SeerClient._is_pending_request({'status': 2}))

    async def test_has_pending_requests_stops_on_pending_item(self):
        client = _make_client()
        pages = [
            {'results': [{'status': 2}, {'status': 1}]},
        ]
        with patch.object(client, 'get_total_request', AsyncMock(return_value=2)), \
             patch.object(client, '_make_request', AsyncMock(side_effect=pages)):
            self.assertTrue(await client.has_pending_requests())

    async def test_has_pending_requests_false_when_none_pending(self):
        client = _make_client()
        pages = [
            {'results': [{'status': 2}, {'status': 3}]},
        ]
        with patch.object(client, 'get_total_request', AsyncMock(return_value=2)), \
             patch.object(client, '_make_request', AsyncMock(side_effect=pages)):
            self.assertFalse(await client.has_pending_requests())


# ---------------------------------------------------------------------------
# check_already_requested
# ---------------------------------------------------------------------------

class TestCheckAlreadyRequested(unittest.IsolatedAsyncioTestCase):

    async def test_returns_true_when_found_in_db(self):
        client = _make_client()
        with patch('api_service.services.seer.seer_client.DatabaseManager') as MockDB:
            MockDB.return_value.check_request_exists.return_value = True
            result = await client.check_already_requested('12345', 'movie')
        self.assertTrue(result)

    async def test_returns_false_when_not_in_db(self):
        client = _make_client()
        with patch('api_service.services.seer.seer_client.DatabaseManager') as MockDB:
            MockDB.return_value.check_request_exists.return_value = False
            result = await client.check_already_requested('12345', 'movie')
        self.assertFalse(result)

    async def test_returns_false_on_exception(self):
        client = _make_client()
        with patch('api_service.services.seer.seer_client.DatabaseManager') as MockDB:
            MockDB.return_value.check_request_exists.side_effect = Exception('db error')
            result = await client.check_already_requested('12345', 'movie')
        self.assertFalse(result)

    async def test_returns_false_when_exclude_requested_is_false(self):
        client = _make_client(exclude_watched=False)
        # DB should not be called
        with patch('api_service.services.seer.seer_client.DatabaseManager') as MockDB:
            result = await client.check_already_requested('12345', 'movie')
        MockDB.return_value.check_request_exists.assert_not_called()
        self.assertFalse(result)


# ---------------------------------------------------------------------------
# get_available_tmdb_ids
# ---------------------------------------------------------------------------

def _media_page(results, total=None):
    return {
        'pageInfo': {'results': len(results) if total is None else total},
        'results': results,
    }


class TestGetAvailableTmdbIds(unittest.IsolatedAsyncioTestCase):

    async def test_keeps_only_available_and_partially_available_titles(self):
        client = _make_client()
        page = _media_page([
            {'mediaType': 'movie', 'tmdbId': 603, 'status': 5},
            {'mediaType': 'tv', 'tmdbId': 1399, 'status': 4},
            {'mediaType': 'movie', 'tmdbId': 155, 'status': 3},   # processing
            {'mediaType': 'tv', 'tmdbId': 1396, 'status': 2},     # pending
            {'mediaType': 'movie', 'tmdbId': None, 'status': 5},  # no TMDB id
            {'mediaType': 'music', 'tmdbId': 42, 'status': 5},    # unknown type
        ])
        with patch.object(client, '_make_request', AsyncMock(return_value=page)) as mock_req:
            result = await client.get_available_tmdb_ids()

        self.assertEqual(result, {'movie': {'603'}, 'tv': {'1399'}})
        # Unfiltered: Seer's filter=allavailable ignores status4k.
        mock_req.assert_awaited_once_with('GET', 'api/v1/media?take=100&skip=0')

    async def test_title_available_only_in_4k_counts_as_owned(self):
        client = _make_client()
        page = _media_page([
            {'mediaType': 'movie', 'tmdbId': 27205, 'status': 1, 'status4k': 5},  # 4K only
            {'mediaType': 'tv', 'tmdbId': 1399, 'status': 2, 'status4k': 4},      # 4K partially
            {'mediaType': 'movie', 'tmdbId': 155, 'status': 2, 'status4k': 3},    # neither
        ])
        with patch.object(client, '_make_request', AsyncMock(return_value=page)):
            result = await client.get_available_tmdb_ids()

        self.assertEqual(result, {'movie': {'27205'}, 'tv': {'1399'}})

    async def test_fetches_every_page(self):
        client = _make_client()
        pages = {
            0: _media_page([{'mediaType': 'movie', 'tmdbId': 1, 'status': 5}], total=250),
            100: _media_page([{'mediaType': 'movie', 'tmdbId': 2, 'status': 5}], total=250),
            200: _media_page([{'mediaType': 'tv', 'tmdbId': 3, 'status': 5}], total=250),
        }

        async def fake_request(method, endpoint):
            skip = int(endpoint.rsplit('skip=', 1)[1])
            return pages[skip]

        with patch.object(client, '_make_request', AsyncMock(side_effect=fake_request)) as mock_req:
            result = await client.get_available_tmdb_ids()

        self.assertEqual(result, {'movie': {'1', '2'}, 'tv': {'3'}})
        self.assertEqual(mock_req.await_count, 3)

    async def test_returns_empty_sets_when_seer_is_unreachable(self):
        client = _make_client()
        with patch.object(client, '_make_request', AsyncMock(return_value=None)):
            result = await client.get_available_tmdb_ids()
        self.assertEqual(result, {'movie': set(), 'tv': set()})

    async def test_timeout_is_treated_as_unreachable(self):
        client = _make_client()
        with patch.object(client, '_make_request', AsyncMock(side_effect=asyncio.TimeoutError())):
            result = await client.get_available_tmdb_ids()
        self.assertEqual(result, {'movie': set(), 'tv': set()})

    async def test_keeps_loaded_pages_when_a_later_page_fails(self):
        client = _make_client()
        first = _media_page([{'mediaType': 'movie', 'tmdbId': 1, 'status': 5}], total=150)
        with patch.object(client, '_make_request', AsyncMock(side_effect=[first, None])):
            result = await client.get_available_tmdb_ids()
        self.assertEqual(result, {'movie': {'1'}, 'tv': set()})


# ---------------------------------------------------------------------------
# check_already_downloaded
# ---------------------------------------------------------------------------

class TestCheckAlreadyDownloaded(unittest.IsolatedAsyncioTestCase):

    async def test_returns_true_when_tmdb_id_matches(self):
        client = _make_client(exclude_downloaded=True)
        local_content = {'movie': [{'tmdb_id': '999'}]}
        result = await client.check_already_downloaded('999', 'movie', local_content)
        self.assertTrue(result)

    async def test_returns_false_when_no_match(self):
        client = _make_client(exclude_downloaded=True)
        local_content = {'movie': [{'tmdb_id': '111'}]}
        result = await client.check_already_downloaded('999', 'movie', local_content)
        self.assertFalse(result)

    async def test_returns_false_when_local_content_is_none(self):
        client = _make_client(exclude_downloaded=True)
        result = await client.check_already_downloaded('999', 'movie', None)
        self.assertFalse(result)

    async def test_returns_false_when_exclude_downloaded_is_false(self):
        client = _make_client(exclude_downloaded=False)
        local_content = {'movie': [{'tmdb_id': '999'}]}
        result = await client.check_already_downloaded('999', 'movie', local_content)
        self.assertFalse(result)

    async def test_skips_items_without_tmdb_id_key(self):
        client = _make_client(exclude_downloaded=True)
        local_content = {'movie': [{'name': 'no id'}]}
        result = await client.check_already_downloaded('999', 'movie', local_content)
        self.assertFalse(result)


# ---------------------------------------------------------------------------
# _apply_profile_config
# ---------------------------------------------------------------------------

class TestApplyProfileConfig(unittest.TestCase):

    def test_applies_all_supported_keys(self):
        client = _make_client(anime_profile_config={
            'anime_movie': {'serverId': 1, 'profileId': 5, 'rootFolder': '/movies', 'tags': [10], 'is4k': True}
        })
        data = {}
        client._apply_profile_config(data, 'anime_movie', 'movie')
        self.assertEqual(data['serverId'], 1)
        self.assertEqual(data['profileId'], 5)
        self.assertEqual(data['rootFolder'], '/movies')
        self.assertEqual(data['tags'], [10])
        self.assertTrue(data['is4k'])

    def test_applies_language_profile_id_for_tv(self):
        client = _make_client(anime_profile_config={
            'anime_tv': {'languageProfileId': 3}
        })
        data = {}
        client._apply_profile_config(data, 'anime_tv', 'tv')
        self.assertEqual(data['languageProfileId'], 3)

    def test_does_not_apply_language_profile_id_for_movie(self):
        client = _make_client(anime_profile_config={
            'anime_movie': {'languageProfileId': 3}
        })
        data = {}
        client._apply_profile_config(data, 'anime_movie', 'movie')
        self.assertNotIn('languageProfileId', data)

    def test_does_nothing_on_empty_profile(self):
        client = _make_client(anime_profile_config={})
        data = {'mediaType': 'movie'}
        client._apply_profile_config(data, 'anime_movie', 'movie')
        self.assertEqual(data, {'mediaType': 'movie'})


# ---------------------------------------------------------------------------
# _build_seer_payload
# ---------------------------------------------------------------------------

class TestBuildSeerPayload(unittest.TestCase):

    def _movie(self, **kw):
        return {'id': 101, **kw}

    def test_movie_payload_has_no_seasons_key(self):
        client = _make_client()
        payload = client._build_seer_payload('movie', self._movie())
        self.assertNotIn('seasons', payload)
        self.assertEqual(payload['mediaType'], 'movie')
        self.assertEqual(payload['mediaId'], 101)

    def test_tv_payload_seasons_all(self):
        client = _make_client(number_of_seasons='all')
        payload = client._build_seer_payload('tv', {'id': 200})
        self.assertEqual(payload['seasons'], 'all')

    def test_tv_payload_numbered_seasons(self):
        client = _make_client(number_of_seasons='3')
        payload = client._build_seer_payload('tv', {'id': 200})
        self.assertEqual(payload['seasons'], [1, 2, 3])

    def test_tv_payload_zero_seasons_means_all(self):
        client = _make_client(number_of_seasons='0')
        payload = client._build_seer_payload('tv', {'id': 200})
        self.assertEqual(payload['seasons'], 'all')

    def test_tv_payload_first_season_only_overrides_numbered_seasons(self):
        client = _make_client(number_of_seasons='3', request_first_season_only=True)
        payload = client._build_seer_payload('tv', {'id': 200})
        self.assertEqual(payload['seasons'], [1])

    def test_tv_payload_first_season_only_false_string_does_not_override(self):
        client = _make_client(number_of_seasons='3', request_first_season_only='false')
        payload = client._build_seer_payload('tv', {'id': 200})
        self.assertEqual(payload['seasons'], [1, 2, 3])

    def test_private_meta_keys_are_present(self):
        client = _make_client()
        source = {'id': 42}
        user = {'id': 7}
        payload = client._build_seer_payload('movie', self._movie(), source=source, user=user, rationale='test')
        self.assertEqual(payload['_source_id'], 42)
        self.assertEqual(payload['_user_id'], 7)
        self.assertEqual(payload['_rationale'], 'test')

    def test_anime_profile_key_applied(self):
        client = _make_client(anime_profile_config={
            'anime_movie': {'serverId': 9}
        })
        payload = client._build_seer_payload('movie', self._movie(), is_anime=True)
        self.assertEqual(payload['serverId'], 9)

    def test_default_profile_key_applied(self):
        client = _make_client(anime_profile_config={
            'default_movie': {'serverId': 1}
        })
        payload = client._build_seer_payload('movie', self._movie(), is_anime=False)
        self.assertEqual(payload['serverId'], 1)


# ---------------------------------------------------------------------------
# request_media
# ---------------------------------------------------------------------------

class TestRequestMedia(unittest.IsolatedAsyncioTestCase):

    async def _enqueue_with_identity(self, context, user, service='jellyfin', response=None):
        client = _make_client(queue_context=context, session_token='technical-cookie')
        with patch('api_service.services.seer.seer_client.DatabaseManager') as manager, \
             patch('api_service.services.seer.seer_client.load_env_vars',
                   return_value={'SELECTED_SERVICE': service}), \
             patch.object(client, '_make_request', AsyncMock(return_value=response)) as request:
            db = manager.return_value
            db.check_request_exists.return_value = False
            db.enqueue_request.return_value = True
            db.get_auth_user_by_id.return_value = {'seer_user_id': 1}
            await client.request_media('movie', {'id': 789}, user=user)
        return db, request

    async def test_matching_user_uses_recommendation_target_not_job_owner(self):
        for service in ('jellyfin', 'emby'):
            with self.subTest(service=service):
                db, request = await self._enqueue_with_identity(
                    {'job_type': 'recommendation', 'seer_identity_mode': 'matching_user', 'owner_id': 1},
                    {'id': 'target-uuid', 'name': 'Dave'}, service=service,
                    response={'results': [
                        {'id': 1, 'jellyfinUserId': 'owner-uuid'},
                        {'id': 5, 'jellyfinUserId': 'target-uuid'},
                    ]},
                )
                args = db.enqueue_request.call_args
                self.assertEqual(args.args[2], 'target-uuid')
                self.assertEqual(args.args[3]['_user_id'], 'target-uuid')
                self.assertEqual(args.args[3]['userId'], 5)
                self.assertEqual(args.kwargs['owner_id'], 1)
                db.get_auth_user_by_id.assert_not_called()
                request.assert_awaited_once()
                self.assertFalse(request.call_args.kwargs['use_cookie'])

    async def test_unmapped_recommendation_target_falls_back_to_technical_user(self):
        for response in (None, {'results': []}, {'results': [
            {'id': 1, 'jellyfinUserId': 'owner-uuid'},
            {'id': 5, 'displayName': 'Dave'},
        ]}):
            with self.subTest(response=response):
                db, _ = await self._enqueue_with_identity(
                    {'job_type': 'recommendation', 'seer_identity_mode': 'matching_user', 'owner_id': 1},
                    {'id': 'target-uuid', 'name': 'Dave'}, response=response,
                )
                self.assertNotIn('userId', db.enqueue_request.call_args.args[3])
                db.get_auth_user_by_id.assert_not_called()

    async def test_other_identity_paths_keep_their_configured_mapping(self):
        cases = [
            ('recommendation', 'admin_user', 'jellyfin', {'id': 'target-uuid'}, 1),
            ('recommendation', 'technical_user', 'jellyfin', {'id': 'target-uuid'}, None),
            ('recommendation', 'matching_user', 'plex', {'id': 'plex-id'}, 1),
            ('discover', 'matching_user', 'jellyfin', None, 1),
            ('trakt_recommendations', 'matching_user', 'jellyfin', {'id': '1'}, 1),
        ]
        for job_type, mode, service, user, expected_id in cases:
            with self.subTest(job_type=job_type, mode=mode, service=service):
                db, request = await self._enqueue_with_identity(
                    {'job_type': job_type, 'seer_identity_mode': mode, 'owner_id': 1},
                    user, service=service,
                )
                self.assertEqual(db.enqueue_request.call_args.args[3].get('userId'), expected_id)
                request.assert_not_awaited()

    async def test_ownerless_job_still_maps_the_recommendation_target(self):
        db, _ = await self._enqueue_with_identity(
            {'job_type': 'recommendation', 'seer_identity_mode': 'matching_user'},
            {'id': 'target-uuid'}, response={'results': [
                {'id': 5, 'jellyfinUserId': 'target-uuid'},
            ]},
        )
        self.assertEqual(db.enqueue_request.call_args.args[3]['userId'], 5)

    async def test_missing_recommendation_target_uses_technical_identity(self):
        db, request = await self._enqueue_with_identity(
            {'job_type': 'recommendation', 'seer_identity_mode': 'matching_user', 'owner_id': 1},
            None,
        )
        self.assertNotIn('userId', db.enqueue_request.call_args.args[3])
        db.get_auth_user_by_id.assert_not_called()
        request.assert_not_awaited()

    async def test_returns_false_when_already_in_pending(self):
        client = _make_client()
        client.pending_requests.add(('movie', '123', None))
        result = await client.request_media('movie', {'id': 123})
        self.assertFalse(result)

    async def test_returns_false_when_already_in_db(self):
        client = _make_client(exclude_watched=True)
        with patch('api_service.services.seer.seer_client.DatabaseManager') as MockDB:
            MockDB.return_value.check_request_exists.return_value = True
            result = await client.request_media('movie', {'id': 456})
        self.assertFalse(result)

    async def test_enqueues_and_returns_true_for_new_request(self):
        client = _make_client(exclude_watched=True)
        user = {'id': 9, 'name': 'Alice'}
        with patch('api_service.services.seer.seer_client.DatabaseManager') as MockDB:
            MockDB.return_value.check_request_exists.return_value = False
            MockDB.return_value.enqueue_request.return_value = True
            result = await client.request_media('movie', {'id': 789}, user=user)
        self.assertTrue(result)
        self.assertIn(('movie', '789', 9), client.pending_requests)


class TestResolveJellyfinSeerUser(unittest.IsolatedAsyncioTestCase):

    async def test_paginates_and_normalizes_uuid_format(self):
        client = _make_client(session_token='technical-cookie')
        uuid = '01234567-89AB-CDEF-0123-456789ABCDEF'
        pages = [
            {'results': [{'id': index, 'jellyfinUserId': f'other-{index}'} for index in range(100)]},
            {'results': [{'id': 105, 'jellyfinUserId': uuid}]},
        ]
        with patch.object(client, '_make_request', AsyncMock(side_effect=pages)) as request:
            result = await client._resolve_jellyfin_seer_user_id(uuid.replace('-', '').lower())
            cached = await client._resolve_jellyfin_seer_user_id(uuid)

        self.assertEqual(result, 105)
        self.assertEqual(cached, 105)
        self.assertEqual(request.await_count, 2)
        self.assertEqual(request.call_args_list[0].args, ('GET', 'api/v1/user?take=100&skip=0'))
        self.assertEqual(request.call_args_list[1].args, ('GET', 'api/v1/user?take=100&skip=100'))
        for call in request.call_args_list:
            self.assertFalse(call.kwargs['use_cookie'])

    async def test_caches_matches_and_missing_users_separately(self):
        client = _make_client()
        users = {'results': [
            {'id': 5, 'jellyfinUserId': 'dave-uuid'},
            {'id': 7, 'jellyfinUserId': 'alice-uuid'},
        ]}
        with patch.object(client, '_make_request', AsyncMock(return_value=users)) as request:
            for user, expected in [('dave-uuid', 5), ('alice-uuid', 7), ('missing-uuid', None)] * 2:
                self.assertEqual(await client._resolve_jellyfin_seer_user_id(user), expected)
        self.assertEqual(request.await_count, 3)

    async def test_lookup_failure_falls_back_without_caching_failure(self):
        client = _make_client()
        with patch.object(client, '_make_request', AsyncMock(side_effect=[
            asyncio.TimeoutError(),
            {'results': [{'id': 5, 'jellyfinUserId': 'target-uuid'}]},
        ])):
            self.assertIsNone(await client._resolve_jellyfin_seer_user_id('target-uuid'))
            self.assertEqual(await client._resolve_jellyfin_seer_user_id('target-uuid'), 5)


# ---------------------------------------------------------------------------
# _fetch_server_defaults
# ---------------------------------------------------------------------------

class TestFetchServerDefaults(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_active_profile_from_matching_server(self):
        servers = [
            {'id': 0, 'isDefault': True, 'activeProfileId': 5, 'activeDirectory': '/movies',
             'profiles': [], 'rootFolders': []},
        ]
        with patch.object(self.client, 'get_radarr_servers', AsyncMock(return_value=servers)):
            result = await self.client._fetch_server_defaults('movie', server_id=0)
        self.assertEqual(result['profileId'], 5)
        self.assertEqual(result['rootFolder'], '/movies')

    async def test_falls_back_to_default_server_when_id_not_found(self):
        servers = [
            {'id': 1, 'isDefault': False, 'activeProfileId': 10, 'activeDirectory': '/other',
             'profiles': [], 'rootFolders': []},
            {'id': 2, 'isDefault': True, 'activeProfileId': 20, 'activeDirectory': '/default',
             'profiles': [], 'rootFolders': []},
        ]
        with patch.object(self.client, 'get_radarr_servers', AsyncMock(return_value=servers)):
            result = await self.client._fetch_server_defaults('movie', server_id=99)
        self.assertEqual(result['profileId'], 20)
        self.assertEqual(result['rootFolder'], '/default')

    async def test_uses_first_server_when_no_default_flag(self):
        servers = [
            {'id': 3, 'isDefault': False, 'activeProfileId': 7, 'activeDirectory': '/first',
             'profiles': [], 'rootFolders': []},
        ]
        with patch.object(self.client, 'get_radarr_servers', AsyncMock(return_value=servers)):
            result = await self.client._fetch_server_defaults('movie', server_id=99)
        self.assertEqual(result['profileId'], 7)
        self.assertEqual(result['rootFolder'], '/first')

    async def test_falls_back_to_first_profile_when_active_profile_is_none(self):
        servers = [
            {'id': 0, 'isDefault': True, 'activeProfileId': None, 'activeDirectory': None,
             'profiles': [{'id': 3, 'name': 'HD'}], 'rootFolders': [{'path': '/media'}]},
        ]
        with patch.object(self.client, 'get_radarr_servers', AsyncMock(return_value=servers)):
            result = await self.client._fetch_server_defaults('movie', server_id=0)
        self.assertEqual(result['profileId'], 3)
        self.assertEqual(result['rootFolder'], '/media')

    async def test_returns_empty_dict_when_no_servers(self):
        with patch.object(self.client, 'get_radarr_servers', AsyncMock(return_value=[])):
            result = await self.client._fetch_server_defaults('movie', server_id=0)
        self.assertEqual(result, {})

    async def test_returns_empty_dict_when_request_fails(self):
        with patch.object(self.client, 'get_radarr_servers', AsyncMock(return_value=None)):
            result = await self.client._fetch_server_defaults('movie', server_id=0)
        self.assertEqual(result, {})

    async def test_calls_sonarr_for_tv_media_type(self):
        servers = [
            {'id': 0, 'isDefault': True, 'activeProfileId': 2, 'activeDirectory': '/tv',
             'profiles': [], 'rootFolders': []},
        ]
        with patch.object(self.client, 'get_sonarr_servers', AsyncMock(return_value=servers)) as mock_sonarr, \
             patch.object(self.client, 'get_radarr_servers', AsyncMock()) as mock_radarr:
            result = await self.client._fetch_server_defaults('tv', server_id=0)
        mock_sonarr.assert_called_once()
        mock_radarr.assert_not_called()
        self.assertEqual(result['profileId'], 2)


class TestGetArrServers(unittest.IsolatedAsyncioTestCase):

    async def test_enriches_list_without_exposing_arr_credentials(self):
        client = _make_client(session_token='cookie')
        client._make_request = AsyncMock(side_effect=[
            [{'id': 7, 'name': 'TV'}],
            {'server': {'apiKey': 'secret', 'is4k': True, 'activeLanguageProfileId': 2},
             'profiles': [{'id': 1, 'name': 'HD'}], 'rootFolders': [{'path': '/tv'}]},
        ])

        servers = await client.get_sonarr_servers()

        self.assertTrue(servers[0]['is4k'])
        self.assertEqual(servers[0]['activeLanguageProfileId'], 2)
        self.assertNotIn('apiKey', servers[0])
        client._make_request.assert_any_await(
            'GET', 'api/v1/service/sonarr/7'
        )


# ---------------------------------------------------------------------------
# delete_media_file_by_tmdb
# ---------------------------------------------------------------------------

class TestDeleteMediaFile(unittest.IsolatedAsyncioTestCase):

    async def test_uses_api_key_not_selected_user_cookie(self):
        client = _make_client(session_token='user-cookie')
        response = _mock_response(204)
        session = MagicMock()
        session.delete = MagicMock(return_value=response)

        with patch.object(client, 'lookup_seer_media_id', AsyncMock(return_value=55)) as lookup, \
             patch.object(client, '_get_session', AsyncMock(return_value=session)):
            result = await client.delete_media_file_by_tmdb(123, 'movie')

        self.assertTrue(result)
        lookup.assert_awaited_once_with(123, 'movie', use_cookie=False)
        self.assertEqual(session.delete.call_args.kwargs['headers']['X-Api-Key'], 'fake_key')
        self.assertEqual(session.delete.call_args.kwargs['cookies'], {})


# ---------------------------------------------------------------------------
# submit_queued_request
# ---------------------------------------------------------------------------

class TestSubmitQueuedRequest(unittest.IsolatedAsyncioTestCase):

    def _valid_payload(self, **extra):
        """Return a minimal valid payload (profileId + rootFolder present)."""
        base = {
            'mediaType': 'movie',
            'mediaId': 101,
            'profileId': 1,
            'rootFolder': '/movies',
            '_source_id': 1,
            '_user_id': 2,
            '_rationale': 'test',
            '_is_anime': False,
        }
        base.update(extra)
        return base

    async def test_a_title_seer_already_has_counts_as_delivered(self):
        """A lost answer or a request made in Seer itself gives a 409: retrying can never succeed."""
        client = _make_client(seer_user_name=None, seer_password=None)
        conflict = _mock_response(409, {'message': 'Request for this media already exists.'})
        with patch.object(client, '_get_session', AsyncMock(return_value=_mock_session(conflict))), \
             patch('api_service.services.seer.seer_client.asyncio.sleep', AsyncMock()):
            self.assertIs(await client.submit_queued_request(self._valid_payload()), True)

    async def test_a_stale_conflict_does_not_hide_a_later_rejection(self):
        client = _make_client(seer_user_name=None, seer_password=None)
        client._last_status, client._last_error = 409, 'already exists'
        with patch.object(client, '_make_request', AsyncMock(return_value=None)):
            self.assertFalse(await client.submit_queued_request(self._valid_payload()))

    async def test_explicit_mapped_user_uses_api_key_without_local_login(self):
        client = _make_client(session_token='technical-cookie')
        payload = self._valid_payload(userId=5, _seer_identity_mode='matching_user')
        with patch.object(client, 'login', AsyncMock()) as login, \
             patch.object(client, '_make_request', AsyncMock(return_value={'id': 55})) as request:
            result = await client.submit_queued_request(payload)

        self.assertTrue(result)
        login.assert_not_awaited()
        self.assertEqual(request.call_args.args, ('POST', 'api/v1/request'))
        self.assertNotIn('userId', request.call_args.kwargs['data'])
        self.assertEqual(request.call_args.kwargs['api_user'], 5)
        self.assertFalse(request.call_args.kwargs['use_cookie'])

    async def test_unmapped_user_keeps_technical_user_authentication(self):
        client = _make_client(session_token='technical-cookie')
        with patch.object(client, 'login', AsyncMock()) as login, \
             patch.object(client, '_make_request', AsyncMock(return_value={'id': 55})) as request:
            result = await client.submit_queued_request(
                self._valid_payload(_seer_identity_mode='matching_user'))

        self.assertTrue(result)
        login.assert_awaited_once()
        self.assertTrue(request.call_args.kwargs['use_cookie'])

    async def test_strips_private_keys_and_returns_remote_response_on_success(self):
        client = _make_client(session_token='tok')
        payload = self._valid_payload()
        with patch.object(client, 'login', AsyncMock()) as mock_login, \
             patch.object(client, '_make_request', AsyncMock(return_value={'id': 55})) as mock_req:
            result = await client.submit_queued_request(payload)

        self.assertEqual(result, {'id': 55})
        mock_login.assert_awaited_once()
        sent_data = mock_req.call_args[1]['data']
        for key in sent_data:
            self.assertFalse(key.startswith('_'), f"Private key {key!r} was not stripped")

    async def test_logs_in_before_submit_when_no_session_token(self):
        client = _make_client(session_token=None)
        payload = self._valid_payload()

        async def login():
            client.session_token = 'fresh-token'

        with patch.object(client, 'login', AsyncMock(side_effect=login)) as mock_login, \
             patch.object(client, '_make_request', AsyncMock(return_value={'id': 55})) as mock_req:
            result = await client.submit_queued_request(payload)

        self.assertTrue(result)
        mock_login.assert_awaited_once()
        self.assertTrue(mock_req.call_args.kwargs['use_cookie'])

    async def test_refreshes_login_before_submit_when_session_token_exists(self):
        client = _make_client(session_token='stale-token')
        payload = self._valid_payload()

        async def login():
            client.session_token = 'fresh-token'

        with patch.object(client, 'login', AsyncMock(side_effect=login)) as mock_login, \
             patch.object(client, '_make_request', AsyncMock(return_value={'id': 55})) as mock_req:
            result = await client.submit_queued_request(payload)

        self.assertTrue(result)
        mock_login.assert_awaited_once()
        self.assertTrue(mock_req.call_args.kwargs['use_cookie'])
        self.assertEqual(client.session_token, 'fresh-token')

    async def test_retries_once_as_configured_user_on_transient_permission_error(self):
        client = _make_client(session_token='user-token')
        with patch.object(client, 'login', AsyncMock()), \
             patch('api_service.services.seer.seer_client.asyncio.sleep', AsyncMock()) as mock_sleep, \
             patch.object(
                 client, '_make_request',
                 AsyncMock(side_effect=[SeerPermissionError('permission denied'), {'id': 55}]),
             ) as mock_req:
            result = await client.submit_queued_request(self._valid_payload())

        self.assertTrue(result)
        self.assertEqual(mock_req.await_count, 2)
        for call in mock_req.call_args_list:
            self.assertTrue(call.kwargs['use_cookie'], "request must stay on the configured user")
        mock_sleep.assert_awaited_once_with(client.PERMISSION_RETRY_DELAY)

    async def test_does_not_fallback_to_api_key_when_configured_user_lacks_permission(self):
        client = _make_client(session_token='user-token')
        with patch.object(client, 'login', AsyncMock()), \
             patch('api_service.services.seer.seer_client.asyncio.sleep', AsyncMock()), \
             patch.object(
                 client, '_make_request',
                 AsyncMock(side_effect=[
                     SeerPermissionError('permission denied'),
                      SeerPermissionError('permission denied'),
                 ]),
             ) as mock_req:
            result = await client.submit_queued_request(self._valid_payload())

        self.assertFalse(result)
        self.assertEqual(mock_req.await_count, 2)
        self.assertTrue(mock_req.call_args_list[0].kwargs['use_cookie'])
        self.assertTrue(mock_req.call_args_list[1].kwargs['use_cookie'])

    async def test_returns_false_when_configured_user_login_fails(self):
        client = _make_client(session_token='stale-token')

        async def login():
            client.session_token = None

        with patch.object(client, 'login', AsyncMock(side_effect=login)) as mock_login, \
             patch.object(client, '_make_request', AsyncMock()) as mock_req:
            result = await client.submit_queued_request(self._valid_payload())

        self.assertFalse(result)
        mock_login.assert_awaited_once()
        mock_req.assert_not_awaited()

    async def test_returns_false_on_failure_response(self):
        client = _make_client(session_token='tok')
        with patch.object(client, 'login', AsyncMock()), \
             patch.object(client, '_make_request', AsyncMock(return_value=None)), \
             patch.object(client, '_fetch_server_defaults', AsyncMock(return_value={'profileId': 1, 'rootFolder': '/movies'})):
            result = await client.submit_queued_request({'mediaType': 'movie', 'mediaId': 1})
        self.assertFalse(result)

    async def test_fetches_defaults_and_succeeds_when_profile_id_missing(self):
        client = _make_client(session_token='tok')
        payload = {'mediaType': 'movie', 'mediaId': 200, 'serverId': 0}
        defaults = {'profileId': 3, 'rootFolder': '/movies'}
        with patch.object(client, '_fetch_server_defaults', AsyncMock(return_value=defaults)), \
             patch.object(client, 'login', AsyncMock()), \
             patch.object(client, '_make_request', AsyncMock(return_value={'id': 200})):
            result = await client.submit_queued_request(payload)
        self.assertTrue(result)

    async def test_returns_false_when_profile_id_missing_after_fallback(self):
        client = _make_client()
        payload = {'mediaType': 'movie', 'mediaId': 300, 'serverId': 0}
        # Fallback returns rootFolder but not profileId
        with patch.object(client, '_fetch_server_defaults', AsyncMock(return_value={'rootFolder': '/movies'})):
            result = await client.submit_queued_request(payload)
        self.assertFalse(result)

    async def test_returns_false_when_root_folder_missing_after_fallback(self):
        client = _make_client()
        payload = {'mediaType': 'movie', 'mediaId': 300, 'profileId': 1}
        # Fallback returns profileId but not rootFolder
        with patch.object(client, '_fetch_server_defaults', AsyncMock(return_value={'profileId': 1})):
            result = await client.submit_queued_request(payload)
        self.assertFalse(result)

    async def test_returns_false_on_error_response(self):
        client = _make_client(session_token='tok')
        with patch.object(client, 'login', AsyncMock()), \
             patch.object(client, '_make_request', AsyncMock(return_value={'error': 'Bad Request'})):
            result = await client.submit_queued_request(self._valid_payload())
        self.assertFalse(result)

    async def test_no_fallback_fetch_when_profile_already_present(self):
        """_fetch_server_defaults must not be called when profileId and rootFolder are set."""
        client = _make_client(session_token='tok')
        with patch.object(client, '_fetch_server_defaults', AsyncMock()) as mock_fallback, \
             patch.object(client, 'login', AsyncMock()), \
             patch.object(client, '_make_request', AsyncMock(return_value={'id': 1})):
            await client.submit_queued_request(self._valid_payload())
        mock_fallback.assert_not_called()


if __name__ == '__main__':
    unittest.main()


class TestGetArrServersEnrichment(unittest.IsolatedAsyncioTestCase):
    """Profiles and root folders must arrive with the API key alone.

    Before, enrichment only ran with a session cookie, so an API-key-only
    setup got servers with empty profile lists and nothing to choose from.
    """

    async def _servers(self, session_token):
        client = _make_client(session_token=session_token)
        responses = {
            "api/v1/service/radarr": [{"id": 0, "name": "Radarr", "is4k": False}],
            "api/v1/service/radarr/0": {
                "server": {"activeProfileId": 7, "apiKey": "must-not-leak"},
                "profiles": [{"id": 7, "name": "HD"}],
                "rootFolders": [{"id": 1, "path": "/movies"}],
            },
        }
        calls = []

        async def request(method, endpoint, data=None, use_cookie=False, **kwargs):
            calls.append((endpoint, use_cookie))
            return responses.get(endpoint)

        with patch.object(client, '_make_request', side_effect=request):
            return await client.get_radarr_servers(), calls

    async def test_api_key_alone_gets_profiles_and_root_folders(self):
        servers, calls = await self._servers(session_token=None)
        self.assertEqual(servers[0]["profiles"], [{"id": 7, "name": "HD"}])
        self.assertEqual(servers[0]["rootFolders"], [{"id": 1, "path": "/movies"}])
        self.assertIn(("api/v1/service/radarr/0", False), calls)

    async def test_api_key_is_used_even_with_a_cookie(self):
        # The cookie user is usually not an admin and gets a 403 here.
        servers, calls = await self._servers(session_token="tok")
        self.assertIn(("api/v1/service/radarr/0", False), calls)
        self.assertEqual(len(servers[0]["profiles"]), 1)

    async def test_server_secrets_are_not_copied(self):
        servers, _ = await self._servers(session_token=None)
        self.assertNotIn("apiKey", servers[0])
        self.assertEqual(servers[0]["activeProfileId"], 7)
