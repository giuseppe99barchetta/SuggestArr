"""Has one account played every available episode of a show? Used by rating prompts.

"Available" means on the media server: specials (season 0) and missing/virtual episodes do not count.
Only the current watched state counts, and a list or state that is not complete is "unknown".
"""
import asyncio
from urllib.parse import quote

from api_service.services.plex.plex_client import normalize_guid_provider_id
from api_service.services.year_recap import RecapWatchSync

PLEX_OWNER_ID = '1'
TIME_BUDGET = 40  # seconds for one user's shows
PAGE_SIZE = 500


class SeriesProgress(RecapWatchSync):
    """Read-only, per-account completion of shows on Jellyfin, Emby or Plex."""

    async def finished(self, provider, account_id, env, tmdb_ids, limit):
        """Check shows in the given order until ``limit`` finished ones are found.

        :param provider: ``plex``, ``jellyfin`` or ``emby``.
        :param account_id: The account's ID on that server.
        :param env: Runtime configuration with the media server credentials.
        :param tmdb_ids: TMDB ids (strings) of the shows.
        :param limit: Stop after this many finished shows.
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
        try:
            async with asyncio.timeout(TIME_BUDGET):
                library = await (self._plex_shows(url, headers) if plex else
                                 self._jellyfin_shows(url, headers, account_id))
                for tmdb_id in tmdb_ids:
                    check = self._plex_finished if plex else self._jellyfin_finished
                    try:
                        keys = library.get(tmdb_id, [])
                        result[tmdb_id] = await (check(url, headers, keys) if plex else
                                                 check(url, headers, account_id, keys))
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
        return result

    async def _all_items(self, url, headers, plex, params=None):
        """Every item of a list, page by page.

        :raises ValueError: when the server does not deliver as many items as it says there are.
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
                # Without totalSize, only a page shorter than asked for is known to be the whole list.
                if total is None and not offset and len(page) < PAGE_SIZE:
                    total = box.get('size')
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

    async def _jellyfin_finished(self, url, headers, account_id, series_ids):
        """Whether the account's ``UserData`` marks every episode as played.

        :raises ValueError: when an episode comes without that state.
        """
        episodes = {}  # (season, number) or item id -> played in any copy of the show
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
                key = item['Id'] if number is None else (season, number)
                episodes[key] = episodes.get(key, False) or played
        return bool(episodes) and all(episodes.values())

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

    async def _plex_finished(self, url, headers, series_keys):
        """Whether the owner currently has every episode marked as watched (``viewCount``)."""
        episodes = {}  # (season, number) or rating key -> watched in any copy of the show
        for series_key in series_keys:
            items = await self._all_items(f'{url}/library/metadata/{quote(series_key, safe="")}/allLeaves',
                                          headers, True)
            for item in items:
                season, number = item.get('parentIndex'), item.get('index')
                if season == 0:
                    continue
                key = str(item['ratingKey']) if number is None else (season, number)
                episodes[key] = episodes.get(key, False) or bool(item.get('viewCount'))
        return bool(episodes) and all(episodes.values())
