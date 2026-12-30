"""SeriesProgress: has one account played every available episode of a show?"""
import asyncio
from unittest.mock import patch

import pytest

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


def _jellyfin(shows, calls=None):
    """``shows``: series id -> (tmdb id, episodes or an Exception)."""
    def fake(path, params):
        if calls is not None:
            calls.append((path, params))
        if path == 'Users/u1/Items':
            return {'Items': [{'Id': sid, 'ProviderIds': {'Tmdb': tmdb}} for sid, (tmdb, _) in shows.items()]}
        episodes = shows[path.split('/')[1]][1]
        if isinstance(episodes, Exception):
            raise episodes
        return {'Items': episodes}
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


def _plex(leaves, history, calls=None):
    def fake(path, params):
        if calls is not None:
            calls.append((path, params))
        if path == 'library/sections':
            return {'MediaContainer': {'Directory': [{'key': '1', 'type': 'movie'}, {'key': '2', 'type': 'show'}]}}
        if path == 'library/sections/2/all':
            return {'MediaContainer': {'Metadata': [{'ratingKey': '50', 'Guid': [{'id': 'tmdb://10'}]}]}}
        if path == 'library/metadata/50/allLeaves':
            return {'MediaContainer': {'Metadata': leaves}}
        assert path == 'status/sessions/history/all' and params['metadataItemID'] == '50'
        return {'MediaContainer': {'Metadata': history, 'totalSize': len(history)}}
    return fake


def _leaf(key, season=1, **extra):
    return {'ratingKey': key, 'parentIndex': season, 'index': int(key), **extra}


def _play(key, account):
    return {'ratingKey': key, 'accountID': account, 'type': 'episode', 'viewedAt': 1_700_000_000}


@pytest.mark.parametrize('history, expected', [
    ([_play('1', 7), _play('2', 7)], True),
    ([_play('1', 7)], False),
    ([_play('1', 7), _play('2', 1)], False),     # the owner's play is not this person's
    ([_play('1', 7), _play('99', 7)], False),    # a play of something else
])
def test_plex_shared_user_is_judged_only_by_their_own_history(history, expected):
    # viewCount is the token owner's state and must not count for anyone else.
    leaves = [_leaf('1', viewCount=1), _leaf('2', viewCount=1), _leaf('3', season=0)]
    calls = []
    assert _finished(_plex(leaves, history, calls), provider='plex', account='7') == {'10': expected}
    assert calls[-1][1]['accountID'] == '7'


def test_plex_owner_also_counts_episodes_marked_as_watched():
    leaves = [_leaf('1', viewCount=1), _leaf('2')]
    assert _finished(_plex(leaves, [_play('2', 1)]), provider='plex', account='1') == {'10': True}
