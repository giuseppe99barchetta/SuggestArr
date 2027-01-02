"""Pick the TMDb search result that is the title an LLM actually suggested."""
import re
import unicodedata
from typing import Any, Dict, List, Optional

# An LLM may cite the festival or the local release, one year off TMDb's date.
_YEAR_TOLERANCE = 1

# Accented Latin letters that Unicode does not decompose into a letter and a mark.
_LATIN_LETTERS = str.maketrans({'ø': 'o', 'ł': 'l', 'đ': 'd', 'ı': 'i', 'æ': 'ae', 'œ': 'oe'})


def _is_mark(char: str) -> bool:
    """Tell whether a character is an accent or a vowel sign, and not an emoji variant.

    :param char: Single character.
    :return: True for a combining mark that belongs to a letter.
    """
    return unicodedata.category(char) in ('Mn', 'Mc') and not unicodedata.name(char, '').startswith('VARIATION')


def _title_key(title: Any) -> str:
    """Reduce a title to what identifies it: no case, punctuation or trailing ``(year)``.

    :param title: Raw title; None yields ''.
    :return: Comparable title.
    """
    text = re.sub(r'\s*\((19|20)\d{2}\)\s*$', '', str(title or ''))
    text = unicodedata.normalize('NFC', text.replace('&', ' and ')).casefold()
    # Combining marks are not alphanumeric, but in many scripts they are the vowels.
    return ' '.join(''.join(char if char.isalnum() or _is_mark(char) else ' ' for char in text).split())


def _loose_title_key(title: Any) -> str:
    """Reduce a title further, so that spelling variants compare equal.

    Drops spaces ('Spider-Man', 'Spiderman') and accents on Latin letters. Marks of other
    scripts stay, because there they tell different words apart.

    :param title: Raw title; None yields ''.
    :return: Comparable title without spaces and accents.
    """
    kept = []
    after_latin = False
    for char in unicodedata.normalize('NFKD', _title_key(title).replace(' ', '')):
        if _is_mark(char):
            if after_latin:
                continue
        else:
            after_latin = unicodedata.name(char, '').startswith('LATIN')
        kept.append(char)
    return ''.join(kept).translate(_LATIN_LETTERS)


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
    first one. The listed title is compared first, then its spelling variants, then the original
    title, unless the first result is the suggestion plus a subtitle ('Solo' and 'Solo: A Star
    Wars Story'). Anything else keeps TMDb's order, which also finds titles by their translations.

    :param results: Formatted results of ``search_movie`` or ``search_tv``, in TMDb's order.
    :param title: Suggested title.
    :param year: Suggested release year; without it the first result is kept.
    :return: The chosen result, or None when there are no results.
    """
    if not results:
        return None
    wanted_year = _to_year(year)
    if wanted_year is None:
        return results[0]
    dated = []
    for result in results:
        result_year = _to_year(result.get('release_date'))
        if result_year is not None and abs(result_year - wanted_year) <= _YEAR_TOLERANCE:
            dated.append((abs(result_year - wanted_year), result))
    # Closest year first; the sort keeps TMDb's order between equally close years.
    dated = [result for _, result in sorted(dated, key=lambda candidate: candidate[0])]

    def find(to_key, field: str) -> Optional[Dict]:
        """Return the closest dated result whose field has the suggested title's key."""
        wanted = to_key(title)
        return next((result for result in dated if wanted and to_key(result.get(field)) == wanted), None)

    match = find(_title_key, 'title') or find(_loose_title_key, 'title')
    if match:
        return match
    first = results[0]
    first_has_subtitle = _title_key(first.get('title')).startswith(f'{_title_key(title)} ')
    if first_has_subtitle and any(result is first for result in dated):
        return first
    return find(_loose_title_key, 'original_title') or first
