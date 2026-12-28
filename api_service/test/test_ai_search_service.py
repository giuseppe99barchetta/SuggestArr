"""
Tests for AiSearchService.

Covers:
- _is_watched(): exact match, substring (long title), short title no-match, not watched, empty title
- _resolve_suggested_title(): movie found, tv found, no title → None, TMDB error → None
- _search_single(): full pipeline with mocked LLM, TMDB, and history
- search(): 'both' media_type interleaves results, single type delegates correctly
- _get_owned_tmdb_ids() / owned_ids: titles Seer reports as available are excluded
"""

import asyncio
import unittest
import logging
from unittest.mock import AsyncMock, MagicMock, patch

from api_service.services.ai_search.ai_search_service import AiSearchService


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG = {
    'SELECTED_SERVICE': 'jellyfin',
    'TMDB_API_KEY': 'fake',
    'FILTER_TMDB_THRESHOLD': 60,
    'FILTER_TMDB_MIN_VOTES': 10,
    'FILTER_INCLUDE_NO_RATING': True,
    'FILTER_RELEASE_YEAR': 0,
    'FILTER_LANGUAGE': [],
    'FILTER_GENRES_EXCLUDE': [],
    'FILTER_MIN_RUNTIME': None,
    'FILTER_RATING_SOURCE': 'tmdb',
    'FILTER_IMDB_THRESHOLD': None,
    'FILTER_IMDB_MIN_VOTES': None,
    'OMDB_API_KEY': None,
}


def _make_service():
    with patch('api_service.services.ai_search.ai_search_service.ConfigService.get_runtime_config',
               return_value=_DEFAULT_CONFIG):
        return AiSearchService()


def _tmdb_item(item_id=1, title='Test Movie', media_type='movie'):
    return {
        'id': item_id,
        'title': title,
        'vote_average': 8.0,
        'vote_count': 1000,
        'original_language': 'en',
        'release_date': '2020-01-01',
        'genre_ids': [53],
    }


# ---------------------------------------------------------------------------
# _is_watched (static method)
# ---------------------------------------------------------------------------

class TestInspiration(unittest.IsolatedAsyncioTestCase):
    async def test_scopes_history_deduplicates_and_enriches_without_llm(self):
        service = _make_service()
        service._get_history = AsyncMock(return_value=[
            {'title': 'Arrival', 'year': 2016, 'type': 'movie'},
            {'title': 'arrival', 'year': 2016, 'type': 'movie'},
            {'title': 'Severance', 'year': 2022, 'type': 'tv'},
        ])
        service._resolve_suggested_title = AsyncMock(return_value={'poster_path': 'poster.jpg'})
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=False)
        service._make_tmdb_client = MagicMock(return_value=client)
        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query', new_callable=AsyncMock) as llm:
            items = await service.inspiration({'provider': 'jellyfin', 'external_user_id': 'my-id'}, [
                {'title': 'Saved', 'media_type': 'movie'},
            ])
        service._get_history.assert_awaited_once_with(['my-id'])
        self.assertEqual([item['title'] for item in items], ['Arrival', 'Severance', 'Saved'])
        self.assertTrue(all(item['poster_path'] == 'poster.jpg' for item in items))
        llm.assert_not_awaited()

    async def test_saved_titles_survive_history_and_poster_failures(self):
        service = _make_service()
        service._get_history = AsyncMock(side_effect=TimeoutError)
        service._make_tmdb_client = MagicMock(side_effect=RuntimeError)
        saved = [{'title': f'Title {i}', 'media_type': 'movie'} for i in range(10)]
        items = await service.inspiration({'provider': 'jellyfin', 'external_user_id': 'my-id'}, saved)
        self.assertEqual(len(items), 6)
        self.assertTrue(all(item['poster_path'] is None for item in items))

    async def test_missing_or_mismatched_profile_does_not_load_history(self):
        service = _make_service()
        service._get_history = AsyncMock()
        for profile in [{}, {'provider': 'plex', 'external_user_id': 'someone'}]:
            self.assertEqual(await service.inspiration(profile, []), [])
        service._get_history.assert_not_awaited()


class TestIsWatched(unittest.TestCase):

    def test_returns_true_on_exact_match(self):
        watched = {'inception', 'interstellar'}
        item = {'title': 'Inception'}
        self.assertTrue(AiSearchService._is_watched(item, watched))

    def test_returns_true_on_substring_match_with_long_title(self):
        # watched title len >= 5: substring check applies
        watched = {'breaking bad'}
        item = {'title': 'Breaking Bad: Season 2'}
        self.assertTrue(AiSearchService._is_watched(item, watched))

    def test_returns_false_for_short_watched_title_no_exact_match(self):
        # 'dark' (len 4 < 5) → substring logic NOT applied
        watched = {'dark'}
        item = {'title': 'Darkest Hour'}
        self.assertFalse(AiSearchService._is_watched(item, watched))

    def test_returns_false_when_not_in_watched(self):
        watched = {'dune', 'tenet'}
        item = {'title': 'Inception'}
        self.assertFalse(AiSearchService._is_watched(item, watched))

    def test_returns_false_for_empty_title(self):
        watched = {'inception'}
        item = {'title': ''}
        self.assertFalse(AiSearchService._is_watched(item, watched))

    def test_uses_name_key_as_fallback(self):
        watched = {'succession'}
        item = {'name': 'Succession'}
        self.assertTrue(AiSearchService._is_watched(item, watched))

    def test_returns_false_when_both_title_and_name_missing(self):
        watched = {'something'}
        item = {}
        self.assertFalse(AiSearchService._is_watched(item, watched))


# ---------------------------------------------------------------------------
# _resolve_suggested_title
# ---------------------------------------------------------------------------

class TestResolveSuggestedTitle(unittest.IsolatedAsyncioTestCase):

    def _service(self):
        return _make_service()

    async def test_returns_first_result_for_movie(self):
        service = self._service()
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(return_value=[_tmdb_item(1, 'Se7en')])
        suggestion = {'title': 'Se7en', 'year': 1995}
        result = await service._resolve_suggested_title(suggestion, 'movie', mock_tmdb)
        self.assertEqual(result['id'], 1)

    async def test_numeric_title_does_not_use_its_title_as_release_year(self):
        service = self._service()
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(return_value=[_tmdb_item(99, '2012')])

        result = await service._resolve_suggested_title({'title': '2012', 'year': 2012}, 'movie', mock_tmdb)

        self.assertEqual(result['id'], 99)
        mock_tmdb.search_movie.assert_awaited_once_with('2012', None)

    async def test_returns_first_result_for_tv(self):
        service = self._service()
        mock_tmdb = MagicMock()
        mock_tmdb.search_tv = AsyncMock(return_value=[_tmdb_item(2, 'Succession')])
        suggestion = {'title': 'Succession', 'year': 2018}
        result = await service._resolve_suggested_title(suggestion, 'tv', mock_tmdb)
        self.assertEqual(result['id'], 2)

    async def test_returns_none_when_no_title_in_suggestion(self):
        service = self._service()
        mock_tmdb = MagicMock()
        result = await service._resolve_suggested_title({'year': 2020}, 'movie', mock_tmdb)
        self.assertIsNone(result)

    async def test_returns_none_when_tmdb_returns_empty_list(self):
        service = self._service()
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(return_value=[])
        result = await service._resolve_suggested_title({'title': 'Unknown', 'year': 2000}, 'movie', mock_tmdb)
        self.assertIsNone(result)

    async def test_returns_none_on_tmdb_exception(self):
        service = self._service()
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(side_effect=Exception('TMDB error'))
        result = await service._resolve_suggested_title({'title': 'Film', 'year': 2010}, 'movie', mock_tmdb)
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# _search_single
# ---------------------------------------------------------------------------

class TestSearchSingle(unittest.IsolatedAsyncioTestCase):

    async def test_language_selection_filters_ai_and_similar_results_without_legacy_filter(self):
        for media_type in ('movie', 'tv'):
            for choice, expected_ids, expected_language in (
                ('auto', {1, 3}, 'en'),
                ('any', {1, 2, 3, 4}, None),
                ('es', {2, 4}, 'es'),
            ):
                with self.subTest(media_type=media_type, choice=choice):
                    service = _make_service()
                    service.config = {**service.config, 'FILTER_LANGUAGE': 'es'}
                    real_client = service._make_tmdb_client()
                    client = self._make_tmdb_client()
                    client._apply_filters = real_client._apply_filters
                    english = _tmdb_item(1, 'English pick')
                    spanish = {**_tmdb_item(2, 'Spanish pick'), 'original_language': 'es'}
                    similar = [{**english, 'id': 3}, {**spanish, 'id': 4}]
                    client.find_similar_movies = AsyncMock(return_value=similar)
                    client.find_similar_tvshows = AsyncMock(return_value=similar)
                    interpretation = {
                        'discover_params': {'original_language': 'en'},
                        'explanation': 'English titles only',
                        'suggested_titles': [{'title': 'English pick'}, {'title': 'Spanish pick'}],
                        'reference_titles': [{'title': 'Reference'}],
                    }
                    with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                               AsyncMock(return_value=interpretation)) as llm, \
                         patch.object(service, '_make_tmdb_client', return_value=client), \
                         patch.object(service, '_resolve_suggested_title', AsyncMock(side_effect=[english, spanish, {'id': 5}])), \
                         patch.object(service, '_apply_suggestion_rationales', AsyncMock()), \
                         patch('api_service.db.database_manager.DatabaseManager') as database:
                        database.return_value.get_requested_tmdb_ids_by_type.return_value = set()
                        database.return_value.get_ai_dislike_ids.return_value = set()
                        result = await service._search_single(
                            'a mystery', media_type, None, 12, use_history=False, original_language=choice,
                        )
                    self.assertEqual({item['id'] for item in result['results']}, expected_ids)
                    self.assertEqual(result['ai_reasoning']['original_language'], expected_language)
                    self.assertEqual(real_client.language_filter, [])
                    self.assertEqual(service.config['FILTER_LANGUAGE'], 'es')
                    self.assertEqual(interpretation['discover_params']['original_language'], 'en')
                    if choice == 'auto':
                        self.assertEqual(llm.await_args.args[0], 'a mystery')
                    else:
                        self.assertIn('Search option:', llm.await_args.args[0])
                        self.assertNotEqual(result['ai_reasoning']['explanation'], 'English titles only')

    def _make_tmdb_client(self):
        """Return a TMDbClient-like mock that passes all filters."""
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(return_value=[_tmdb_item(1, 'Se7en')])
        mock_tmdb.search_tv   = AsyncMock(return_value=[])
        mock_tmdb._apply_filters = MagicMock(return_value={'passed': True})
        mock_tmdb.omdb_client = None
        mock_tmdb.logger = logging.getLogger("TMDbClient")
        # Async context manager support
        mock_tmdb.__aenter__ = AsyncMock(return_value=mock_tmdb)
        mock_tmdb.__aexit__  = AsyncMock(return_value=False)
        return mock_tmdb

    async def test_returns_results_from_llm_suggestions(self):
        service = _make_service()
        interpretation = {
            'discover_params': {'genres': ['Thriller']},
            'suggested_titles': [{'title': 'Se7en', 'year': 1995, 'rationale': 'great film'}],
        }
        mock_tmdb = self._make_tmdb_client()

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('dark thriller', 'movie', None, 12)

        self.assertIn('results', result)
        self.assertIn('ai_reasoning', result)
        self.assertNotIn('query_interpretation', result)
        self.assertEqual(result['ai_reasoning']['genres'], ['Thriller'])
        self.assertEqual(result['ai_reasoning']['title_suggestions'][0]['title'], 'Se7en')
        self.assertTrue(result['ai_reasoning']['explanation'])
        self.assertGreaterEqual(len(result['results']), 1)
        self.assertEqual(result['results'][0]['id'], 1)
        self.assertEqual(result['results'][0]['rationale'], 'great film')

    async def test_does_not_substitute_generic_discover_results_for_unresolved_titles(self):
        service = _make_service()
        interpretation = {
            'discover_params': {'genres': ['Action']},
            'suggested_titles': [{'title': 'The Matrix', 'year': 1999, 'rationale': 'A groundbreaking sci-fi action film.'}],
        }
        mock_tmdb = self._make_tmdb_client()

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch.object(service, '_resolve_suggested_title', AsyncMock(return_value=None)), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('movies like the matrix', 'movie', None, 12)

        self.assertEqual(result['results'], [])

    async def test_title_reference_uses_tmdb_similar_results_before_broad_suggestions(self):
        service = _make_service()
        interpretation = {
            'discover_params': {},
            'reference_titles': [{'title': '2012', 'year': 2009}],
            'suggested_titles': [{'title': 'Spider-Man', 'year': 2002, 'rationale': 'An action movie.'}],
        }
        mock_tmdb = self._make_tmdb_client()
        reference = _tmdb_item(99, '2012')
        similar = _tmdb_item(7, 'San Andreas')
        mock_tmdb.find_similar_movies = AsyncMock(return_value=[similar])

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch.object(service, '_resolve_suggested_title', AsyncMock(side_effect=[_tmdb_item(8, 'Spider-Man'), reference])), \
             patch('api_service.services.ai_search.ai_search_service.generate_search_result_rationales',
                   AsyncMock(return_value={'san andreas|2020': 'TMDb recommends it as a disaster spectacle similar to 2012.'})), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('movies like 2012', 'movie', None, 1)

        self.assertEqual(result['results'][0]['title'], 'San Andreas')
        self.assertEqual(result['results'][0]['source'], 'tmdb_similar')
        mock_tmdb.find_similar_movies.assert_awaited_once_with(99)

    async def test_excludes_already_requested_ids(self):
        service = _make_service()
        interpretation = {
            'discover_params': {},
            'suggested_titles': [{'title': 'Se7en', 'year': 1995, 'rationale': 'ok'}],
        }
        mock_tmdb = self._make_tmdb_client()

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            # Mark TMDB id '1' as already requested
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = {'1'}
            result = await service._search_single('thriller', 'movie', None, 12)

        self.assertEqual(len(result['results']), 0)

    async def test_excludes_watched_titles_when_exclude_watched_true(self):
        service = _make_service()
        interpretation = {
            'discover_params': {},
            'suggested_titles': [{'title': 'Se7en', 'year': 1995, 'rationale': 'ok'}],
        }
        mock_tmdb = self._make_tmdb_client()
        history = [{'title': 'Se7en', 'year': 1995, 'type': 'movie'}]

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=history)), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('thriller', 'movie', None, 12, exclude_watched=True)

        self.assertEqual(len(result['results']), 0)

    async def test_applies_llm_discover_params_to_filter_results(self):
        service = _make_service()
        interpretation = {
            'discover_params': {
                'original_language': 'it',
                'min_rating': 9.0,
                'year_from': 2010,
                'year_to': 2020,
            },
            'suggested_titles': [{'title': 'Se7en', 'year': 1995, 'rationale': 'ok'}],
        }
        mock_tmdb = self._make_tmdb_client()

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('thriller', 'movie', None, 12)

        # The mocked TMDB item is en/8.0/2020-01-01, so it must be excluded.
        self.assertEqual(len(result['results']), 0)

    async def test_returns_no_results_when_llm_does_not_select_titles(self):
        service = _make_service()
        interpretation = {
            'discover_params': {
                'genres': ['Action', 'Sci-Fi', 'Disaster'],
                'year_from': 2007,
            },
            'suggested_titles': [],
            'explanation': 'Picked high-signal disaster titles similar to your query.',
        }
        mock_tmdb = self._make_tmdb_client()
        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('catastrophic movies like 2012', 'movie', None, 12)

        self.assertEqual(result['results'], [])


class TestSuggestionRationaleAssignment(unittest.IsolatedAsyncioTestCase):

    async def test_contextual_fallback_names_the_title_similarity_reference(self):
        results = [{'id': 7, 'title': 'San Andreas', 'release_date': '2015-05-29', 'rationale': ''}]

        with patch(
            'api_service.services.ai_search.ai_search_service.generate_search_result_rationales',
            AsyncMock(return_value={}),
        ):
            await AiSearchService._apply_suggestion_rationales(
                results,
                suggestion_rationale_map={},
                query='movies like 2012',
                discover_params={'genres': ['Action']},
                media_type='movie',
                reference_titles=[{'title': '2012'}],
            )

        self.assertEqual(results[0]['rationale'], 'TMDb recommends San Andreas as similar to 2012.')

    async def test_apply_suggestion_rationales_uses_map_then_llm_then_contextual(self):
        results = [
            {'id': 603, 'title': 'The Matrix', 'release_date': '1999-03-31', 'rationale': ''},
            {'id': 1637, 'title': 'Speed', 'release_date': '1994-06-10', 'rationale': ''},
            {'id': 42, 'name': 'Unknown Show', 'first_air_date': '2019-01-01', 'rationale': ''},
        ]
        suggestion_map = {'the matrix': 'A groundbreaking sci-fi action film.'}
        discover_params = {
            'genres': ['Action', 'Thriller'],
            'year_from': 1990,
            'year_to': 2020,
            'min_rating': 7.0,
        }

        with patch(
            'api_service.services.ai_search.ai_search_service.generate_search_result_rationales',
            AsyncMock(return_value={'speed|1994': 'High-velocity action with relentless momentum that mirrors your request.'}),
        ):
            await AiSearchService._apply_suggestion_rationales(
                results,
                suggestion_map,
                query='fast-paced action movies',
                discover_params=discover_params,
                media_type='movie',
            )

        self.assertEqual(results[0]['rationale'], 'A groundbreaking sci-fi action film.')
        self.assertEqual(
            results[1]['rationale'],
            'High-velocity action with relentless momentum that mirrors your request.',
        )
        self.assertIn('Unknown Show', results[2]['rationale'])
        self.assertNotEqual(results[0]['rationale'], results[1]['rationale'])
        self.assertNotEqual(results[1]['rationale'], results[2]['rationale'])

    async def test_apply_suggestion_rationales_keeps_duplicates_unique(self):
        results = [
            {'id': 1, 'title': 'Same Name', 'release_date': '2020-01-01', 'rationale': ''},
            {'id': 2, 'title': 'Same Name', 'release_date': '2020-01-01', 'rationale': ''},
        ]

        with patch(
            'api_service.services.ai_search.ai_search_service.generate_search_result_rationales',
            AsyncMock(return_value={}),
        ):
            await AiSearchService._apply_suggestion_rationales(
                results,
                suggestion_rationale_map={},
                query='drama with emotional depth',
                discover_params={'genres': ['Drama']},
                media_type='movie',
            )

        self.assertNotEqual(results[0]['rationale'], results[1]['rationale'])
        self.assertIn('TMDb 2', results[1]['rationale'])


# ---------------------------------------------------------------------------
# search() — 'both' media type
# ---------------------------------------------------------------------------

class TestSearch(unittest.IsolatedAsyncioTestCase):

    async def test_language_choice_is_forwarded_to_each_media_type(self):
        service = _make_service()
        empty = {'results': [], 'ai_reasoning': {}, 'total': 0}
        for media_type, expected_types in (('movie', ['movie']), ('tv', ['tv']), ('both', ['movie', 'tv'])):
            with self.subTest(media_type=media_type), \
                 patch.object(service, '_get_owned_tmdb_ids', AsyncMock(return_value={})), \
                 patch.object(service, '_search_single', AsyncMock(return_value=empty)) as search, \
                 patch.object(service, '_record_seen_items'):
                await service.search('a mystery', media_type=media_type, original_language='es')
                self.assertEqual([call.args[1] for call in search.await_args_list], expected_types)
                self.assertTrue(all(call.kwargs['original_language'] == 'es' for call in search.await_args_list))

    async def test_both_media_type_interleaves_movie_and_tv(self):
        service = _make_service()

        movie_result = {
            'results': [{'id': 1, 'title': 'Movie A', 'media_type': 'movie'}],
            'ai_reasoning': {'genres': ['Action'], 'title_suggestions': [], 'explanation': 'movie'},
            'total': 1,
        }
        tv_result = {
            'results': [{'id': 2, 'title': 'Show B', 'media_type': 'tv'}],
            'ai_reasoning': {'genres': ['Drama'], 'title_suggestions': [], 'explanation': 'tv'},
            'total': 1,
        }

        with patch.object(service, '_search_single', AsyncMock(side_effect=[movie_result, tv_result])) as mock_ss, \
             patch.object(service, '_record_seen_items') as mock_record_seen:
            result = await service.search('thriller', media_type='both', max_results=4)

        ids = [r['id'] for r in result['results']]
        self.assertIn(1, ids)
        self.assertIn(2, ids)
        self.assertIn('ai_reasoning', result)
        self.assertNotIn('query_interpretation', result)
        self.assertEqual(result['ai_reasoning']['movie']['genres'], ['Action'])
        self.assertEqual(result['ai_reasoning']['tv']['genres'], ['Drama'])
        self.assertEqual(mock_ss.await_count, 2)
        for call in mock_ss.await_args_list:
            self.assertFalse(call.kwargs['record_seen'])
        mock_record_seen.assert_called_once_with(result['results'], 'both')

    async def test_both_media_type_records_only_returned_results_as_seen(self):
        service = _make_service()
        movie_result = {
            'results': [
                {'id': 1, 'title': 'Movie A', 'media_type': 'movie'},
                {'id': 2, 'title': 'Movie B', 'media_type': 'movie'},
            ],
            'ai_reasoning': {'genres': ['Action'], 'title_suggestions': [], 'explanation': 'movie'},
            'total': 2,
        }
        tv_result = {
            'results': [
                {'id': 3, 'title': 'Show C', 'media_type': 'tv'},
                {'id': 4, 'title': 'Show D', 'media_type': 'tv'},
            ],
            'ai_reasoning': {'genres': ['Drama'], 'title_suggestions': [], 'explanation': 'tv'},
            'total': 2,
        }

        with patch.object(service, '_search_single', AsyncMock(side_effect=[movie_result, tv_result])), \
             patch.object(service, '_record_seen_items') as mock_record_seen:
            result = await service.search('thriller', media_type='both', max_results=2)

        self.assertEqual([r['id'] for r in result['results']], [1, 3])
        mock_record_seen.assert_called_once_with(result['results'], 'both')
        recorded_ids = [item['id'] for item in mock_record_seen.call_args.args[0]]
        self.assertEqual(recorded_ids, [1, 3])

    async def test_single_media_type_delegates_to_search_single(self):
        service = _make_service()
        expected = {
            'results': [{'id': 1, 'title': 'Se7en'}],
            'ai_reasoning': {'genres': ['Thriller'], 'title_suggestions': [], 'explanation': 'x'},
            'total': 1,
        }
        with patch.object(service, '_search_single', AsyncMock(return_value=expected)) as mock_ss:
            result = await service.search('thriller', media_type='movie')

        mock_ss.assert_awaited_once()
        self.assertEqual(result, expected)


# ---------------------------------------------------------------------------
# Additional _is_watched edge cases (lines 362, 368)
# ---------------------------------------------------------------------------

class TestIsWatchedEdgeCases(unittest.TestCase):

    def test_empty_watched_entry_is_skipped(self):
        # '' in watched_titles set → triggers `continue` on line 362
        watched = {'', 'inception'}
        item = {'title': 'Inception'}
        self.assertTrue(AiSearchService._is_watched(item, watched))

    def test_item_title_contained_in_longer_watched_title(self):
        # `title in watched` (both ≥ 5 chars) → True on line 368
        watched = {'breaking bad season finale extended'}
        item = {'title': 'Breaking Bad'}
        self.assertTrue(AiSearchService._is_watched(item, watched))


# ---------------------------------------------------------------------------
# search() – 'both' mode leftover append (line 81)
# ---------------------------------------------------------------------------

class TestSearchBothLeftovers(unittest.IsolatedAsyncioTestCase):

    async def test_leftover_items_appended_when_lists_differ_in_length(self):
        service = _make_service()
        movie_result = {
            'results': [{'id': 1, 'title': 'Movie A'}, {'id': 2, 'title': 'Movie B'}],
            'ai_reasoning': {'genres': ['Action'], 'title_suggestions': [], 'explanation': 'movie'},
            'total': 2,
        }
        tv_result = {
            'results': [{'id': 3, 'title': 'Show C'}],
            'ai_reasoning': {'genres': ['Drama'], 'title_suggestions': [], 'explanation': 'tv'},
            'total': 1,
        }
        with patch.object(service, '_search_single', AsyncMock(side_effect=[movie_result, tv_result])):
            result = await service.search('q', media_type='both', max_results=10)
        ids = [r['id'] for r in result['results']]
        self.assertIn(2, ids)   # leftover from longer movie list
        self.assertEqual(len(ids), 3)


class TestAiReasoningPayload(unittest.TestCase):

    def test_build_ai_reasoning_preserves_interpretation_fields(self):
        interpretation = {
            'discover_params': {
                'genres': ['Action', 'Sci-Fi'],
                'year_from': 2007,
                'year_to': 2012,
                'original_language': 'en',
                'min_rating': 6.0,
            },
            'suggested_titles': [
                {'title': '2012', 'year': 2009, 'rationale': 'Disaster blockbuster.'},
            ],
            'explanation': 'The AI focused on mainstream disaster movies from the late 2000s.',
        }

        reasoning = AiSearchService._build_ai_reasoning(interpretation)

        self.assertEqual(reasoning['genres'], ['Action', 'Sci-Fi'])
        self.assertEqual(reasoning['year_from'], 2007)
        self.assertEqual(reasoning['year_to'], 2012)
        self.assertEqual(reasoning['original_language'], 'en')
        self.assertEqual(reasoning['min_rating'], 6.0)
        self.assertEqual(reasoning['title_suggestions'], interpretation['suggested_titles'])
        self.assertEqual(reasoning['explanation'], interpretation['explanation'])

    def test_build_ai_reasoning_generates_explanation_when_missing(self):
        reasoning = AiSearchService._build_ai_reasoning({
            'discover_params': {'genres': ['Thriller'], 'year_from': 1990},
            'suggested_titles': [{'title': 'Se7en', 'year': 1995, 'rationale': 'Dark thriller.'}],
        })

        self.assertIn('Thriller', reasoning['explanation'])
        self.assertIn('1990', reasoning['explanation'])
        self.assertIn('Se7en', reasoning['explanation'])


# ---------------------------------------------------------------------------
# _search_single branch coverage (lines 113-114, 126-127, 145, 163, 169)
# ---------------------------------------------------------------------------

class TestSearchSingleBranchCoverage(unittest.IsolatedAsyncioTestCase):

    def _mock_tmdb(self, *, filter_pass=True, search_return=None, omdb_client=None):
        mock = MagicMock()
        mock.search_movie = AsyncMock(return_value=search_return if search_return is not None else [_tmdb_item(1)])
        mock.search_tv = AsyncMock(return_value=[])
        mock._apply_filters = MagicMock(return_value={'passed': filter_pass})
        mock.omdb_client = omdb_client
        mock.__aenter__ = AsyncMock(return_value=mock)
        mock.__aexit__ = AsyncMock(return_value=False)
        return mock

    async def test_history_exception_is_caught_and_search_continues(self):
        # lines 113-114: exception from _get_history is swallowed
        service = _make_service()
        interp = {'discover_params': {}, 'suggested_titles': [{'title': 'Film', 'year': 2020, 'rationale': 'ok'}]}
        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interp)), \
             patch.object(service, '_get_history', AsyncMock(side_effect=Exception('history boom'))), \
             patch.object(service, '_make_tmdb_client', return_value=self._mock_tmdb()), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('q', 'movie', None, 12, use_history=True)
        self.assertIn('results', result)

    async def test_db_exception_is_caught_and_search_continues(self):
        # lines 126-127: exception from DatabaseManager is swallowed
        service = _make_service()
        interp = {'discover_params': {}, 'suggested_titles': [{'title': 'Film', 'year': 2020}]}
        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interp)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=self._mock_tmdb()), \
             patch('api_service.db.database_manager.DatabaseManager',
                   side_effect=Exception('db boom')):
            result = await service._search_single('q', 'movie', None, 12)
        self.assertIn('results', result)

    async def test_item_without_id_is_skipped(self):
        # line 163: not item_id → continue
        service = _make_service()
        no_id_item = {'title': 'No ID Film', 'vote_average': 7.0}   # no 'id' key
        interp = {'discover_params': {}, 'suggested_titles': [{'title': 'Film', 'year': 2020}]}
        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interp)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=self._mock_tmdb(search_return=[no_id_item])), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('q', 'movie', None, 12)
        self.assertEqual(len(result['results']), 0)

    async def test_filter_failure_excludes_item(self):
        # line 169: _apply_filters returns False → continue
        service = _make_service()
        interp = {'discover_params': {}, 'suggested_titles': [{'title': 'Film', 'year': 2020}]}
        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interp)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=self._mock_tmdb(filter_pass=False)), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            result = await service._search_single('q', 'movie', None, 12, exclude_watched=False)
        self.assertEqual(len(result['results']), 0)

    async def test_omdb_client_context_manager_entered_when_present(self):
        # line 145: omdb_client async context manager is entered
        service = _make_service()
        mock_omdb = MagicMock()
        mock_omdb.__aenter__ = AsyncMock(return_value=mock_omdb)
        mock_omdb.__aexit__ = AsyncMock(return_value=False)
        interp = {'discover_params': {}, 'suggested_titles': [{'title': 'Film', 'year': 2020, 'rationale': 'ok'}]}
        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interp)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client',
                          return_value=self._mock_tmdb(omdb_client=mock_omdb)), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            await service._search_single('q', 'movie', None, 12)
        mock_omdb.__aenter__.assert_awaited_once()


# ---------------------------------------------------------------------------
# _get_history routing (lines 206-216)
# ---------------------------------------------------------------------------

class TestGetHistoryRouting(unittest.IsolatedAsyncioTestCase):

    def _service_with_service(self, selected_service):
        config = {**_DEFAULT_CONFIG, 'SELECTED_SERVICE': selected_service}
        with patch('api_service.services.ai_search.ai_search_service.ConfigService.get_runtime_config',
                   return_value=config):
            return AiSearchService()

    async def test_routes_to_plex(self):
        service = self._service_with_service('plex')
        with patch.object(service, '_get_plex_history', AsyncMock(return_value=[])) as mock:
            await service._get_history(['own-id'])
        mock.assert_awaited_once_with(['own-id'])

    async def test_emby_routes_to_jellyfin(self):
        service = self._service_with_service('emby')
        with patch.object(service, '_get_jellyfin_history', AsyncMock(return_value=[])) as mock:
            await service._get_history(['own-id'])
        mock.assert_awaited_once_with(['own-id'])

    async def test_empty_scope_never_accesses_any_media_server(self):
        for provider in ('jellyfin', 'emby', 'plex'):
            for user_ids in (None, []):
                with self.subTest(provider=provider, user_ids=user_ids):
                    service = self._service_with_service(provider)
                    with patch.object(service, '_get_jellyfin_history', AsyncMock()) as jellyfin, \
                         patch.object(service, '_get_plex_history', AsyncMock()) as plex:
                        self.assertEqual(await service._get_history(user_ids), [])
                        jellyfin.assert_not_awaited()
                        plex.assert_not_awaited()

    async def test_no_service_returns_empty_list(self):
        service = self._service_with_service('')
        result = await service._get_history(['own-id'])
        self.assertEqual(result, [])


# ---------------------------------------------------------------------------
# _get_jellyfin_history (lines 220-272)
# ---------------------------------------------------------------------------

class TestGetJellyfinHistory(unittest.IsolatedAsyncioTestCase):

    def _service(self, api_url='http://jf', token='tok'):
        config = {
            **_DEFAULT_CONFIG,
            'SELECTED_SERVICE': 'jellyfin',
            'JELLYFIN_API_URL': api_url,
            'JELLYFIN_TOKEN': token,
            'JELLYFIN_LIBRARIES': [],
        }
        with patch('api_service.services.ai_search.ai_search_service.ConfigService.get_runtime_config',
                   return_value=config):
            return AiSearchService()

    async def test_no_credentials_returns_empty(self):
        service = self._service(api_url='', token='')
        result = await service._get_jellyfin_history(['own-id'])
        self.assertEqual(result, [])

    async def test_movie_and_episode_items_with_user_ids(self):
        service = self._service()
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get_recent_items = AsyncMock(return_value={
            'lib': [
                {'Type': 'Movie', 'Name': 'Se7en', 'ProductionYear': 1995},
                {'Type': 'Episode', 'SeriesName': 'Breaking Bad', 'Name': 'Ep1', 'ProductionYear': 2008},
            ]
        })
        with patch('api_service.services.jellyfin.jellyfin_client.JellyfinClient',
                   return_value=mock_client):
            result = await service._get_jellyfin_history([{'id': '1', 'name': 'User'}])
        titles = {r['title'] for r in result}
        types = {r['type'] for r in result}
        self.assertIn('Se7en', titles)
        self.assertIn('Breaking Bad', titles)
        self.assertIn('movie', types)
        self.assertIn('tv', types)

    async def test_empty_scope_never_creates_a_client_or_enumerates_users(self):
        service = self._service()
        with patch('api_service.services.jellyfin.jellyfin_client.JellyfinClient') as client:
            for user_ids in (None, []):
                self.assertEqual(await service._get_jellyfin_history(user_ids), [])
            client.assert_not_called()


# ---------------------------------------------------------------------------
# _get_plex_history (lines 276-314)
# ---------------------------------------------------------------------------

class TestGetPlexHistory(unittest.IsolatedAsyncioTestCase):

    def _service(self, token='tok'):
        config = {
            **_DEFAULT_CONFIG,
            'PLEX_TOKEN': token,
            'PLEX_API_URL': 'http://plex',
            'PLEX_LIBRARIES': [],
        }
        with patch('api_service.services.ai_search.ai_search_service.ConfigService.get_runtime_config',
                   return_value=config):
            return AiSearchService()

    async def test_no_token_returns_empty(self):
        service = self._service(token='')
        result = await service._get_plex_history(['own-id'])
        self.assertEqual(result, [])

    async def test_movie_and_episode_items(self):
        service = self._service()
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get_recent_items = AsyncMock(return_value=[
            {'type': 'movie', 'title': 'Inception', 'year': 2010},
            {'type': 'episode', 'grandparentTitle': 'Breaking Bad', 'year': 2008},
        ])
        with patch('api_service.services.plex.plex_client.PlexClient',
                   return_value=mock_client):
            result = await service._get_plex_history(['own-id'])
        titles = {r['title'] for r in result}
        types = {r['type'] for r in result}
        self.assertIn('movie', types)
        self.assertIn('tv', types)
        self.assertIn('Inception', titles)
        self.assertIn('Breaking Bad', titles)

    async def test_get_recent_items_exception_returns_empty(self):
        service = self._service()
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get_recent_items = AsyncMock(side_effect=Exception('plex fail'))
        with patch('api_service.services.plex.plex_client.PlexClient',
                   return_value=mock_client):
            result = await service._get_plex_history(['own-id'])
        self.assertEqual(result, [])

    async def test_empty_scope_never_creates_a_client(self):
        service = self._service()
        with patch('api_service.services.plex.plex_client.PlexClient') as client:
            for user_ids in (None, []):
                self.assertEqual(await service._get_plex_history(user_ids), [])
            client.assert_not_called()


# ---------------------------------------------------------------------------
# _make_tmdb_client (lines 318-336)
# ---------------------------------------------------------------------------

class TestMakeTmdbClient(unittest.TestCase):

    def test_returns_tmdb_client_instance(self):
        from api_service.services.tmdb.tmdb_client import TMDbClient
        service = _make_service()
        client = service._make_tmdb_client()
        self.assertIsInstance(client, TMDbClient)

    def test_imdb_rating_source_creates_omdb_client(self):
        config = {**_DEFAULT_CONFIG, 'FILTER_RATING_SOURCE': 'imdb', 'OMDB_API_KEY': 'omdb_key'}
        with patch('api_service.services.ai_search.ai_search_service.ConfigService.get_runtime_config',
                   return_value=config):
            service = AiSearchService()
        with patch('api_service.services.omdb.omdb_client.OmdbClient') as MockOmdb:
            service._make_tmdb_client()
        MockOmdb.assert_called_once_with('omdb_key')


class TestDiscoverParamsMapping(unittest.TestCase):

    def test_maps_llm_filters_to_tmdb_discover_params(self):
        mapped = AiSearchService._map_llm_discover_params({
            'genres': [28, 53],
            'original_language': 'EN',
            'min_rating': 7.5,
            'year_from': 1990,
            'year_to': 1999,
        })
        self.assertEqual(mapped['with_genres'], '28|53')
        self.assertEqual(mapped['with_original_language'], 'en')
        self.assertEqual(mapped['vote_average_gte'], 7.5)
        self.assertNotIn('vote_count_gte', mapped)
        self.assertEqual(mapped['primary_release_date_gte'], '1990-01-01')
        self.assertEqual(mapped['primary_release_date_lte'], '1999-12-31')

    def test_unknown_genres_are_ignored(self):
        mapped = AiSearchService._map_llm_discover_params({
            'genres': ['Disaster'],
            'year_from': 2007,
        })
        self.assertNotIn('with_genres', mapped)
        self.assertEqual(mapped['primary_release_date_gte'], '2007-01-01')

    def test_passes_filters_for_formatted_tmdb_search_result(self):
        service = _make_service()
        item = {
            'rating': 7.4,
            'votes': 1000,
            'genre_ids': [878],
            'original_language': 'en',
            'release_date': '2016-11-11',
        }

        self.assertTrue(service._passes_tmdb_discover_params(item, 'movie', {
            'vote_average_gte': 7.0,
            'vote_count_gte': 200,
            'with_genres': '878',
        }))

    def test_genre_filter_uses_tv_genres_for_shows(self):
        service = _make_service()
        cases = [
            (['Sci-Fi'], [10765, 18], True),
            (['Action'], [10759], True),
            (['War'], [10768], True),
            (['Drama'], [18], True),
            (['Sci-Fi'], [35], False),
            (['Thriller'], [18, 80], True),
            (['Horror', 'Comedy'], [18], True),
        ]
        for genres, item_genres, expected in cases:
            with self.subTest(genres=genres, item_genres=item_genres):
                params = service._map_llm_discover_params({'genres': genres})
                item = {'id': 1, 'title': 'Show', 'genre_ids': item_genres}
                self.assertEqual(service._passes_tmdb_discover_params(item, 'tv', params), expected)

    def test_genre_filter_keeps_checking_similar_shows_for_a_mixed_request(self):
        service = _make_service()
        params = service._map_llm_discover_params({'genres': ['Horror', 'Comedy']})
        talk_show = {'genre_ids': [10767]}
        self.assertFalse(service._passes_tmdb_discover_params(talk_show, 'tv', params, 'tmdb_similar'))
        self.assertTrue(service._passes_tmdb_discover_params({'genre_ids': [35]}, 'tv', params, 'tmdb_similar'))
        self.assertTrue(service._passes_tmdb_discover_params({'genre_ids': [18]}, 'tv', params, 'ai_suggestion'))

    def test_genre_filter_keeps_movie_genres_for_movies(self):
        service = _make_service()
        params = service._map_llm_discover_params({'genres': ['Thriller']})
        self.assertTrue(service._passes_tmdb_discover_params({'genre_ids': [53]}, 'movie', params))
        self.assertFalse(service._passes_tmdb_discover_params({'genre_ids': [18]}, 'movie', params))

    def test_excludes_formatted_tv_result_before_year_range(self):
        service = _make_service()
        item = {
            'id': 1,
            'title': 'Spooks',
            # TMDbClient stores a TV first-air date under its normalized key.
            'release_date': '2002-05-13',
        }

        self.assertFalse(service._passes_tmdb_discover_params(item, 'tv', {
            'primary_release_date_gte': '2026-01-01',
        }))


# ---------------------------------------------------------------------------
# Library (Seer availability) exclusion
# ---------------------------------------------------------------------------

def _make_service_with_seer(**overrides):
    config = {**_DEFAULT_CONFIG, 'SEER_API_URL': 'http://seer', 'SEER_TOKEN': 'key', **overrides}
    with patch('api_service.services.ai_search.ai_search_service.ConfigService.get_runtime_config',
               return_value=config):
        return AiSearchService()


class TestGetOwnedTmdbIds(unittest.IsolatedAsyncioTestCase):

    async def test_uses_media_server_only_when_seer_is_not_configured(self):
        service = _make_service()
        with patch('api_service.services.ai_search.ai_search_service.load_library_content',
                   AsyncMock(return_value={'movie': {'603'}})) as load, \
             patch('api_service.services.seer.seer_client.SeerClient') as MockSeer:
            result = await service._get_owned_tmdb_ids()

        self.assertEqual(result, {'movie': {'603'}})
        load.assert_awaited_once_with(service.config)
        MockSeer.assert_not_called()

    async def test_direct_radarr_sonarr_mode_never_contacts_seer_even_with_saved_credentials(self):
        service = _make_service_with_seer(REQUEST_BACKEND='arr')
        with patch('api_service.services.ai_search.ai_search_service.load_library_content',
                   AsyncMock(return_value={'movie': {'27205'}})) as load,              patch('api_service.services.seer.seer_client.SeerClient') as MockSeer:
            result = await service._get_owned_tmdb_ids()

        self.assertEqual(result, {'movie': {'27205'}})
        load.assert_awaited_once_with(service.config)
        MockSeer.assert_not_called()

    async def test_skipped_when_exclude_downloaded_is_off(self):
        service = _make_service_with_seer(EXCLUDE_DOWNLOADED=False)
        with patch('api_service.services.ai_search.ai_search_service.load_library_content', AsyncMock()) as load, \
             patch('api_service.services.seer.seer_client.SeerClient') as MockSeer:
            self.assertEqual(await service._get_owned_tmdb_ids(), {})
        load.assert_not_awaited()
        MockSeer.assert_not_called()

    async def test_uses_the_shared_policy_with_seer(self):
        service = _make_service_with_seer()
        seer = MagicMock()
        with patch('api_service.services.ai_search.ai_search_service.load_library_content',
                   AsyncMock(return_value={'movie': {'603'}, 'tv': {'1399'}})) as load, \
             patch('api_service.services.seer.seer_client.SeerClient') as MockSeer:
            MockSeer.return_value.__aenter__ = AsyncMock(return_value=seer)
            MockSeer.return_value.__aexit__ = AsyncMock(return_value=False)
            result = await service._get_owned_tmdb_ids()

        self.assertEqual(result, {'movie': {'603'}, 'tv': {'1399'}})
        MockSeer.assert_called_once_with('http://seer', 'key')
        load.assert_awaited_once_with(service.config, seer)

    async def test_errors_do_not_break_search(self):
        service = _make_service_with_seer()
        with patch('api_service.services.seer.seer_client.SeerClient', side_effect=RuntimeError('boom')):
            self.assertEqual(await service._get_owned_tmdb_ids(), {})

    async def test_search_loads_owned_ids_once_and_shares_them(self):
        service = _make_service()
        owned = {'movie': {'1'}, 'tv': {'2'}}
        empty = {'results': [], 'ai_reasoning': {}, 'total': 0}
        with patch.object(service, '_get_owned_tmdb_ids', AsyncMock(return_value=owned)) as mock_owned, \
             patch.object(service, '_search_single', AsyncMock(return_value=empty)) as mock_ss, \
             patch.object(service, '_record_seen_items'):
            await service.search('thriller', media_type='both')

        mock_owned.assert_called_once()
        passed = [call.kwargs['owned_ids'] for call in mock_ss.await_args_list]
        self.assertEqual(len(passed), 2)
        self.assertIs(passed[0], passed[1])

    async def test_search_single_awaits_a_background_library_load(self):
        service = _make_service()
        interpretation = {'discover_params': {}, 'suggested_titles': [{'title': 'Se7en', 'year': 1995}]}
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(return_value=[_tmdb_item(1, 'Se7en')])
        mock_tmdb._apply_filters = MagicMock(return_value={'passed': True})
        mock_tmdb.omdb_client = None
        mock_tmdb.__aenter__ = AsyncMock(return_value=mock_tmdb)
        mock_tmdb.__aexit__ = AsyncMock(return_value=False)

        async def load_owned():
            return {'movie': {'1'}}

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            MockDB.return_value.get_ai_dislike_ids.return_value = []
            MockDB.return_value.get_ai_likes.return_value = []
            result = await service._search_single(
                'dark thriller', 'movie', None, 12, owned_ids=asyncio.ensure_future(load_owned()),
            )

        self.assertEqual(result['results'], [])


class TestSearchSingleOwnedExclusion(unittest.IsolatedAsyncioTestCase):

    async def _run(self, owned_ids):
        service = _make_service()
        interpretation = {
            'discover_params': {},
            'suggested_titles': [{'title': 'Se7en', 'year': 1995, 'rationale': 'great film'}],
        }
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(return_value=[_tmdb_item(1, 'Se7en')])
        mock_tmdb._apply_filters = MagicMock(return_value={'passed': True})
        mock_tmdb.omdb_client = None
        mock_tmdb.__aenter__ = AsyncMock(return_value=mock_tmdb)
        mock_tmdb.__aexit__ = AsyncMock(return_value=False)

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            MockDB.return_value.get_requested_tmdb_ids_by_type.return_value = set()
            MockDB.return_value.get_ai_dislike_ids.return_value = []
            MockDB.return_value.get_ai_likes.return_value = []
            return await service._search_single('dark thriller', 'movie', None, 12, owned_ids=owned_ids)

    async def test_owned_title_is_excluded(self):
        result = await self._run({'movie': {'1'}})
        self.assertEqual(result['results'], [])

    async def test_owned_id_of_other_media_type_does_not_exclude(self):
        result = await self._run({'tv': {'1'}})
        self.assertEqual([item['id'] for item in result['results']], [1])


if __name__ == '__main__':
    unittest.main()


class TestSearchSinglePersonalFeedback(unittest.IsolatedAsyncioTestCase):

    async def _run(self, signals):
        from api_service.db.components.suggestion_feedback_mixin import SuggestionFeedbackMixin
        service = _make_service()
        interpretation = {
            'discover_params': {},
            'suggested_titles': [{'title': 'Se7en', 'year': 1995, 'rationale': 'great film'}],
        }
        mock_tmdb = MagicMock()
        mock_tmdb.search_movie = AsyncMock(return_value=[_tmdb_item(1, 'Se7en')])
        mock_tmdb._apply_filters = MagicMock(return_value={'passed': True})
        mock_tmdb.omdb_client = None
        mock_tmdb.__aenter__ = AsyncMock(return_value=mock_tmdb)
        mock_tmdb.__aexit__ = AsyncMock(return_value=False)

        with patch('api_service.services.ai_search.ai_search_service.interpret_search_query',
                   AsyncMock(return_value=interpretation)), \
             patch.object(service, '_get_history', AsyncMock(return_value=[])), \
             patch.object(service, '_make_tmdb_client', return_value=mock_tmdb), \
             patch('api_service.db.database_manager.DatabaseManager') as MockDB:
            db = MockDB.return_value
            db.get_requested_tmdb_ids_by_type.return_value = set()
            db.get_ai_dislike_ids.return_value = []
            db.get_ai_likes.return_value = []
            db.NEGATIVE_FEEDBACK = SuggestionFeedbackMixin.NEGATIVE_FEEDBACK
            db.get_suggestion_feedback_signals.return_value = signals
            db.get_taste_profile.return_value = {'loved': [], 'interested': [], 'saved': [], 'disliked': [], 'uninterested': []}
            result = await service._search_single('dark thriller', 'movie', None, 12, feedback_scope=(5, ''))
            db.get_suggestion_feedback_signals.assert_called_once_with(5, '', 'movie')
            return result

    async def test_title_rated_already_seen_is_hidden(self):
        self.assertEqual((await self._run({'1': 'already_seen'}))['results'], [])

    async def test_title_saved_for_later_still_shows(self):
        result = await self._run({'1': 'save_for_later'})
        self.assertEqual([item['id'] for item in result['results']], [1])
