"""A media server that answers with an error must never look like an empty library: owned titles would be requested."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from aiohttp import web

from api_service.exceptions.api_exceptions import LibraryUnreadError
from api_service.jobs.cleanup_automation import _build_plex_favorite_map
from api_service.jobs.recommendation_automation import RecommendationAutomation
from api_service.services.library_content import load_library_content
from api_service.test.test_simkl_handler_wiring import make_handler

pytestmark = pytest.mark.asyncio
KINDS = pytest.mark.parametrize('kind', ['plex', 'jellyfin'])


class _Server:
    """A local Plex and Jellyfin with two libraries; library 2 answers with ``status``."""

    def __init__(self):
        self.status = 200
        self.url = None

    async def items(self, request):
        library = request.match_info.get('id') or request.query['ParentID']
        if library == '2' and self.status != 200:
            return web.Response(status=self.status)
        tmdb_id = {'1': '550', '2': '603'}[library]
        return web.json_response({
            'MediaContainer': {'totalSize': 1, 'Metadata': [
                {'type': 'movie', 'userRating': 0, 'Guid': [{'id': f'tmdb://{tmdb_id}'}]}]},
            'Items': [{'Type': 'Movie', 'ProviderIds': {'Tmdb': tmdb_id}}],
        })

    async def broken(self, _request):
        return web.Response(status=503)

    def env(self, kind, libraries=('1', '2')):
        name = kind.upper()
        return {'SELECTED_SERVICE': kind, f'{name}_API_URL': self.url, f'{name}_TOKEN': 't',
                f'{name}_LIBRARIES': [{'id': i, 'name': f'Library {i}'} for i in libraries]}


@pytest_asyncio.fixture
async def server():
    fake = _Server()
    app = web.Application()
    app.router.add_get('/library/sections/{id}/all', fake.items)
    app.router.add_get('/Items', fake.items)
    app.router.add_get('/{other:.*}', fake.broken)  # library and user lists
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    fake.url = f'http://127.0.0.1:{runner.addresses[0][1]}'
    yield fake
    await runner.cleanup()


def _seer(available=(), exclude_downloaded=True):
    return MagicMock(exclude_downloaded=exclude_downloaded,
                     get_available_tmdb_ids=AsyncMock(return_value={'movie': set(available), 'tv': set()}))


@KINDS
@pytest.mark.parametrize('status', [401, 500, 503])
async def test_an_unread_library_stops_the_run_and_keeps_what_is_known(server, kind, status):
    server.status = status
    with pytest.raises(LibraryUnreadError, match='Library 2') as raised:
        await load_library_content(server.env(kind), _seer())
    assert raised.value.content == {'movie': {'550'}}  # AI Search still excludes these


@KINDS
async def test_an_unread_list_of_libraries_stops_the_run(server, kind):
    with pytest.raises(LibraryUnreadError, match='could not list the libraries'):
        await load_library_content(server.env(kind, libraries=()), _seer())


@KINDS
async def test_seer_availability_stands_in_for_an_unread_library(server, kind):
    server.status = 500
    assert await load_library_content(server.env(kind), _seer(['603'])) == {'movie': {'550', '603'}}


@KINDS
async def test_a_deleted_library_or_the_opt_out_does_not_stop_the_run(server, kind):
    server.status = 404
    assert await load_library_content(server.env(kind), _seer()) == {'movie': {'550'}}
    server.status = 500
    assert await load_library_content(server.env(kind), _seer(exclude_downloaded=False)) == {}


@KINDS
async def test_a_recommendation_job_stops_before_requesting(server, kind):
    server.status = 500
    job = RecommendationAutomation.__new__(RecommendationAutomation)
    job.env_vars, job.logger, job.db_manager, job.job_data = server.env(kind), MagicMock(), MagicMock(), {}
    module = 'api_service.jobs.recommendation_automation'
    with patch(f'{module}.MediaUserTraktAugmentor.from_env'), patch(f'{module}.MediaUserSimklAugmentor.from_env'), \
            patch(f'{module}.MediaUserFloppyAugmentor.from_env'):
        await getattr(job, f'_init_{kind}_handler')(_seer(), MagicMock(), 5, 5, [{'id': '1'}], 10)
    handler = job.media_handler
    await getattr(handler, f'{kind}_client').close()
    with patch('api_service.handler.base_handler.load_env_vars', return_value={}):
        with pytest.raises(LibraryUnreadError, match='Library 2'):
            await handler.add_available_content()
        handler.seer_client = _seer(['603'])
        await handler.add_available_content()
    assert handler.existing_content_sets['movie'] == {'550', '603'}


async def test_a_fully_read_library_never_stops_a_run():
    handler = make_handler()
    handler.seer_client = _seer()
    with patch('api_service.handler.base_handler.load_env_vars', return_value={}):
        await handler.add_available_content()


async def test_cleanup_does_not_judge_favorites_from_an_unread_library(server):
    """The favorite copy of a title may sit in the library that could not be read."""
    server.status = 500
    with pytest.raises(LibraryUnreadError):
        await _build_plex_favorite_map(server.env('plex'))
