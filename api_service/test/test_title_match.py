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


def original(item_id, title, original_title, date):
    """Build a formatted search result that TMDb lists under a translated title."""
    return {**result(item_id, title, date), 'original_title': original_title}


@pytest.mark.parametrize('results, title, year', [
    # Accents, also on letters that Unicode does not decompose.
    ([result(1, 'Making Amelie', '2001-01-01'), result(2, 'Amélie', '2001-04-25')], 'Amelie', 2001),
    ([result(1, 'Other Brothers', '2004-01-01'), result(2, 'Brødre', '2004-08-27')], 'Brodre', 2004),
    # Apostrophes, straight or curly, and words written together.
    ([result(1, 'X', '2001-01-01'), result(2, 'Ocean\u2019s Eleven', '2001-12-07')], 'Oceans Eleven', 2001),
    ([result(1, 'X', '2002-01-01'), result(2, 'Spider-Man', '2002-05-01')], 'Spiderman', 2002),
    # The original title, when TMDb lists the film under a translated one.
    ([result(1, 'Stars', '2007-01-01'), original(2, 'Like Stars on Earth', 'Taare Zameen Par', '2007-12-21')],
     'Taare Zameen Par', 2007),
    ([result(1, 'Making Amelie', '2001-01-01'),
      original(2, 'Amélie', "Le Fabuleux Destin d'Amélie Poulain", '2001-04-25')],
     'Le fabuleux destin d\u2019Amelie Poulain', 2001),
    # Symbols and emoji variants are punctuation.
    ([result(1, 'X', '2014-01-01'), result(2, 'The LEGO\u2122 Movie', '2014-02-06')], 'The LEGO Movie', 2014),
    ([result(1, 'X', '2014-01-01'), result(2, "'71", '2014-10-10')], '\u00b471', 2014),
    ([result(1, 'X', '2018-01-01'), result(2, '\u2764 Love', '2018-05-01')], '\u2764\ufe0f Love', 2018),
])
def test_matches_spelling_variants_and_original_titles(results, title, year):
    assert best_title_match(results, title, year)['id'] == 2


@pytest.mark.parametrize('results, title', [
    # The exact spelling wins over a variant, and the listed title over an original one.
    ([result(1, 'Sólo', '2018-03-01'), result(2, 'Solo', '2018-05-01')], 'Solo'),
    ([original(1, 'Money', 'Gold', '2018-03-01'), result(2, 'Gold', '2018-08-15')], 'Gold'),
    ([original(1, 'Alone', 'Solo', '2018-03-01'), result(2, 'Sólo', '2018-05-01')], 'Solo'),
    # Even when the closer match is a year off.
    ([original(1, 'Money', 'Gold', '2018-03-01'), result(2, 'Gold', '2019-01-15')], 'Gold'),
])
def test_closest_title_wins(results, title):
    assert best_title_match(results, title, 2018)['id'] == 2


@pytest.mark.parametrize('first_date, expected', [('2018-05-15', 1), ('1990-05-15', 2)])
def test_short_name_of_the_first_result_beats_an_original_title(first_date, expected):
    """'Solo' is the Star Wars film, not a foreign film whose original title is 'Solo'."""
    results = [result(1, 'Solo: A Star Wars Story', first_date), original(2, 'Alone', 'Solo', '2018-03-01')]
    assert best_title_match(results, 'Solo', 2018)['id'] == expected


@pytest.mark.parametrize('other, title', [
    ('ಲೂಸಿಯಾ', 'ಲೀಸಿಯಾ'),  # Kannada vowel signs
    ('ガス', 'カス'),  # Japanese voicing marks
])
def test_marks_that_change_the_word_are_kept(other, title):
    """Outside the Latin script a combining mark is part of the word, not an accent."""
    results = [result(1, 'First', '2013-01-01'), result(2, other, '2013-09-06')]
    assert best_title_match(results, title, 2013)['id'] == 1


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
