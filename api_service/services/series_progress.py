"""Has one account played every available episode of a show? Used by rating prompts.

"Available" means on the media server: specials (season 0) and missing/virtual episodes do not count.
Only the current watched state counts, and a list or state that is not complete is "unknown".
With ``ended_only`` the show must also be over on TMDB, and the server must hold all of its episodes.
"""
import asyncio
import time
from urllib.parse import quote

from api_service.services.plex.plex_client import normalize_guid_provider_id
from api_service.services.tmdb.tmdb_client import TMDbClient
from api_service.services.year_recap import RecapWatchSync

PLEX_OWNER_ID = '1'
TIME_BUDGET = 40  # seconds for one user's shows
PAGE_SIZE = 500
TMDB_CACHE_SECONDS = 6 * 3600  # failures too, so an unreadable show is not asked for on every run
ENDED_STATUSES = ('Ended', 'Canceled')
TMDB_TIMEOUT = 10  # seconds for everything about one show, so a slow one cannot use up the run
_tmdb_shows = {}  # tmdb id -> (status and expected episodes, or None; read at); shared by all users


def tmdb_read_at(tmdb_id):
    """``time.monotonic()`` of the cached TMDB answer about a show, or None."""
    cached = _tmdb_shows.get(tmdb_id)
    return cached[1] if cached else None


def _whole_season(numbers, count):
    """Whether a season's episode numbers are all valid and as many as TMDB counts (None: count unknown)."""
    return all(isinstance(n, int) for n in numbers) and (bool(numbers) if count is None else len(numbers) == count)


class SeriesProgress(RecapWatchSync):
    """Read-only, per-account completion of shows on Jellyfin, Emby or Plex."""

    async def finished(self, provider, account_id, env, tmdb_ids, limit, ended_only=False):
        """Check shows in the given order until ``limit`` finished ones are found.

        :param provider: ``plex``, ``jellyfin`` or ``emby``.
        :param account_id: The account's ID on that server.
        :param env: Runtime configuration with the media server credentials.
        :param tmdb_ids: TMDB ids (strings) of the shows.
        :param limit: Stop after this many finished shows.
        :param ended_only: Finished also needs the show to be ended or canceled on TMDB and every
            episode TMDB lists, by season and episode number, to be among the played ones.
        :return: ``{tmdb_id: bool}``; a show that was not checked or could not be read is absent.
            Always empty for a Plex account other than the owner, whose state cannot be read.
        :raises Exception: when the server's show list cannot be read.
        """
        connection = self._connect(provider, env)
        account_id = str(account_id)
        # Plex reports viewCount for the token's owner only, and its history keeps plays that were
        # later marked as unwatched: nobody else has a current state we can read.
        if connection is None or (provider == 'plex' and account_id != PLEX_OWNER_ID):
            return {}
        url, headers = connection
        plex = provider == 'plex'
        result = {}
        tmdb = TMDbClient(env.get('TMDB_API_KEY'), 10, 0, 0, True, 0, [], [], None, []) if ended_only else None
        try:
            async with asyncio.timeout(TIME_BUDGET):
                library = await (self._plex_shows(url, headers) if plex else
                                 self._jellyfin_shows(url, headers, account_id))
                for tmdb_id in tmdb_ids:
                    read = self._plex_episodes if plex else self._jellyfin_episodes
                    try:
                        if ended_only:
                            show = await self._tmdb_show(tmdb, tmdb_id)
                            if show is None:
                                continue
                            if show['status'] not in ENDED_STATUSES:
                                result[tmdb_id] = False
                                continue
                        keys = library.get(tmdb_id, [])
                        episodes, covered = await (read(url, headers, keys) if plex else
                                                   read(url, headers, account_id, keys))
                        done = bool(episodes) and all(episodes.values())
                        if done and ended_only:
                            done = bool(show['expected']) and show['expected'] <= covered
                        result[tmdb_id] = done
                    except Exception as exc:
                        self.logger.warning('Could not read the progress of a show from %s: %s',
                                            provider, type(exc).__name__)
                        continue
                    if sum(result.values()) >= limit:
                        break
        except TimeoutError:
            # What was read so far stands; the rest is read on a later run.
            self.logger.warning('Reading show progress from %s took too long', provider)
        finally:
            await self.close()
            if tmdb:
                await tmdb.close()
        return result

    async def _tmdb_show(self, tmdb, tmdb_id):
        """``{status, expected: {(season, number)}}`` of a show, or None when TMDB cannot tell; both are cached.

        ``expected`` is only read for a show that is over. A season whose episode list contradicts its own count
        makes the show unreadable.
        """
        cached = _tmdb_shows.get(tmdb_id)
        if cached and time.monotonic() - cached[1] < TMDB_CACHE_SECONDS:
            return cached[0]
        known = None
        try:
            async with asyncio.timeout(TMDB_TIMEOUT):
                show = await tmdb.get_tv_seasons(tmdb_id)
                if show and show['status'] not in ENDED_STATUSES:
                    known = {'status': show['status'], 'expected': set()}
                elif show:
                    seasons = show['seasons']
                    numbers = await tmdb.get_episode_numbers(tmdb_id, seasons)
                    if numbers is not None and all(_whole_season(numbers[n], seasons[n]) for n in seasons):
                        known = {'status': show['status'],
                                 'expected': {(n, number) for n in seasons for number in numbers[n]}}
        except Exception as exc:
            self.logger.warning('Could not read a show from TMDb: %s', type(exc).__name__)
        finally:
            # Also when the run's own budget cuts this lookup off, or the same show would use up every run.
            _tmdb_shows[tmdb_id] = (known, time.monotonic())
        return known

    async def _all_items(self, url, headers, plex, params=None):
        """Every item of a list, page by page.

        :raises ValueError: when the server gives no total, or does not deliver as many items as it says.
        """
        items = {}  # by id, so a server that ignores the offset cannot fill the count with repeats
        offset = 0
        while True:
            paging = ({'X-Plex-Container-Start': offset, 'X-Plex-Container-Size': PAGE_SIZE} if plex else
                      {'StartIndex': offset, 'Limit': PAGE_SIZE})
            payload = await self._json(url, headers, {**(params or {}), **paging})
            if plex:
                box = payload.get('MediaContainer', {})
                page, total = box.get('Metadata', []), box.get('totalSize')
            else:
                page, total = payload.get('Items', []), payload.get('TotalRecordCount')
            before = len(items)
            items.update((str(item['ratingKey' if plex else 'Id']), item) for item in page)
            if total is not None and len(items) >= int(total):
                return list(items.values())
            if total is None or len(items) == before:
                raise ValueError('Incomplete list from the media server')
            offset += len(page)

    async def _jellyfin_shows(self, url, headers, account_id):
        """``{tmdb_id: [series ids]}`` for the shows this account can see."""
        items = await self._all_items(
            f'{url}/Users/{quote(account_id, safe="")}/Items', headers, False,
            {'Recursive': 'true', 'IncludeItemTypes': 'Series', 'Fields': 'ProviderIds', 'EnableImages': 'false'})
        shows = {}
        for item in items:
            tmdb = (item.get('ProviderIds') or {}).get('Tmdb')
            if tmdb:
                shows.setdefault(str(tmdb), []).append(str(item['Id']))
        return shows

    async def _jellyfin_episodes(self, url, headers, account_id, series_ids):
        """The account's ``UserData`` played state of every episode.

        :return: ``({(season, number) or (season, item id): played in any copy}, {(season, number) covered})``;
            a file holding several episodes covers each of them.
        :raises ValueError: when an episode comes without that state.
        """
        episodes, covered = {}, set()
        for series_id in series_ids:
            # isMissing matters: with an API key Jellyfin also lists episodes it has no file for.
            items = await self._all_items(
                f'{url}/Shows/{quote(series_id, safe="")}/Episodes', headers, False,
                {'userId': account_id, 'isMissing': 'false', 'enableUserData': 'true', 'enableImages': 'false'})
            for item in items:
                season, number = item.get('ParentIndexNumber'), item.get('IndexNumber')
                if season == 0 or item.get('LocationType') == 'Virtual':
                    continue
                played = (item.get('UserData') or {}).get('Played')
                if not isinstance(played, bool):
                    raise ValueError('Episode without a played state')
                key = (season, item['Id'] if number is None else number)
                episodes[key] = episodes.get(key, False) or played
                covered.add(key)
                end = item.get('IndexNumberEnd')
                if isinstance(number, int) and isinstance(end, int):
                    covered.update((season, n) for n in range(number + 1, min(end, number + 50) + 1))
        return episodes, covered

    async def _plex_shows(self, url, headers):
        """``{tmdb_id: [rating keys]}`` across the show libraries."""
        sections = await self._json(f'{url}/library/sections', headers)
        shows = {}
        for section in sections.get('MediaContainer', {}).get('Directory', []):
            if section.get('type') != 'show':
                continue
            items = await self._all_items(f'{url}/library/sections/{quote(str(section["key"]), safe="")}/all',
                                          headers, True, {'includeGuids': 1})
            for item in items:
                for guid in item.get('Guid', []):
                    tmdb = normalize_guid_provider_id(guid.get('id', ''), 'tmdb')
                    if tmdb:
                        shows.setdefault(str(tmdb), []).append(str(item['ratingKey']))
        return shows

    async def _plex_episodes(self, url, headers, series_keys):
        """The owner's current watched state (``viewCount``) of every episode.

        :return: Like :meth:`_jellyfin_episodes`; Plex lists each episode of a shared file on its own.
        """
        episodes = {}
        for series_key in series_keys:
            items = await self._all_items(f'{url}/library/metadata/{quote(series_key, safe="")}/allLeaves',
                                          headers, True)
            for item in items:
                season, number = item.get('parentIndex'), item.get('index')
                if season == 0:
                    continue
                key = (season, str(item['ratingKey']) if number is None else number)
                episodes[key] = episodes.get(key, False) or bool(item.get('viewCount'))
        return episodes, set(episodes)
