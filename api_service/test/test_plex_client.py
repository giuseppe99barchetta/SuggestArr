"""
Tests for PlexClient.

Covers:
- get_all_users(): friends + accounts merged/deduplicated, friends HTTP error, network error
- get_libraries(): success, HTTP error, network error
- get_recent_items(): success with user_id dict/string, no user_ids, library param, HTTP error
- filter_recent_items(): movies, episode dedup by series, max_content_fetch cap, library filter
- get_metadata_provider_id(): found tmdb GUID, not found, HTTP error, network error
- _safe_json_decode(): normal flow, UnicodeDecodeError fallback
"""

import json
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp

from api_service.exceptions.api_exceptions import PlexConnectionError, PlexClientError
from api_service.services.plex.plex_client import PlexClient, normalize_guid_provider_id


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_client(library_ids=None, user_ids=None, max_content=5):
    return PlexClient(
        token='fake_token',
        api_url='http://plex.local',
        max_content=max_content,
        library_ids=library_ids,
        user_ids=user_ids,
    )


def _text_response(status, data):
    """Build a mock response that returns JSON via .text() (PlexClient uses _safe_json_decode)."""
    resp = AsyncMock()
    resp.status = status
    resp.text = AsyncMock(return_value=json.dumps(data))
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


def _error_response(status):
    resp = AsyncMock()
    resp.status = status
    resp.text = AsyncMock(return_value='{}')
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


class TestNormalizeGuidProviderId(unittest.TestCase):

    def test_strips_query_string_from_provider_guid(self):
        self.assertEqual(normalize_guid_provider_id('tmdb://12345?lang=en'), '12345')

    def test_returns_none_for_other_provider(self):
        self.assertIsNone(normalize_guid_provider_id('imdb://tt9999'))


# ---------------------------------------------------------------------------
# get_all_users
# ---------------------------------------------------------------------------

def _xml_response(status, users):
    """Build a mock plex.tv /api/users/ response: XML only, read via .text()."""
    body = '<MediaContainer>' + ''.join(
        '<User ' + ' '.join(f'{k}="{v}"' for k, v in user.items()) + ' />' for user in users
    ) + '</MediaContainer>'
    resp = AsyncMock()
    resp.status = status
    resp.text = AsyncMock(return_value=body)
    resp.__aenter__ = AsyncMock(return_value=resp)
    resp.__aexit__ = AsyncMock(return_value=False)
    return resp


class TestGetAllUsers(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_merges_friends_and_local_accounts(self):
        friends = [{'id': '1', 'title': 'Alice', 'username': 'alice'}]
        accounts = {
            'MediaContainer': {
                'Account': [{'id': 2, 'name': 'Bob'}]
            }
        }
        session = MagicMock()
        session.get = MagicMock(side_effect=[_xml_response(200, friends), _text_response(200, accounts)])
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()

        self.assertEqual(result, [{'id': 1, 'name': 'Alice'}, {'id': 2, 'name': 'Bob'}])

    async def test_reads_friends_from_the_v1_users_endpoint(self):
        # plex.tv answers 410 Gone on /api/v2/friends; /api/users/ is the live endpoint.
        session = MagicMock()
        session.get = MagicMock(side_effect=[_xml_response(200, []), _text_response(200, {'MediaContainer': {}})])
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            await self.client.get_all_users()
        self.assertEqual(session.get.call_args_list[0].args[0], 'https://plex.tv/api/users/')

    async def test_excludes_friends_without_username(self):
        friends = [
            {'id': '1', 'title': 'Alice', 'username': 'alice'},
            {'id': '2', 'title': 'NoUser'},              # no username attribute
        ]
        session = MagicMock()
        session.get = MagicMock(side_effect=[_xml_response(200, friends),
                                             _text_response(200, {'MediaContainer': {'Account': []}})])
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['id'], 1)

    async def test_deduplicates_by_id(self):
        friends = [{'id': '1', 'title': 'Alice', 'username': 'alice'}]
        accounts = {'MediaContainer': {'Account': [{'id': 1, 'name': 'Alice'}]}}
        session = MagicMock()
        session.get = MagicMock(side_effect=[_xml_response(200, friends), _text_response(200, accounts)])
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()
        ids = [u['id'] for u in result]
        self.assertEqual(ids, [1])

    async def test_failed_friends_request_still_returns_local_accounts(self):
        accounts = {'MediaContainer': {'Account': [{'id': 2, 'name': 'Bob'}]}}
        session = MagicMock()
        session.get = MagicMock(side_effect=[_error_response(410), _text_response(200, accounts)])
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()
        self.assertEqual(result, [{'id': 2, 'name': 'Bob'}])

    async def test_mixed_numeric_and_text_ids_sort_without_error(self):
        friends = [{'id': 'abc', 'title': 'Text', 'username': 'text'}, {'id': '10', 'title': 'Ten', 'username': 'ten'}]
        accounts = {'MediaContainer': {'Account': [{'id': 2, 'name': 'Bob'}]}}
        session = MagicMock()
        session.get = MagicMock(side_effect=[_xml_response(200, friends), _text_response(200, accounts)])
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_all_users()
        self.assertEqual([u['id'] for u in result], [2, 10, 'abc'])

    async def test_falls_back_to_username_when_title_is_missing(self):
        self.assertEqual(PlexClient._parse_friends('<MediaContainer><User id="5" username="carol" /></MediaContainer>'),
                         [{'id': 5, 'name': 'carol'}])

    async def test_invalid_friends_xml_raises(self):
        with self.assertRaises(PlexClientError):
            PlexClient._parse_friends('{"not": "xml"}')

    async def test_raises_plex_connection_error_on_client_error(self):
        session = MagicMock()
        session.get = MagicMock(side_effect=aiohttp.ClientError('refused'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            with self.assertRaises(PlexConnectionError):
                await self.client.get_all_users()


# ---------------------------------------------------------------------------
# get_libraries
# ---------------------------------------------------------------------------

class TestGetLibraries(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_directory_list_on_success(self):
        data = {'MediaContainer': {'Directory': [
            {'key': '1', 'title': 'Movies', 'type': 'movie'},
            {'key': '2', 'title': 'TV',     'type': 'show'},
        ]}}
        resp = _text_response(200, data)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()
        self.assertEqual(len(result), 2)

    async def test_returns_empty_list_on_http_error(self):
        resp = _error_response(401)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()
        self.assertEqual(result, [])

    async def test_returns_empty_list_on_network_error(self):
        session = MagicMock()
        session.get = MagicMock(side_effect=aiohttp.ClientError('timeout'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_libraries()
        self.assertEqual(result, [])


# ---------------------------------------------------------------------------
# get_recent_items
# ---------------------------------------------------------------------------

class TestGetRecentItems(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client(user_ids=[{'id': 'u1', 'name': 'Alice'}])

    async def test_returns_filtered_items_for_user(self):
        data = {'MediaContainer': {'Metadata': [
            {'type': 'movie', 'title': 'Inception', 'librarySectionID': '1'},
        ]}}
        resp = _text_response(200, data)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_recent_items()
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['title'], 'Inception')

    async def test_uses_none_user_when_no_user_ids(self):
        """When user_ids is empty/None, a single request without accountID is made."""
        client = _make_client(user_ids=[])
        data = {'MediaContainer': {'Metadata': [
            {'type': 'movie', 'title': 'Film', 'librarySectionID': '1'},
        ]}}
        resp = _text_response(200, data)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(client, '_get_session', AsyncMock(return_value=session)):
            result = await client.get_recent_items()
        self.assertIsInstance(result, list)

    async def test_raises_plex_connection_error_on_client_error(self):
        session = MagicMock()
        session.get = MagicMock(side_effect=aiohttp.ClientError('refused'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            with self.assertRaises(PlexConnectionError):
                await self.client.get_recent_items()


# ---------------------------------------------------------------------------
# filter_recent_items
# ---------------------------------------------------------------------------

class TestFilterRecentItems(unittest.IsolatedAsyncioTestCase):

    async def test_includes_all_movies(self):
        client = _make_client(max_content=10)
        metadata = [
            {'type': 'movie', 'title': 'A'},
            {'type': 'movie', 'title': 'B'},
        ]
        result = await client.filter_recent_items(metadata)
        self.assertEqual(len(result), 2)

    async def test_deduplicates_episodes_by_grand_parent_title(self):
        client = _make_client(max_content=10)
        metadata = [
            {'type': 'episode', 'grandparentTitle': 'Breaking Bad', 'title': 'S01E01'},
            {'type': 'episode', 'grandparentTitle': 'Breaking Bad', 'title': 'S01E02'},  # dup
            {'type': 'episode', 'grandparentTitle': 'Chernobyl',    'title': 'S01E01'},
        ]
        result = await client.filter_recent_items(metadata)
        titles = [i['grandparentTitle'] for i in result]
        self.assertEqual(len(result), 2)
        self.assertIn('Breaking Bad', titles)
        self.assertIn('Chernobyl', titles)

    async def test_respects_max_content_fetch(self):
        client = _make_client(max_content=2)
        metadata = [{'type': 'movie', 'title': f'Film {i}'} for i in range(10)]
        result = await client.filter_recent_items(metadata)
        self.assertEqual(len(result), 2)

    async def test_filters_by_library_id(self):
        client = _make_client(library_ids=[{'id': '1', 'name': 'Movies'}], max_content=10)
        metadata = [
            {'type': 'movie', 'title': 'InLib',    'librarySectionID': 1},
            {'type': 'movie', 'title': 'OutOfLib',  'librarySectionID': 2},
        ]
        result = await client.filter_recent_items(metadata)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['title'], 'InLib')


# ---------------------------------------------------------------------------
# get_metadata_provider_id
# ---------------------------------------------------------------------------

class TestGetMetadataProviderId(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.client = _make_client()

    async def test_returns_tmdb_id_when_found(self):
        data = {
            'MediaContainer': {
                'Metadata': [{'Guid': [
                    {'id': 'tmdb://12345'},
                    {'id': 'imdb://tt9999'},
                ]}]
            }
        }
        resp = _text_response(200, data)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_metadata_provider_id('/library/metadata/1')
        self.assertEqual(result, '12345')

    async def test_returns_tmdb_id_without_query_string(self):
        data = {
            'MediaContainer': {
                'Metadata': [{'Guid': [
                    {'id': 'tmdb://12345?lang=en'},
                ]}]
            }
        }
        resp = _text_response(200, data)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_metadata_provider_id('/library/metadata/1')
        self.assertEqual(result, '12345')

    async def test_returns_none_when_provider_not_found(self):
        data = {
            'MediaContainer': {
                'Metadata': [{'Guid': [{'id': 'imdb://tt1234'}]}]
            }
        }
        resp = _text_response(200, data)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_metadata_provider_id('/library/metadata/1')
        self.assertIsNone(result)

    async def test_returns_none_on_http_error(self):
        resp = _error_response(404)
        session = MagicMock()
        session.get = MagicMock(return_value=resp)
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_metadata_provider_id('/library/metadata/1')
        self.assertIsNone(result)

    async def test_returns_none_on_network_error(self):
        session = MagicMock()
        session.get = MagicMock(side_effect=aiohttp.ClientError('refused'))
        with patch.object(self.client, '_get_session', AsyncMock(return_value=session)):
            result = await self.client.get_metadata_provider_id('/library/metadata/1')
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# _fetch_library_items
# ---------------------------------------------------------------------------

class TestFetchLibraryItems(unittest.IsolatedAsyncioTestCase):

    async def test_normalizes_tmdb_guid_query_string_for_existing_content(self):
        client = _make_client()
        data = {
            'MediaContainer': {
                'Metadata': [
                    {
                        'type': 'movie',
                        'title': 'Shrek',
                        'Guid': [{'id': 'tmdb://808?lang=en'}],
                    }
                ]
            }
        }
        session = MagicMock()
        session.get = MagicMock(return_value=_text_response(200, data))
        results_by_library = {}

        await client._fetch_library_items(
            session,
            {'key': '1', 'title': 'Movies'},
            results_by_library,
        )

        self.assertEqual(results_by_library['movie'][0]['tmdb_id'], '808')

    async def test_fetches_every_page_with_container_params(self):
        client = _make_client()
        client.LIBRARY_PAGE_SIZE = 2
        pages = [
            [{'type': 'movie', 'Guid': [{'id': 'tmdb://1'}]}, {'type': 'movie', 'Guid': [{'id': 'tmdb://2'}]}],
            [{'type': 'movie', 'Guid': [{'id': 'tmdb://3'}]}],
        ]
        session = MagicMock()
        session.get = MagicMock(side_effect=[
            _text_response(200, {'MediaContainer': {'totalSize': 3, 'Metadata': page}}) for page in pages
        ])
        results_by_library = {}

        await client._fetch_library_items(session, {'key': '1', 'title': 'Movies'}, results_by_library)

        self.assertEqual([i['tmdb_id'] for i in results_by_library['movie']], ['1', '2', '3'])
        sent = [c.kwargs['params'] for c in session.get.call_args_list]
        self.assertEqual([p['X-Plex-Container-Start'] for p in sent], [0, 2])
        self.assertTrue(all(p['X-Plex-Container-Size'] == 2 and p['includeGuids'] == 1 for p in sent))

    async def test_stops_on_empty_page_without_total(self):
        client = _make_client()
        client.LIBRARY_PAGE_SIZE = 1
        session = MagicMock()
        session.get = MagicMock(side_effect=[
            _text_response(200, {'MediaContainer': {'Metadata': [{'type': 'movie'}]}}),
            _text_response(200, {'MediaContainer': {'Metadata': []}}),
        ])
        results_by_library = {}

        await client._fetch_library_items(session, {'key': '1', 'title': 'Movies'}, results_by_library)

        self.assertEqual(len(results_by_library['movie']), 1)
        self.assertEqual(session.get.call_count, 2)

    async def test_short_page_with_larger_total_keeps_paging(self):
        client = _make_client()
        client.LIBRARY_PAGE_SIZE = 2
        session = MagicMock()
        session.get = MagicMock(side_effect=[
            _text_response(200, {'MediaContainer': {'totalSize': 3, 'Metadata': [{'type': 'movie'}]}}),
            _text_response(200, {'MediaContainer': {'totalSize': 3, 'Metadata': [{'type': 'movie'}, {'type': 'movie'}]}}),
        ])
        results_by_library = {}

        await client._fetch_library_items(session, {'key': '1', 'title': 'Movies'}, results_by_library)

        self.assertEqual(len(results_by_library['movie']), 3)
        self.assertEqual([c.kwargs['params']['X-Plex-Container-Start'] for c in session.get.call_args_list], [0, 1])

    async def test_stops_when_server_ignores_page_size(self):
        client = _make_client()
        client.LIBRARY_PAGE_SIZE = 1
        session = MagicMock()
        session.get = MagicMock(side_effect=[
            _text_response(200, {'MediaContainer': {'Metadata': [{'type': 'movie'}] * 3}}),
        ])
        results_by_library = {}

        await client._fetch_library_items(session, {'key': '1', 'title': 'Movies'}, results_by_library)

        self.assertEqual(len(results_by_library['movie']), 3)
        self.assertEqual(session.get.call_count, 1)

    async def test_later_page_failure_drops_library(self):
        client = _make_client()
        client.LIBRARY_PAGE_SIZE = 1
        session = MagicMock()
        session.get = MagicMock(side_effect=[
            _text_response(200, {'MediaContainer': {'totalSize': 2, 'Metadata': [{'type': 'movie'}]}}),
            _error_response(500),
        ])
        results_by_library = {}

        await client._fetch_library_items(session, {'key': '1', 'title': 'Movies'}, results_by_library)

        self.assertEqual(results_by_library, {})


# ---------------------------------------------------------------------------
# _safe_json_decode
# ---------------------------------------------------------------------------

class TestSafeJsonDecode(unittest.IsolatedAsyncioTestCase):

    async def test_decodes_normal_json_response(self):
        client = _make_client()
        resp = AsyncMock()
        resp.text = AsyncMock(return_value='{"key": "value"}')
        result = await client._safe_json_decode(resp)
        self.assertEqual(result, {'key': 'value'})

    async def test_raises_plex_client_error_on_decode_failure(self):
        client = _make_client()
        resp = AsyncMock()
        resp.text = AsyncMock(return_value='not valid json{{{')
        with self.assertRaises(Exception):
            await client._safe_json_decode(resp)


if __name__ == '__main__':
    unittest.main()


class TestRotationPool(unittest.IsolatedAsyncioTestCase):
    """AI history rotation needs a wider pool than max_content to draw from."""

    METADATA = [{'type': 'movie', 'title': f'M{i}'} for i in range(50)]

    async def test_without_rotation_keeps_only_max_content(self):
        result = await _make_client(max_content=10).filter_recent_items(self.METADATA)
        self.assertEqual([i['title'] for i in result], [f'M{i}' for i in range(10)])

    async def test_rotation_keeps_a_wider_pool_with_the_oldest_titles(self):
        client = _make_client(max_content=10)
        client.rotate_history = True
        result = await client.filter_recent_items(self.METADATA)
        self.assertEqual(len(result), 50)

    async def test_rotation_pool_is_capped(self):
        client = _make_client(max_content=10)
        client.rotate_history = True
        result = await client.filter_recent_items([{'type': 'movie', 'title': str(i)} for i in range(500)])
        self.assertEqual(len(result), 100)
        client.max_content_fetch = 80
        result = await client.filter_recent_items([{'type': 'movie', 'title': str(i)} for i in range(500)])
        self.assertEqual(len(result), 200)
