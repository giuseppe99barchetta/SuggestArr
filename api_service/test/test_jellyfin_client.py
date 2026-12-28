"""
Tests for JellyfinClient.

Covers:
- get_all_users(): success, HTTP error, network error
- get_libraries(): success, HTTP error, network error
- get_all_library_items(): movie/tv buckets, missing tmdb_id, non-Movie/Series items,
  auto-fetch libraries when unconfigured, no libraries, HTTP error, network error
- get_recent_items(): success, series deduplication, max_content_fetch cap,
  EnableUserData param,
  404 fallback trigger, empty result, network error
- _fallback_recent_items(): success, HTTP failure, exception, EnableUserData param
- init_existing_content(): delegates to get_all_library_items
"""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from api_service.exceptions.api_exceptions import LibraryUnreadError
from api_service.services.jellyfin.jellyfin_client import JellyfinClient, RECENT_ITEMS_CONCURRENCY


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_client(libraries=None, max_content=5):
    """Return a JellyfinClient with minimal required args."""
    return JellyfinClient(
        api_url='http://jellyfin.local',
        token='fake_token',
        max_content=max_content,
        library_ids=libraries,
    )


def _mock_response(status=200, json_data=None, text_data=''):
    """Build a reusable aiohttp response context-manager mock."""
    resp = AsyncMock()
    resp.status = status
    resp.json = AsyncMock(return_value=json_data or {})
    resp.text = AsyncMock(return_value=text_data)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


def _mock_session(response):
    """Build a mock session whose .get() returns *response*."""
    session = MagicMock()
    session.get = MagicMock(return_value=response)
    return session


# ---------------------------------------------------------------------------
# get_all_users
# ---------------------------------------------------------------------------

class TestGetAllUsers(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_user_list_on_success(self):
        payload = [
            {'Id': 'u1', 'Name': 'Alice', 'Policy': {'IsAdministrator': True}},
            {'Id': 'u2', 'Name': 'Bob',   'Policy': {'IsAdministrator': False}},
        ]
        session = _mock_session(_mock_response(200, payload))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()

        self.assertEqual(len(result), 2)
        self.assertEqual(result[0], {'id': 'u1', 'name': 'Alice', 'policy': {'IsAdministrator': True}})
        self.assertEqual(result[1], {'id': 'u2', 'name': 'Bob',   'policy': {'IsAdministrator': False}})

    async def test_returns_empty_list_on_http_error(self):
        session = _mock_session(_mock_response(401))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()
        self.assertEqual(result, [])

    async def test_returns_empty_list_on_client_error(self):
        import aiohttp
        session = MagicMock()
        session.get = MagicMock(side_effect=aiohttp.ClientError('refused'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()
        self.assertEqual(result, [])


# ---------------------------------------------------------------------------
# get_libraries
# ---------------------------------------------------------------------------

class TestGetLibraries(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_libraries_on_success(self):
        payload = [
            {'ItemId': 'lib1', 'Name': 'Movies'},
            {'ItemId': 'lib2', 'Name': 'TV Shows'},
        ]
        session = _mock_session(_mock_response(200, payload))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()

        self.assertEqual(result, payload)

    async def test_returns_none_on_http_error(self):
        session = _mock_session(_mock_response(403))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()
        self.assertIsNone(result)

    async def test_returns_none_on_client_error(self):
        import aiohttp
        session = MagicMock()
        session.get = MagicMock(side_effect=aiohttp.ClientError('timeout'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()
        self.assertIsNone(result)

    async def get_libraries(self):
        session = await self._get_session()
        url = f"{self.api_url}/Library/VirtualFolders"
    
        # First attempt: legacy Jellyfin auth
        headers = {
            "X-Emby-Token": self.api_token
        }
    
        response = await session.get(url, headers=headers)
    
        if response.status == 401:
            # Retry with MediaBrowser Authorization header
            headers = {
                "Authorization": f'MediaBrowser Token="{self.api_token}"'
            }
            response = await session.get(url, headers=headers)
    
        if response.status != 200:
            text = await response.text()
            raise Exception(f"Failed to get libraries: {response.status} - {text}")
    
        return await response.json()

    async def test_retries_all_methods_and_succeeds_with_api_key_query_param(self):
        payload = [{'ItemId': 'lib2', 'Name': 'TV'}]
        responses = [
            _mock_response(401, text_data='unauthorized method1'),
            _mock_response(401, text_data='unauthorized method2'),
            _mock_response(200, payload),
        ]

        session = MagicMock()
        session.get = MagicMock(side_effect=responses)

        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()

        self.assertEqual(result, payload)
        self.assertEqual(session.get.call_count, 3)

        third_call = session.get.call_args_list[2]
        self.assertIsNone(third_call.kwargs.get('headers'))
        self.assertEqual(third_call.kwargs.get('params'), {'api_key': 'fake_token'})

    async def test_returns_none_when_all_auth_methods_fail_after_401(self):
        # VirtualFolders and MediaFolders fallback each try 3 auth methods.
        auth_failures = [
            _mock_response(401, text_data='unauthorized method1'),
            _mock_response(401, text_data='unauthorized method2'),
            _mock_response(401, text_data='unauthorized method3'),
        ]
        responses = auth_failures + auth_failures

        session = MagicMock()
        session.get = MagicMock(side_effect=responses)

        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()

        self.assertIsNone(result)
        self.assertEqual(session.get.call_count, 6)


# ---------------------------------------------------------------------------
# get_all_library_items
# ---------------------------------------------------------------------------

class TestGetAllLibraryItems(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.libraries = [
            {'id': 'lib1', 'name': 'Movies'},
            {'id': 'lib2', 'name': 'TV'},
        ]
        self.client = _make_client(libraries=self.libraries)
        users = [
            {'id': 'u2', 'name': 'Bob',   'policy': {'IsAdministrator': False}},
            {'id': 'u1', 'name': 'Alice', 'policy': {'IsAdministrator': True}},
        ]
        patcher = patch.object(self.client, 'get_all_users', AsyncMock(return_value=users))
        self.mock_get_all_users = patcher.start()
        self.addCleanup(patcher.stop)

    async def test_queries_items_scoped_to_admin_user(self):
        """/Items must include userId, otherwise Jellyfin returns a partial library (#527)."""
        session = _mock_session(_mock_response(200, {'Items': []}))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client.get_all_library_items()

        for call in session.get.call_args_list:
            self.assertEqual(call.kwargs['params']['userId'], 'u1')

    async def test_falls_back_to_first_user_when_no_admin(self):
        self.mock_get_all_users.return_value = [
            {'id': 'u3', 'name': 'Carol', 'policy': {'IsAdministrator': False}},
        ]
        session = _mock_session(_mock_response(200, {'Items': []}))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client.get_all_library_items()

        self.assertEqual(session.get.call_args.kwargs['params']['userId'], 'u3')

    async def test_omits_user_id_when_no_users_available(self):
        self.mock_get_all_users.return_value = []
        session = _mock_session(_mock_response(200, {'Items': []}))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client.get_all_library_items()

        self.assertNotIn('userId', session.get.call_args.kwargs['params'])

    async def test_library_inventory_includes_collection_members(self):
        self.client.libraries = [{'id': 'lib1', 'name': 'Movies'}]
        movies = [
            {'Type': 'Movie', 'ProviderIds': {'Tmdb': '101'}},
            {'Type': 'Movie', 'ProviderIds': {'Tmdb': '102'}},
        ]

        def get_items(url, **kwargs):
            params = kwargs['params']
            self.assertEqual(params['CollapseBoxSetItems'], 'false')
            self.assertEqual(params['ParentID'], 'lib1')
            self.assertEqual(params['IncludeItemTypes'], 'Movie,Series')
            self.assertEqual(params['Fields'], 'ProviderIds')
            return _mock_response(200, {'Items': movies})

        session = MagicMock()
        session.get.side_effect = get_items
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client.init_existing_content()

        self.assertEqual(
            [item['tmdb_id'] for item in self.client.existing_content['movie']],
            ['101', '102'],
        )
        self.assertEqual(session.get.call_args.kwargs['params']['userId'], 'u1')

    async def test_user_lookup_is_cached(self):
        session = _mock_session(_mock_response(200, {'Items': []}))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client.get_all_library_items()
            await self.client.get_all_library_items()

        self.mock_get_all_users.assert_awaited_once()

    async def test_buckets_movies_and_tv_series(self):
        items_payload = {
            'Items': [
                {'Type': 'Movie',  'ProviderIds': {'Tmdb': '101'}, 'Name': 'Film A'},
                {'Type': 'Series', 'ProviderIds': {'Tmdb': '202'}, 'Name': 'Show B'},
            ]
        }
        resp = _mock_response(200, items_payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_library_items()

        # Both libraries return same payload → 2 movies and 2 tv (one per lib)
        self.assertEqual(len(result['movie']), 2)
        self.assertEqual(len(result['tv']), 2)
        self.assertEqual(result['movie'][0]['tmdb_id'], '101')
        self.assertEqual(result['tv'][0]['tmdb_id'], '202')

    async def test_skips_items_without_tmdb_id(self):
        items_payload = {
            'Items': [
                {'Type': 'Movie', 'ProviderIds': {}, 'Name': 'No TMDB'},
                {'Type': 'Movie', 'ProviderIds': {'Tmdb': '999'}, 'Name': 'Has TMDB'},
            ]
        }
        self.client.libraries = [{'id': 'lib1', 'name': 'Movies'}]
        resp = _mock_response(200, items_payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_library_items()

        self.assertEqual(len(result['movie']), 1)
        self.assertEqual(result['movie'][0]['tmdb_id'], '999')

    async def test_skips_episode_type_items(self):
        """Episodes come through the Items API but must be excluded from the buckets."""
        items_payload = {
            'Items': [
                {'Type': 'Episode', 'ProviderIds': {'Tmdb': '111'}, 'Name': 'Ep 1'},
                {'Type': 'Movie',   'ProviderIds': {'Tmdb': '222'}, 'Name': 'Movie X'},
            ]
        }
        self.client.libraries = [{'id': 'lib1', 'name': 'Mixed'}]
        resp = _mock_response(200, items_payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_library_items()

        self.assertEqual(len(result['movie']), 1)
        self.assertEqual(len(result['tv']), 0)

    async def test_auto_fetches_libraries_when_not_configured(self):
        """When libraries=None the client should call get_libraries() first."""
        raw_libs = [
            {'ItemId': 'libA', 'Name': 'Films'},
        ]
        items_payload = {'Items': [
            {'Type': 'Movie', 'ProviderIds': {'Tmdb': '500'}, 'Name': 'Auto Movie'},
        ]}

        self.client.libraries = None

        # First call → get_libraries; subsequent call → library items
        responses = iter([
            _mock_response(200, raw_libs),     # get_libraries
            _mock_response(200, items_payload), # get_all_library_items for libA
        ])

        def get_side_effect(*args, **kwargs):
            return next(responses)

        session = MagicMock()
        session.get = MagicMock(side_effect=get_side_effect)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_library_items()

        self.assertEqual(len(result['movie']), 1)
        self.assertEqual(self.client.libraries, [{'id': 'libA', 'name': 'Films'}])

    async def test_returns_none_when_no_libraries(self):
        self.client.libraries = []
        with patch.object(self.client, 'get_libraries', AsyncMock(return_value=[])):
            result = await self.client.get_all_library_items()
        self.assertIsNone(result)

    async def test_reports_a_library_that_answers_an_error(self):
        """One failed library is reported; the others are still processed."""
        responses = iter([
            _mock_response(500),                                          # lib1 fails
            _mock_response(200, {'Items': [
                {'Type': 'Movie', 'ProviderIds': {'Tmdb': '777'}, 'Name': 'OK Movie'},
            ]}),                                                          # lib2 succeeds
        ])

        def get_side_effect(*args, **kwargs):
            return next(responses)

        session = MagicMock()
        session.get = MagicMock(side_effect=get_side_effect)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            with self.assertRaises(LibraryUnreadError) as raised:
                await self.client.get_all_library_items()

        self.assertEqual(len(raised.exception.content['movie']), 1)

    async def test_reports_a_library_with_a_client_error(self):
        import aiohttp
        responses = iter([
            aiohttp.ClientError('network down'),                          # lib1 raises
            _mock_response(200, {'Items': [
                {'Type': 'Series', 'ProviderIds': {'Tmdb': '888'}, 'Name': 'Good Show'},
            ]}),                                                          # lib2 ok
        ])

        def get_side_effect(*args, **kwargs):
            r = next(responses)
            if isinstance(r, Exception):
                raise r
            return r

        session = MagicMock()
        session.get = MagicMock(side_effect=get_side_effect)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            with self.assertRaises(LibraryUnreadError) as raised:
                await self.client.get_all_library_items()

        self.assertEqual(len(raised.exception.content['tv']), 1)


# ---------------------------------------------------------------------------
# get_recent_items
# ---------------------------------------------------------------------------

class TestGetRecentItems(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.libraries = [{'id': 'lib1', 'name': 'Movies'}]
        self.client = _make_client(libraries=self.libraries, max_content=5)
        self.user = {'id': 'user1', 'name': 'Alice'}

    async def test_returns_movies_for_user(self):
        items_payload = {'Items': [
            {'Type': 'Movie', 'Name': 'Inception', 'ProviderIds': {'Imdb': 'tt1375666'}},
            {'Type': 'Movie', 'Name': 'Interstellar', 'ProviderIds': {'Imdb': 'tt0816692'}},
        ]}
        resp = _mock_response(200, items_payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_recent_items(self.user)

        self.assertIn('Movies', result)
        self.assertEqual(len(result['Movies']), 2)

    async def test_normalizes_string_max_content_for_recent_items_request_limit(self):
        client = _make_client(libraries=self.libraries, max_content='10')
        session = _mock_session(_mock_response(200, {'Items': []}))

        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            await client.get_recent_items(self.user)

        params = session.get.call_args.kwargs['params']
        self.assertEqual(client.max_content_fetch, 10)
        self.assertEqual(params['Limit'], 100)
        self.assertIsInstance(params['Limit'], int)

    async def test_requests_user_data_via_enable_user_data(self):
        """User data must be requested with EnableUserData, not via Fields.

        UserData is not an ItemFields value, so naming it in Fields requests
        nothing; the seed date silently falls back to PremiereDate on any
        server that does not return user data by default.
        """
        resp = _mock_response(200, {'Items': []})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client.get_recent_items(self.user)

        params = session.get.call_args.kwargs['params']
        self.assertEqual(params['EnableUserData'], 'true')
        self.assertNotIn('UserData', params['Fields'])

    async def test_deduplicates_episodes_by_series_name(self):
        """Multiple episodes from the same series should count as one entry."""
        items_payload = {'Items': [
            {'Type': 'Episode', 'SeriesName': 'Breaking Bad', 'ProviderIds': {}},
            {'Type': 'Episode', 'SeriesName': 'Breaking Bad', 'ProviderIds': {}},  # duplicate
            {'Type': 'Episode', 'SeriesName': 'Chernobyl',    'ProviderIds': {}},
        ]}
        resp = _mock_response(200, items_payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_recent_items(self.user)

        self.assertEqual(len(result['Movies']), 2)  # Breaking Bad + Chernobyl

    async def test_respects_max_content_fetch(self):
        self.client.max_content_fetch = 2
        items_payload = {'Items': [
            {'Type': 'Movie', 'Name': f'Movie {i}', 'ProviderIds': {}} for i in range(10)
        ]}
        resp = _mock_response(200, items_payload)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_recent_items(self.user)

        self.assertEqual(len(result['Movies']), 2)

    async def test_triggers_fallback_on_404(self):
        fallback_items = [
            {'Type': 'Movie', 'Name': 'Fallback Movie', 'ProviderIds': {}}
        ]
        resp_404 = _mock_response(404, text_data='not found')
        session = _mock_session(resp_404)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)), \
             patch.object(self.client, '_fallback_recent_items',
                          AsyncMock(return_value=fallback_items)) as mock_fallback:
            result = await self.client.get_recent_items(self.user)

        mock_fallback.assert_awaited_once()
        self.assertEqual(result['Movies'], fallback_items)

    async def test_returns_none_when_all_libraries_fail(self):
        resp = _mock_response(500)
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_recent_items(self.user)

        self.assertIsNone(result)

    async def test_handles_client_error_per_library(self):
        import aiohttp
        session = MagicMock()
        session.get = MagicMock(side_effect=aiohttp.ClientError('timeout'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_recent_items(self.user)

        self.assertIsNone(result)

    async def test_fetches_libraries_concurrently_with_a_limit(self):
        self.client.libraries = [{'id': str(i), 'name': str(i)} for i in range(8)]
        batch_started = asyncio.Event()
        release = asyncio.Event()
        active, peak = 0, 0

        async def payload():
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == RECENT_ITEMS_CONCURRENCY:
                batch_started.set()
            try:
                await release.wait()
                return {'Items': [{'Type': 'Movie', 'Name': 'A movie'}]}
            finally:
                active -= 1

        def response(*args, **kwargs):
            result = _mock_response(200)
            result.json = AsyncMock(side_effect=payload)
            return result

        session = MagicMock()
        session.get.side_effect = response
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            task = asyncio.create_task(self.client.get_recent_items(self.user))
            try:
                await asyncio.wait_for(batch_started.wait(), timeout=1)
                self.assertEqual(session.get.call_count, RECENT_ITEMS_CONCURRENCY)
                release.set()
                result = await asyncio.wait_for(task, timeout=1)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(peak, RECENT_ITEMS_CONCURRENCY)
        self.assertEqual(active, 0)
        self.assertEqual(list(result), [str(i) for i in range(8)])
        for call in session.get.call_args_list:
            self.assertEqual(call.args[0], f'{self.client.api_url}/Users/user1/Items')

    async def test_invalid_items_in_one_library_do_not_discard_other_libraries(self):
        self.client.libraries = [{'id': 'invalid', 'name': 'Invalid'}, {'id': 'valid', 'name': 'Valid'}]
        session = MagicMock()
        session.get.side_effect = [
            _mock_response(200, {'Items': [{'Name': 'Missing type'}]}),
            _mock_response(200, {'Items': [{'Type': 'Movie', 'Name': 'A movie'}]}),
        ]
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_recent_items(self.user)
        self.assertEqual(result, {'Valid': [{'Type': 'Movie', 'Name': 'A movie'}]})

    async def test_deduplicates_in_library_order_when_responses_finish_out_of_order(self):
        self.client.libraries = [{'id': 'first', 'name': 'First'}, {'id': 'second', 'name': 'Second'}]
        second_finished = asyncio.Event()

        async def first_payload():
            await second_finished.wait()
            return {'Items': [{'Type': 'Episode', 'SeriesName': 'Shared series', 'Name': 'First episode'}]}

        async def second_payload():
            second_finished.set()
            return {'Items': [{'Type': 'Episode', 'SeriesName': 'Shared series', 'Name': 'Second episode'}]}

        first, second = _mock_response(200), _mock_response(200)
        first.json = AsyncMock(side_effect=first_payload)
        second.json = AsyncMock(side_effect=second_payload)
        session = MagicMock()
        session.get.side_effect = [first, second]
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await asyncio.wait_for(self.client.get_recent_items(self.user), timeout=1)
        self.assertEqual(result['First'][0]['Name'], 'First episode')
        self.assertEqual(result['Second'], [])

    async def test_cancelling_history_fetch_cancels_in_flight_library_requests(self):
        self.client.libraries = [{'id': str(i), 'name': str(i)} for i in range(8)]
        batch_started = asyncio.Event()
        active = 0

        async def payload():
            nonlocal active
            active += 1
            if active == RECENT_ITEMS_CONCURRENCY:
                batch_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                active -= 1

        def response(*args, **kwargs):
            result = _mock_response(200)
            result.json = AsyncMock(side_effect=payload)
            return result

        session = MagicMock()
        session.get.side_effect = response
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            task = asyncio.create_task(self.client.get_recent_items(self.user))
            try:
                await asyncio.wait_for(batch_started.wait(), timeout=1)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(active, 0)
        self.assertEqual(session.get.call_count, RECENT_ITEMS_CONCURRENCY)


# ---------------------------------------------------------------------------
# _fallback_recent_items
# ---------------------------------------------------------------------------

class TestFallbackRecentItems(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_items_on_success(self):
        items = [{'Type': 'Movie', 'Name': 'Fallback Film', 'ProviderIds': {}}]
        resp = _mock_response(200, {'Items': items})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client._fallback_recent_items('u1', 'Alice', 'lib1', 'Movies')

        self.assertEqual(result, items)

    async def test_normalizes_string_max_content_for_fallback_request_limit(self):
        client = _make_client(max_content='10')
        session = _mock_session(_mock_response(200, {'Items': []}))

        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            await client._fallback_recent_items('u1', 'Alice', 'lib1', 'Movies')

        params = session.get.call_args.kwargs['params']
        self.assertEqual(client.max_content_fetch, 10)
        self.assertEqual(params['Limit'], 100)
        self.assertIsInstance(params['Limit'], int)

    async def test_requests_user_data_via_enable_user_data(self):
        """The 404 fallback must request user data the same way."""
        resp = _mock_response(200, {'Items': []})
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client._fallback_recent_items('u1', 'Alice', 'lib1', 'Movies')

        params = session.get.call_args.kwargs['params']
        self.assertEqual(params['EnableUserData'], 'true')
        self.assertNotIn('UserData', params['Fields'])

    async def test_returns_none_on_http_failure(self):
        resp = _mock_response(403, text_data='forbidden')
        session = _mock_session(resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client._fallback_recent_items('u1', 'Alice', 'lib1', 'Movies')

        self.assertIsNone(result)

    async def test_returns_none_on_exception(self):
        session = MagicMock()
        session.get = MagicMock(side_effect=Exception('unexpected'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client._fallback_recent_items('u1', 'Alice', 'lib1', 'Movies')

        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# get_series_provider_ids
# ---------------------------------------------------------------------------

class TestGetSeriesProviderIds(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_parent_series_provider_ids(self):
        resp = _mock_response(200, {
            'Items': [{'ProviderIds': {'Tmdb': '1418'}}],
        })
        session = _mock_session(resp)

        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_series_provider_ids('series-1')

        self.assertEqual(result, {'Tmdb': '1418'})
        session.get.assert_called_once()
        call = session.get.call_args
        self.assertEqual(call.args[0], 'http://jellyfin.local/Items')
        self.assertEqual(call.kwargs.get('params'), {'Fields': 'ProviderIds', 'Ids': 'series-1'})

    async def test_uses_cache_for_repeated_series_lookup(self):
        resp = _mock_response(200, {'ProviderIds': {'Tmdb': '1418'}})
        session = _mock_session(resp)

        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            first = await self.client.get_series_provider_ids('series-1')
            second = await self.client.get_series_provider_ids('series-1')

        self.assertEqual(first, second)
        session.get.assert_called_once()

    async def test_returns_empty_dict_on_http_error(self):
        session = _mock_session(_mock_response(404))

        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_series_provider_ids('missing-series')

        self.assertEqual(result, {})


# ---------------------------------------------------------------------------
# init_existing_content
# ---------------------------------------------------------------------------

class TestInitExistingContent(unittest.IsolatedAsyncioTestCase):

    async def test_populates_existing_content(self):
        client = _make_client()
        expected = {'movie': [{'tmdb_id': '1'}], 'tv': []}
        with patch.object(client, 'get_all_library_items', AsyncMock(return_value=expected)):
            await client.init_existing_content()

        self.assertEqual(client.existing_content, expected)

    async def test_existing_content_is_none_when_no_libraries(self):
        client = _make_client()
        with patch.object(client, 'get_all_library_items', AsyncMock(return_value=None)):
            await client.init_existing_content()

        self.assertIsNone(client.existing_content)


if __name__ == '__main__':
    unittest.main()


class TestRotationPool(unittest.IsolatedAsyncioTestCase):
    """AI history rotation needs a wider pool than max_content to draw from."""

    async def _run(self, rotate, max_content=10, total=150):
        client = _make_client(libraries=[{'id': 'lib1', 'name': 'Movies'}], max_content=max_content)
        client.rotate_history = rotate
        items = [{'Type': 'Movie', 'Name': f'M{i}', 'ProviderIds': {}} for i in range(total)]
        session = _mock_session(_mock_response(200, {'Items': items}))
        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            result = await client.get_recent_items({'id': 'user1', 'name': 'Alice'})
        return result['Movies'], session.get.call_args.kwargs['params']['Limit']

    async def test_without_rotation_keeps_only_max_content(self):
        movies, limit = await self._run(False)
        self.assertEqual((len(movies), limit), (10, 100))

    async def test_rotation_keeps_a_wider_pool_without_a_bigger_request(self):
        movies, limit = await self._run(True)
        self.assertEqual((len(movies), limit), (100, 100))

    async def test_rotation_pool_is_capped(self):
        movies, limit = await self._run(True, max_content=80, total=500)
        self.assertEqual((len(movies), limit), (200, 400))
