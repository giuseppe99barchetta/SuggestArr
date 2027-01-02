"""Pick the TMDb search result that is the title an LLM actually suggested."""
import re
from typing import Any, Dict, List, Optional

# An LLM may cite the festival or the local release, one year off TMDb's date.
_YEAR_TOLERANCE = 1


def _title_key(title: Any) -> str:
    """Reduce a title to what identifies it: no case, punctuation or trailing ``(year)``.

    :param title: Raw title; None yields ''.
    :return: Comparable title.
    """
    text = re.sub(r'\s*\((19|20)\d{2}\)\s*$', '', str(title or ''))
    return ' '.join(re.sub(r'[\W_]+', ' ', text.replace('&', ' and ')).casefold().split())


def _to_year(value: Any) -> Optional[int]:
    """Read the year from an int, ``'2018'`` or ``'2018-04-13'``.

    :param value: Year or ISO date.
    :return: The year, or None when there is none.
    """
    match = re.match(r'\d{4}', str(value or ''))
    return int(match.group()) if match else None


def best_title_match(results: Optional[List[Dict]], title: Any, year: Any = None) -> Optional[Dict]:
    """Choose the search result matching a suggested title and year.

    TMDb orders results by relevance and popularity, and its ``year`` parameter also matches
    re-releases, so a popular title that merely contains a short one can come first: 'October'
    (2018) returns 'The Hunt for Red October' (1990) before 'October' (2018).

    Only a result with the same title, released within a year of the suggestion, replaces the
    first one. Anything else keeps TMDb's order, which also finds titles by their translations.

    :param results: Formatted results of ``search_movie`` or ``search_tv``, in TMDb's order.
    :param title: Suggested title.
    :param year: Suggested release year; without it the first result is kept.
    :return: The chosen result, or None when there are no results.
    """
    if not results:
        return None
    wanted_title, wanted_year = _title_key(title), _to_year(year)
    if not wanted_title or wanted_year is None:
        return results[0]
    candidates = []
    for result in results:
        result_year = _to_year(result.get('release_date'))
        if result_year is None or _title_key(result.get('title')) != wanted_title:
            continue
        distance = abs(result_year - wanted_year)
        if distance <= _YEAR_TOLERANCE:
            candidates.append((distance, result))
    # min() keeps TMDb's order between equally close years.
    return min(candidates, key=lambda candidate: candidate[0])[1] if candidates else results[0]
