"""A slow server is a failed lookup for one title, not the end of the whole run.

``asyncio.TimeoutError`` is not an ``aiohttp.ClientError``, so per-title lookups catch both. Library and user
lists stay loud on purpose: an unread library must never look empty.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from api_service.services.omdb.omdb_client import OmdbClient
from api_service.services.plex.plex_client import PlexClient


def _slow(client):
    """Make every request of the client time out."""
    session = MagicMock()
    session.get.side_effect = asyncio.TimeoutError()
    client._get_session = AsyncMock(return_value=session)
    return client


@pytest.mark.parametrize('call', [
    lambda: _slow(OmdbClient('key')).get_rating('tt0816692'),
    lambda: _slow(PlexClient('token', 'http://plex')).get_metadata_provider_id('/library/metadata/1'),
])
def test_a_timeout_is_handled_like_any_other_network_error(call):
    assert asyncio.run(call()) is None
