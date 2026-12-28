"""With "Exclude downloaded" off, a real run must request what its preview shows."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from api_service.handler.jellyfin_handler import JellyfinHandler
from api_service.handler.plex_handler import PlexHandler
from api_service.services.seer.seer_client import SeerClient


def _handler(kind, exclude_downloaded, dry_run):
    seer = SeerClient('http://seer', 'key', exclude_downloaded=exclude_downloaded, exclude_watched=False)
    seer.check_requests_exist_batch = AsyncMock(return_value=set())
    seer.check_already_requested = AsyncMock(return_value=False)
    media_server = MagicMock(existing_content={'movie': [{'tmdb_id': '500'}]})
    common = dict(seer_client=seer, tmdb_client=MagicMock(get_watch_providers=AsyncMock(return_value=(False, None))),
                  logger=MagicMock(), max_similar_movie=5, max_similar_tv=5, selected_users=[{'id': '1'}],
                  use_llm=False, dry_run=dry_run)
    handler = (PlexHandler(plex_client=media_server, **common) if kind == 'plex'
               else JellyfinHandler(jellyfin_client=media_server, **common))
    handler._request_media_and_log = AsyncMock(return_value=True)
    return handler


def _requested(handler):
    media = [{'id': i, 'title': str(i)} for i in (500, 600)]
    asyncio.run(handler.request_similar_media(media, 'movie', 5, {'id': 1, 'title': 'Seed'}, False, '1'))
    return handler


@pytest.mark.parametrize('kind', ['plex', 'jellyfin'])
@pytest.mark.parametrize('exclude_downloaded, expected', [(False, {500, 600}), (True, {600})])
def test_the_real_run_follows_the_setting_and_matches_the_preview(kind, exclude_downloaded, expected):
    preview = _requested(_handler(kind, exclude_downloaded, dry_run=True))
    assert {item['tmdb_id'] for item in preview.dry_run_items if item['would_request']} == expected
    real = _requested(_handler(kind, exclude_downloaded, dry_run=False))
    assert {int(call.args[1]['id']) for call in real._request_media_and_log.await_args_list} == expected


@pytest.mark.parametrize('kind', ['plex', 'jellyfin'])
def test_watched_titles_stay_excluded_and_the_preview_says_so(kind):
    for dry_run in (True, False):
        handler = _handler(kind, False, dry_run)
        handler.existing_content_sets = {'movie': {'500'}}  # as added by Trakt, Simkl or the imported history
        _requested(handler)
        requested = ({item['tmdb_id'] for item in handler.dry_run_items if item['would_request']} if dry_run
                     else {int(call.args[1]['id']) for call in handler._request_media_and_log.await_args_list})
        assert requested == {600}
