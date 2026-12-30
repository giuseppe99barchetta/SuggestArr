"""SeriesProgress: has one account played every available episode of a show?"""
import asyncio
from unittest.mock import patch

import pytest

from api_service.services import series_progress
from api_service.services.series_progress import SeriesProgress

ENV = {'JELLYFIN_API_URL': 'http://jf:8096', 'JELLYFIN_TOKEN': 't',
       'PLEX_API_URL': 'http://plex:32400', 'PLEX_TOKEN': 't'}


def _finished(fake, provider='jellyfin', account='u1', tmdb_ids=('10',), limit=5):
    async def _json(self, url, headers, params=None):
        return fake(url.split(':', 2)[2].split('/', 1)[1], params or {})

    with patch.object(SeriesProgress, '_json', _json):
        return asyncio.run(SeriesProgress().finished(provider, account, ENV, list(tmdb_ids), limit))


def _ep(number, played, season=1, **extra):
    return {'Id': f'e{season}-{number}', 'ParentIndexNumber': season, 'IndexNumber': number,
            'UserData': {'Played': played}, **extra}


def _page(items, params):
    start = params.get('StartIndex', params.get('startIndex', 0))
    return items[start:start + params.get('Limit', params.get('limit', len(items)))]


def _jellyfin_list(items, params):
    return {'Items': _page(items, params), 'TotalRecordCount': len(items)}


def _plex_list(items, params):
    start = params.get('X-Plex-Container-Start', 0)
    page = items[start:start + params.get('X-Plex-Container-Size', len(items))]
    return {'MediaContainer': {'Metadata': page, 'size': len(page), 'totalSize': len(items)}}


def _jellyfin(shows, calls=None):
    """``shows``: series id -> (tmdb id, episodes or an Exception)."""
    def fake(path, params):
        if calls is not None:
            calls.append((path, params))
        if path == 'Users/u1/Items':
            return _jellyfin_list(
                [{'Id': sid, 'ProviderIds': {'Tmdb': tmdb}} for sid, (tmdb, _) in shows.items()], params)
        episodes = shows[path.split('/')[1]][1]
        if isinstance(episodes, Exception):
            raise episodes
        return _jellyfin_list(episodes, params)
    return fake


@pytest.mark.parametrize('episodes, expected', [
    ([_ep(1, True), _ep(2, True)], True),
    ([_ep(1, True), _ep(2, False)], False),
    ([_ep(1, True), _ep(1, False, season=0)], True),                      # specials do not count
    ([_ep(1, True), _ep(2, False, LocationType='Virtual')], True),        # not available yet / missing
    ([_ep(1, False, season=0)], False),                                   # nothing but specials
    ([], False),
])
def test_jellyfin_finished_means_every_available_regular_episode_is_played(episodes, expected):
    assert _finished(_jellyfin({'s1': ('10', episodes)})) == {'10': expected}


def test_jellyfin_asks_for_the_users_own_state_without_missing_episodes():
    calls = []
    _finished(_jellyfin({'s1': ('10', [_ep(1, True)])}, calls), provider='emby')
    path, params = calls[-1]
    assert path == 'Shows/s1/Episodes' and params['userId'] == 'u1' and params['isMissing'] == 'false'


def test_copies_of_a_show_are_combined_episode_by_episode():
    shows = {'hd': ('10', [_ep(1, True), _ep(2, False)]), '4k': ('10', [_ep(2, True)])}
    assert _finished(_jellyfin(shows)) == {'10': True}


def test_a_show_no_longer_in_the_library_is_not_finished():
    assert _finished(_jellyfin({}), tmdb_ids=['10']) == {'10': False}


def test_an_unreadable_show_is_unknown_and_the_others_are_still_checked():
    shows = {'a': ('10', RuntimeError('boom')), 'b': ('11', [_ep(1, True)])}
    assert _finished(_jellyfin(shows), tmdb_ids=['10', '11']) == {'11': True}


def test_checking_stops_once_enough_finished_shows_are_found():
    calls = []
    shows = {sid: (sid, [_ep(1, True)]) for sid in ('1', '2', '3')}
    assert _finished(_jellyfin(shows, calls), tmdb_ids=['1', '2', '3'], limit=2) == {'1': True, '2': True}
    assert len(calls) == 3  # one library listing, two episode lists


def test_an_unreachable_server_raises_and_an_unconfigured_one_knows_nothing():
    def down(path, params):
        raise RuntimeError('down')

    with pytest.raises(RuntimeError):
        _finished(down)
    with patch.dict(ENV, {'JELLYFIN_TOKEN': ''}):
        assert _finished(down) == {}


def test_every_page_of_episodes_is_read():
    episodes = [_ep(n, n != 5) for n in range(1, 6)]
    with patch.object(series_progress, 'PAGE_SIZE', 2):
        assert _finished(_jellyfin({'s1': ('10', episodes)})) == {'10': False}
        episodes[-1] = _ep(5, True)
        assert _finished(_jellyfin({'s1': ('10', episodes)})) == {'10': True}


@pytest.mark.parametrize('payload', [
    {'Items': [_ep(1, True)], 'TotalRecordCount': 2},   # the server never sends the second one
    {'Items': [], 'TotalRecordCount': 2},
    {'Items': [_ep(1, True)]},                          # no way to tell whether that is all
])
def test_an_incomplete_episode_list_is_unknown(payload):
    shows = _jellyfin({'s1': ('10', [])})
    assert _finished(lambda path, params: payload if path.startswith('Shows/') else shows(path, params)) == {}


@pytest.mark.parametrize('user_data', [None, {}, {'Played': None}])
def test_an_episode_without_a_played_state_is_unknown_not_unplayed(user_data):
    episode = _ep(2, False)
    episode['UserData'] = user_data
    assert _finished(_jellyfin({'s1': ('10', [_ep(1, True), episode])})) == {}


def _plex(leaves, calls=None):
    def fake(path, params):
        if calls is not None:
            calls.append((path, params))
        if path == 'library/sections':
            return {'MediaContainer': {'Directory': [{'key': '1', 'type': 'movie'}, {'key': '2', 'type': 'show'}]}}
        if path == 'library/sections/2/all':
            return _plex_list([{'ratingKey': '50', 'Guid': [{'id': 'tmdb://10'}]}], params)
        assert path == 'library/metadata/50/allLeaves'
        return _plex_list(leaves, params)
    return fake


def _leaf(number, season=1, **extra):
    return {'ratingKey': str(number), 'parentIndex': season, 'index': number, **extra}


@pytest.mark.parametrize('leaves, expected', [
    ([_leaf(1, viewCount=1), _leaf(2, viewCount=2), _leaf(3, season=0)], True),
    # Watched once and then marked as unwatched: history still has the play, the current state does not.
    ([_leaf(1, viewCount=1), _leaf(2)], False),
])
def test_plex_owner_is_judged_by_the_current_watched_state(leaves, expected):
    calls = []
    assert _finished(_plex(leaves, calls), provider='plex', account='1') == {'10': expected}
    assert not any('history' in path for path, _ in calls)


def test_plex_other_accounts_have_no_readable_state_so_nothing_is_asked_or_fetched():
    calls = []
    assert _finished(_plex([_leaf(1, viewCount=1)], calls), provider='plex', account='7') == {}
    assert calls == []


def test_every_page_of_plex_episodes_is_read():
    leaves = [_leaf(1, viewCount=1), _leaf(2, viewCount=1), _leaf(3)]
    with patch.object(series_progress, 'PAGE_SIZE', 2):
        assert _finished(_plex(leaves), provider='plex', account='1') == {'10': False}


@pytest.mark.parametrize('container', [
    {'Metadata': [_leaf(1, viewCount=1)], 'size': 1, 'totalSize': 2},
    {'Metadata': [_leaf(1, viewCount=1)]},
    {'Metadata': [_leaf(1, viewCount=1)], 'size': 1},   # size is this page only: the server may cap pages
])
def test_an_incomplete_plex_episode_list_is_unknown(container):
    shows = _plex([])
    assert _finished(lambda path, params: {'MediaContainer': container} if path.endswith('allLeaves')
                     else shows(path, params), provider='plex', account='1') == {}
