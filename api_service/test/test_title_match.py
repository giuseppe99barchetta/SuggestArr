"""Tests for picking the TMDb search result an LLM suggestion refers to.

The result lists follow TMDb's real order: a popular title that contains a short one comes
first, even with the release year in the query.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api_service.handler.base_handler import BaseMediaHandler
from api_service.services.ai_search.ai_search_service import AiSearchService
from api_service.services.tmdb.title_match import best_title_match


def result(item_id, title, date):
    """Build a formatted search result."""
    return {'id': item_id, 'title': title, 'release_date': date}


OCTOBER = [
    result(1, 'The Hunt for Red October', '1990-03-02'),
    result(2, 'October', '2018-04-13'),
    result(3, 'October Kiss', '2015-10-17'),
    result(4, 'October', '2018-12-31'),
]


@pytest.mark.parametrize('results, title, year, expected', [
    (OCTOBER, 'October', 2018, 2),
    ([result(1, "Rosemary's Baby", '1968-06-12'), result(2, 'Baby', '2015-01-23')], 'Baby', 2015, 2),
    ([result(1, 'After Lucia', '2012-10-03'), result(2, 'Lucia', '2013-10-19')], 'Lucia', 2013, 2),
    # The year tells remakes apart, and the exact year wins over an adjacent one.
    ([result(1, 'Dune', '2021-09-15'), result(2, 'Dune', '1984-12-14')], 'Dune', 1984, 2),
    ([result(1, 'Solo', '2017-05-01'), result(2, 'Solo', '2018-05-01')], 'Solo', 2018, 2),
    # One year off is still the same film.
    ([result(1, 'Other Lucia', '2013-01-01'), result(2, 'Lucia', '2014-01-01')], 'Lucia', 2013, 2),
    # Case, punctuation, '&' and a trailing year do not matter.
    ([result(1, 'Making WALL-E', '2008-01-01'), result(2, 'WALL·E', '2008-06-22')], 'wall-e (2008)', '2008', 2),
    ([result(1, 'X', '2016-01-01'), result(2, 'Kapoor & Sons', '2016-03-18')], 'Kapoor and Sons', 2016, 2),
    ([result(1, 'X', '2013-01-01'), result(2, 'ಲೂಸಿಯಾ', '2013-09-06')], 'ಲೂಸಿಯಾ', 2013, 2),
])
def test_prefers_the_same_title_and_year(results, title, year, expected):
    assert best_title_match(results, title, year)['id'] == expected


@pytest.mark.parametrize('results, title, year', [
    # A translated title: TMDb found it, but lists it under another name.
    ([result(1, 'Like Stars on Earth', '2007-12-21'), result(2, 'Stars', '2007-01-01')], 'Taare Zameen Par', 2007),
    # The same title from another time is not the suggested one.
    ([result(1, 'The Hunt for Red October', '1990-03-02'), result(2, 'October', '1928-01-20')], 'October', 2018),
    # Nothing to compare with.
    (OCTOBER, 'October', None),
    (OCTOBER, 'October', 'unknown'),
    (OCTOBER, '?!', 2018),
    (OCTOBER, None, 2018),
    # Results without a date or title are never preferred.
    ([result(1, 'First', '2018-01-01'), result(2, 'October', None), result(3, 'October', ''),
      {'id': 4, 'title': None, 'release_date': '2018-01-01'}], 'October', 2018),
])
def test_otherwise_keeps_the_first_result(results, title, year):
    assert best_title_match(results, title, year)['id'] == 1


@pytest.mark.parametrize('results', [[], None])
def test_no_results_gives_none(results):
    assert best_title_match(results, 'October', 2018) is None


class Handler(BaseMediaHandler):
    """Minimal concrete handler; the base class is abstract."""

    def _populate_existing_content_sets(self):
        self.existing_content_sets = {}

    async def _request_llm_recommendation(self, *args, **kwargs):
        return None


@pytest.mark.parametrize('item_type, search', [('movie', 'search_movie'), ('tv', 'search_tv')])
def test_recommendation_job_uses_the_matching_result(item_type, search):
    """The job filters and requests the suggested title, not the most popular similar one."""
    handler = Handler(seer_client=MagicMock(), tmdb_client=MagicMock(), logger=MagicMock(),
                      max_similar_movie=5, max_similar_tv=5, use_llm=True)
    setattr(handler.tmdb_client, search, AsyncMock(return_value=[dict(item) for item in OCTOBER]))
    handler.tmdb_client._apply_filters = MagicMock(return_value={'passed': False})
    recommendations = [{'title': 'October', 'year': 2018, 'source_title': 'Piku'}]

    with patch('api_service.handler.base_handler.get_recommendations_from_history',
               AsyncMock(return_value=recommendations)), \
         patch.object(Handler, '_resolve_llm_source', AsyncMock(return_value={'id': 9})):
        asyncio.run(handler.process_llm_recommendations([{'title': 'Piku'}], item_type, 5))

    handler.tmdb_client._apply_filters.assert_called_once()
    assert handler.tmdb_client._apply_filters.call_args.args[0]['id'] == 2


def test_ai_search_uses_the_matching_result():
    client = MagicMock()
    client.search_movie = AsyncMock(return_value=OCTOBER)
    found = asyncio.run(AiSearchService._resolve_suggested_title(
        MagicMock(), {'title': 'October', 'year': 2018}, 'movie', client,
    ))
    assert found['id'] == 2
