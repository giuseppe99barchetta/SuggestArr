"""SeriesProgress: has one account played every available episode of a show?"""
import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch

import pytest

from api_service.services import series_progress
from api_service.services.series_progress import SeriesProgress

ENV = {'JELLYFIN_API_URL': 'http://jf:8096', 'JELLYFIN_TOKEN': 't',
       'PLEX_API_URL': 'http://plex:32400', 'PLEX_TOKEN': 't'}


def _finished(fake, provider='jellyfin', account='u1', tmdb_ids=('10',), limit=5, ended_only=False):
    async def _json(self, url, headers, params=None):
        return fake(url.split(':', 2)[2].split('/', 1)[1], params or {})

    with patch.object(SeriesProgress, '_json', _json):
        return asyncio.run(SeriesProgress().finished(provider, account, ENV, list(tmdb_ids), limit, ended_only=ended_only))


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


# ── ended_only: the show is over on TMDB and every one of its episodes was played ──────────


@pytest.fixture(autouse=True)
def _fresh_tmdb_cache():
    series_progress._tmdb_shows.clear()


def _ended(fake, shows, provider='jellyfin', tmdb_ids=('10',), limit=5, calls=None):
    """``shows``: tmdb id -> what ``TMDbClient.get_tv_seasons`` returns. Episodes are numbered from 1
    in each season unless the show carries its own ``numbers``."""
    async def get_tv_seasons(_self, tmdb_id):
        if calls is not None:
            calls.append(tmdb_id)
        return shows.get(tmdb_id)

    async def get_episode_numbers(_self, tmdb_id, seasons):
        show = shows[tmdb_id]
        return show.get('numbers') or {n: set(range(1, (show['seasons'][n] or 0) + 1)) for n in seasons}

    with patch.object(series_progress.TMDbClient, 'get_tv_seasons', get_tv_seasons), \
         patch.object(series_progress.TMDbClient, 'get_episode_numbers', get_episode_numbers):
        return _finished(fake, provider, '1' if provider == 'plex' else 'u1', tmdb_ids, limit, ended_only=True)


def _show(status='Ended', **seasons):
    return {'status': status, 'seasons': {int(k[1:]): v for k, v in seasons.items()}}


@pytest.mark.parametrize('episodes, show, expected', [
    ([_ep(1, True), _ep(2, True)], _show(s1=2), True),
    ([_ep(1, True), _ep(2, True)], _show('Canceled', s1=2), True),
    ([_ep(1, True), _ep(2, True)], _show('Returning Series', s1=2), False),
    ([_ep(1, True)], _show(s1=2), False),                                   # an episode was deleted
    ([_ep(1, True), _ep(2, True)], _show(s1=2, s2=1), False),               # only some seasons on the server
    ([_ep(1, True), _ep(2, True), _ep(1, True, season=2)], _show(s1=3), False),  # seasons do not stand in
    ([_ep(1, True), _ep(2, False)], _show(s1=2), False),
    ([_ep(1, True), _ep(2, True), _ep(1, False, season=0)], _show(s1=2), True),
    # An extra or unnumbered file never stands in for a missing episode.
    ([_ep(1, True), _ep(3, True)], _show(s1=2), False),
    ([_ep(1, True), {'Id': 'x', 'ParentIndexNumber': 1, 'UserData': {'Played': True}}], _show(s1=2), False),
    # TMDB numbers this season on from the previous one: only its own numbers count.
    ([_ep(26, True, season=2), _ep(27, True, season=2)], {**_show(s2=2), 'numbers': {2: {26, 27}}}, True),
    ([_ep(26, True, season=2), _ep(28, True, season=2)], {**_show(s2=2), 'numbers': {2: {26, 27}}}, False),
    ([_ep(1, True, IndexNumberEnd=2)], _show(s1=2), True),                       # one file, two episodes
    ([_ep(1, True)], _show(), False),
])
def test_ended_only_needs_an_ended_show_and_all_of_its_episodes(episodes, show, expected):
    assert _ended(_jellyfin({'s1': ('10', episodes)}), {'10': show}) == {'10': expected}


@pytest.mark.parametrize('count, numbers', [
    (2, {1}),        # the season detail is cut short
    (1, set()),
    (None, set()),
    (2, {1, None}),  # an episode without a number
])
def test_a_tmdb_season_that_contradicts_its_own_count_is_unreadable_and_remembered(count, numbers):
    calls = []
    for _ in range(2):
        assert _ended(_jellyfin({'s1': ('10', [_ep(1, True)])}), {'10': {**_show(s1=count), 'numbers': {1: numbers}}},
                      calls=calls) == {}
    assert calls == ['10']


def test_a_tmdb_season_without_a_count_goes_by_its_episode_list():
    show = {**_show(s1=None), 'numbers': {1: {1}}}
    assert _ended(_jellyfin({'s1': ('10', [_ep(1, True)])}), {'10': show}) == {'10': True}


def test_ended_only_works_for_the_plex_owner():
    leaves = [_leaf(1, viewCount=1), _leaf(2, viewCount=1)]
    assert _ended(_plex(leaves), {'10': _show(s1=2)}, provider='plex') == {'10': True}
    series_progress._tmdb_shows.clear()
    assert _ended(_plex(leaves), {'10': _show(s1=3)}, provider='plex') == {'10': False}


def test_shows_not_over_or_unreadable_on_tmdb_cost_no_episode_reads_and_do_not_use_up_the_limit():
    calls, tmdb_calls = [], []
    library = {sid: (sid, [_ep(1, True)]) for sid in ('1', '2', '3')}
    shows = {'1': _show('Returning Series', s1=1), '3': _show(s1=1)}  # '2' is unreadable
    fake = _jellyfin(library, calls)
    for _ in range(2):
        assert _ended(fake, shows, tmdb_ids=['1', '2', '3'], limit=1, calls=tmdb_calls) == {'1': False, '3': True}
    assert tmdb_calls == ['1', '2', '3']  # remembered, failures too
    assert [path for path, _ in calls if path.startswith('Shows/')] == ['Shows/3/Episodes'] * 2
    with patch.object(series_progress, 'TMDB_CACHE_SECONDS', 0):
        _ended(fake, shows, tmdb_ids=['2'], calls=tmdb_calls)
    assert tmdb_calls[-1] == '2' and len(tmdb_calls) == 4


def test_a_tmdb_client_that_raises_is_remembered_as_unreadable():
    tmdb = AsyncMock(side_effect=ValueError('not json'))
    with patch.object(series_progress.TMDbClient, 'get_tv_seasons', tmdb):
        for _ in range(2):
            assert _finished(_jellyfin({'s1': ('10', [_ep(1, True)])}), ended_only=True) == {}
    assert tmdb.await_count == 1


def test_the_library_rule_never_asks_tmdb():
    with patch.object(series_progress.TMDbClient, 'get_tv_seasons', AsyncMock(side_effect=AssertionError)):
        assert _finished(_jellyfin({'s1': ('10', [_ep(1, True)])})) == {'10': True}


def test_a_tmdb_lookup_that_hangs_is_given_up_remembered_and_the_next_show_is_reached():
    calls = []

    async def get_tv_seasons(_self, tmdb_id):
        calls.append(tmdb_id)
        if tmdb_id == '1':
            await asyncio.sleep(60)
        return _show(s1=1)

    library = _jellyfin({sid: (sid, [_ep(1, True)]) for sid in ('1', '2')})
    with patch.object(series_progress.TMDbClient, 'get_tv_seasons', get_tv_seasons), \
         patch.object(series_progress.TMDbClient, 'get_episode_numbers', AsyncMock(return_value={1: {1}})), \
         patch.object(series_progress, 'TMDB_TIMEOUT', 0.05), patch.object(series_progress, 'TIME_BUDGET', 2):
        for _ in range(2):
            assert _finished(library, tmdb_ids=['1', '2'], ended_only=True) == {'2': True}
    assert calls == ['1', '2']


@pytest.mark.parametrize('slow_call', ['get_tv_seasons', 'get_episode_numbers'])
def test_a_tmdb_lookup_cut_off_by_the_run_budget_is_not_first_in_line_again(slow_call):
    calls = []

    def answer(name, value):
        async def call(_self, tmdb_id, *_):
            if name == slow_call:
                calls.append(tmdb_id)
                if tmdb_id == '1':
                    await asyncio.sleep(60)
            return value
        return patch.object(series_progress.TMDbClient, name, call)

    library = _jellyfin({sid: (sid, [_ep(1, True)]) for sid in ('1', '2')})
    with answer('get_tv_seasons', _show(s1=1)), answer('get_episode_numbers', {1: {1}}):
        with patch.object(series_progress, 'TIME_BUDGET', 0.2):  # ends before TMDB_TIMEOUT does
            assert _finished(library, tmdb_ids=['1', '2'], ended_only=True) == {}
        assert _finished(library, tmdb_ids=['1', '2'], ended_only=True) == {'2': True}
    assert calls == ['1', '2']


def test_tmdb_episode_numbers_are_read_twenty_seasons_at_a_time():
    urls = []

    class Response:
        status = 200

        async def json(self):
            asked = urls[-1].split('append_to_response=')[1].split(',')
            return {key: {'episodes': [{'episode_number': 1}, {'episode_number': 2}]} for key in asked
                    if key != 'season/23'}

    @asynccontextmanager
    async def get(_self, url):
        urls.append(url)
        yield Response()

    client = series_progress.TMDbClient('k', 10, 0, 0, True, 0, [], [], None, [])
    with patch.object(series_progress.TMDbClient, '_tmdb_get', get):
        numbers = asyncio.run(client.get_episode_numbers('10', range(1, 23)))
        assert numbers == {n: {1, 2} for n in range(1, 23)} and len(urls) == 2
        assert asyncio.run(client.get_episode_numbers('10', [23])) is None  # a season left out


@pytest.mark.parametrize('count, numbers, expected', [
    (1, [1], {'10': True}),
    (1, [True], {}),
    (1, [1, True], {}),      # would collapse into one number in a set
    (False, [], {}),         # not a count of zero
])
def test_booleans_from_tmdb_are_not_episode_numbers_or_counts(count, numbers, expected):
    class Response:
        status = 200

        async def json(self):
            return {'status': 'Ended', 'seasons': [{'season_number': 1, 'episode_count': count}],
                    'season/1': {'episodes': [{'episode_number': n} for n in numbers]}}

    @asynccontextmanager
    async def get(_self, _url):
        yield Response()

    with patch.object(series_progress.TMDbClient, '_tmdb_get', get):
        assert _finished(_jellyfin({'s1': ('10', [_ep(1, True)])}), ended_only=True) == expected
