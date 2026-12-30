"""Has one account played every available episode of a show? Used by rating prompts.

"Available" means on the media server: specials (season 0) and missing/virtual episodes do not count.
"""
import asyncio
from datetime import datetime, timezone
from urllib.parse import quote

from api_service.services.plex.plex_client import normalize_guid_provider_id
from api_service.services.year_recap import RecapWatchSync

PLEX_OWNER_ID = '1'
TIME_BUDGET = 40  # seconds for one user's shows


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
        :raises Exception: when the server's show list cannot be read.
        """
        connection = self._connect(provider, env)
        if connection is None:
            return {}
        url, headers = connection
        plex = provider == 'plex'
        account_id = str(account_id)
        result = {}
        try:
            async with asyncio.timeout(TIME_BUDGET):
                library = await (self._plex_shows(url, headers) if plex else
                                 self._jellyfin_shows(url, headers, account_id))
                for tmdb_id in tmdb_ids:
                    check = self._plex_finished if plex else self._jellyfin_finished
                    try:
                        result[tmdb_id] = await check(url, headers, account_id, library.get(tmdb_id, []))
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

    async def _jellyfin_shows(self, url, headers, account_id):
        """``{tmdb_id: [series ids]}`` for the shows this account can see."""
        payload = await self._json(
            f'{url}/Users/{quote(account_id, safe="")}/Items', headers,
            {'Recursive': 'true', 'IncludeItemTypes': 'Series', 'Fields': 'ProviderIds', 'EnableImages': 'false'})
        shows = {}
        for item in payload.get('Items', []):
            tmdb = (item.get('ProviderIds') or {}).get('Tmdb')
            if tmdb:
                shows.setdefault(str(tmdb), []).append(str(item['Id']))
        return shows

    async def _jellyfin_finished(self, url, headers, account_id, series_ids):
        """Whether the account's ``UserData`` marks every episode as played."""
        episodes = {}  # (season, number) or item id -> played in any copy of the show
        for series_id in series_ids:
            # isMissing matters: with an API key Jellyfin also lists episodes it has no file for.
            payload = await self._json(
                f'{url}/Shows/{quote(series_id, safe="")}/Episodes', headers,
                {'userId': account_id, 'isMissing': 'false', 'enableUserData': 'true', 'enableImages': 'false'})
            for item in payload.get('Items', []):
                season, number = item.get('ParentIndexNumber'), item.get('IndexNumber')
                if season == 0 or item.get('LocationType') == 'Virtual':
                    continue
                key = item['Id'] if number is None else (season, number)
                episodes[key] = episodes.get(key, False) or bool((item.get('UserData') or {}).get('Played'))
        return bool(episodes) and all(episodes.values())

    async def _plex_shows(self, url, headers):
        """``{tmdb_id: [rating keys]}`` across the show libraries."""
        sections = await self._json(f'{url}/library/sections', headers)
        shows = {}
        for section in sections.get('MediaContainer', {}).get('Directory', []):
            if section.get('type') != 'show':
                continue
            payload = await self._json(f'{url}/library/sections/{quote(str(section["key"]), safe="")}/all',
                                       headers, {'includeGuids': 1})
            for item in payload.get('MediaContainer', {}).get('Metadata', []):
                for guid in item.get('Guid', []):
                    tmdb = normalize_guid_provider_id(guid.get('id', ''), 'tmdb')
                    if tmdb:
                        shows.setdefault(str(tmdb), []).append(str(item['ratingKey']))
        return shows

    async def _plex_finished(self, url, headers, account_id, series_keys):
        """Whether the account's own play history covers every episode.

        ``viewedLeafCount`` and ``viewCount`` describe the token's owner only, so for anyone else
        they would be another person's state; the history carries the account of each play.
        """
        episodes, played = {}, set()  # (season, number) or rating key -> rating keys; keys played
        for series_key in series_keys:
            payload = await self._json(f'{url}/library/metadata/{quote(series_key, safe="")}/allLeaves', headers)
            for item in payload.get('MediaContainer', {}).get('Metadata', []):
                season, number, key = item.get('parentIndex'), item.get('index'), str(item['ratingKey'])
                if season == 0:
                    continue
                episodes.setdefault(key if number is None else (season, number), set()).add(key)
                if account_id == PLEX_OWNER_ID and item.get('viewCount'):
                    played.add(key)  # the owner's own state, including "mark as watched"
            entries, _ = await self._scan(True, [account_id], url, headers,
                                          datetime.min.replace(tzinfo=timezone.utc), datetime.now(timezone.utc),
                                          item_id=series_key)
            played.update(entry['id'] for entry in entries)
        return bool(episodes) and all(keys & played for keys in episodes.values())
