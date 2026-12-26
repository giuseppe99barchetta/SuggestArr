import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api_service.handler.jellyfin_handler import JellyfinHandler
from api_service.services.trakt.media_user_augmentor import TraktAugmentation


def _jellyfin_handler(augmentor):
    jf_client = MagicMock()
    jf_client.existing_content = {"movie": [], "tv": []}
    handler = JellyfinHandler(
        jf_client, MagicMock(), MagicMock(), logging.getLogger("test"),
        max_similar_movie=2, max_similar_tv=2,
        selected_users=[{"id": "jf-1", "name": "alice"}],
        use_llm=False,
        trakt_augmentor=augmentor,
    )
    return handler


def test_seed_and_skip_merge_for_linked_user():
    augmentor = MagicMock()
    augmentor.augment = AsyncMock(return_value=TraktAugmentation(
        seed_items=[{"tmdb_id": "11", "media_type": "movie", "title": "A"}],
        watched_ids={"movie": {"99"}, "tv": {"77"}},
    ))
    handler = _jellyfin_handler(augmentor)

    seeds = asyncio.run(handler._augment_user_trakt(1))

    # Trakt fully-watched ids joined the skip set
    assert "99" in handler.existing_content_sets["movie"]
    assert "77" in handler.existing_content_sets["tv"]
    # Seeds are returned for the caller to process additively
    assert len(seeds) == 1
    assert seeds[0]["tmdb_id"] == "11"
    assert seeds[0]["source_origin"] == "trakt_history"


def test_unlinked_user_is_noop():
    augmentor = MagicMock()
    augmentor.augment = AsyncMock(return_value=None)
    handler = _jellyfin_handler(augmentor)

    seeds = asyncio.run(handler._augment_user_trakt(1))

    assert seeds == []
    assert handler.existing_content_sets.get("movie", set()) == set()


def test_no_augmentor_is_noop():
    handler = _jellyfin_handler(None)
    seeds = asyncio.run(handler._augment_user_trakt(1))
    assert seeds == []


def test_seed_processing_failure_propagates():
    """_process_seed propagates tmdb failures to the caller."""
    handler = _jellyfin_handler(MagicMock())
    handler.tmdb_client.get_metadata = AsyncMock(side_effect=RuntimeError("tmdb down"))
    handler.request_similar_media = AsyncMock()

    seed = {"tmdb_id": "11", "media_type": "movie", "title": "A", "source_origin": "trakt_history"}
    with pytest.raises(RuntimeError, match="tmdb down"):
        asyncio.run(handler._process_seed({"id": "jf-1"}, seed))
    handler.request_similar_media.assert_not_awaited()


def test_process_seed_requests_similar():
    """_process_seed resolves, finds similar, and requests via Seer."""
    augmentor = MagicMock()
    augmentor.augment = AsyncMock(return_value=TraktAugmentation(
        seed_items=[{"tmdb_id": "11", "media_type": "movie", "title": "A"}],
        watched_ids={"movie": set(), "tv": set()},
    ))
    handler = _jellyfin_handler(augmentor)
    handler.tmdb_client.get_metadata = AsyncMock(return_value={"id": 11})
    handler.tmdb_client.find_similar_movies = AsyncMock(return_value=[{"id": 22}])
    handler.request_similar_media = AsyncMock()

    seed = {"tmdb_id": "11", "media_type": "movie", "title": "A", "source_origin": "trakt_history"}
    asyncio.run(handler._process_seed({"id": "jf-1"}, seed))

    handler.request_similar_media.assert_awaited_once()
    awaited_args = handler.request_similar_media.await_args.args
    assert awaited_args[1] == "movie"
    assert awaited_args[3]["_source_origin"] == "trakt_history"


def test_collect_trakt_seeds_returns_seeds_not_processes():
    """_collect_trakt_seeds_for_user fetches but does NOT process seeds."""
    augmentor = MagicMock()
    augmentor.augment = AsyncMock(return_value=TraktAugmentation(
        seed_items=[{"tmdb_id": "11", "media_type": "movie", "title": "A"}],
        watched_ids={"movie": {"99"}, "tv": set()},
    ))
    handler = _jellyfin_handler(augmentor)

    with patch("api_service.handler.jellyfin_handler.DatabaseManager") as DM:
        DM.return_value.upsert_media_user_identity.return_value = {"id": 1}
        seeds = asyncio.run(handler._collect_trakt_seeds_for_user(
            {"id": "jf-1", "name": "alice"}
        ))

    assert len(seeds) == 1
    assert seeds[0]["tmdb_id"] == "11"
    # Watched IDs should be merged into skip set by _augment_user_trakt
    assert "99" in handler.existing_content_sets["movie"]


def test_merge_seeds_dedup_and_sort():
    """_merge_seeds deduplicates by (media_type, tmdb_id) and sorts by date."""
    handler = _jellyfin_handler(None)
    seeds = [
        {"tmdb_id": "1", "media_type": "movie", "date": 1000, "title": "Old"},
        {"tmdb_id": "2", "media_type": "movie", "date": 3000, "title": "New"},
        {"tmdb_id": "1", "media_type": "movie", "date": 2000, "title": "Dup"},  # dupe tmdb_id, newer
        {"tmdb_id": "3", "media_type": "tv", "date": 500, "title": "TV"},
    ]
    merged = handler._merge_seeds(seeds)
    assert len(merged) == 3
    # Newest first, dupe keeps newest entry
    assert merged[0]["title"] == "New"
    assert merged[1]["title"] == "Dup"
    assert merged[2]["title"] == "TV"


def test_merge_seeds_caps_to_max_content():
    """_merge_seeds respects max_content cap."""
    handler = _jellyfin_handler(None)
    handler.max_content = 2
    seeds = [
        {"tmdb_id": str(i), "media_type": "movie", "date": i}
        for i in range(10)
    ]
    merged = handler._merge_seeds(seeds)
    assert len(merged) == 2
    # Newest first (highest date)
    assert merged[0]["date"] == 9
    assert merged[1]["date"] == 8


@pytest.mark.parametrize("job_type,other", [("tv", "movie"), ("movie", "tv")])
def test_merge_seeds_drops_other_media_type_before_cap(job_type, other):
    """#604: newest ratings of the other type must not crowd out the job's own seeds."""
    handler = _jellyfin_handler(None)
    setattr(handler, f"max_similar_{other}", 0)
    handler.max_content = 2
    rated_other = [{"tmdb_id": f"r{i}", "media_type": other, "rating": 9, "date": 100 + i} for i in range(3)]
    own = [{"tmdb_id": f"o{i}", "media_type": job_type, "date": i} for i in range(2)]
    merged = handler._merge_seeds(rated_other + own)
    assert [s["tmdb_id"] for s in merged] == ["o1", "o0"]


def test_merge_seeds_logs_when_no_seed_of_job_type(caplog):
    handler = _jellyfin_handler(None)
    handler.max_similar_movie = 0
    with caplog.at_level(logging.INFO, logger="test"):
        merged = handler._merge_seeds([{"tmdb_id": "1", "media_type": "movie", "rating": 8, "date": 1}])
    assert merged == []
    assert "No seeds of this job's media type; 1 seed(s)" in caplog.text


def _movie_item(**overrides):
    """A played Jellyfin movie item as returned by /Users/{id}/Items."""
    item = {
        "Type": "Movie",
        "Name": "Example Movie",
        "ProviderIds": {"Tmdb": "42"},
        "PremiereDate": "1990-06-22T00:00:00Z",
        "UserData": {"LastPlayedDate": "2026-09-05T19:40:46Z"},
    }
    item.update(overrides)
    return item


def _epoch(value):
    from datetime import datetime as dt
    return int(dt.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def test_seed_date_prefers_last_played_date():
    """Seed date comes from UserData.LastPlayedDate, not PremiereDate.

    Jellyfin returns no top-level DatePlayed or DateCreated, so without this
    the seed would carry the release date and _merge_seeds would rank the
    newest *released* titles instead of the most recently *watched* ones.
    """
    handler = _jellyfin_handler(None)
    user = {"id": "jf-1", "name": "alice"}

    seed = asyncio.run(handler._jellyfin_item_to_seed(
        _movie_item(), "Movies", False, user))

    assert seed is not None
    assert seed["date"] == _epoch("2026-09-05T19:40:46Z")
    assert seed["date"] != _epoch("1990-06-22T00:00:00Z")


def test_seed_date_falls_back_when_never_played():
    """With no UserData the older fallback chain still applies."""
    handler = _jellyfin_handler(None)
    user = {"id": "jf-1", "name": "alice"}
    item = _movie_item()
    del item["UserData"]

    seed = asyncio.run(handler._jellyfin_item_to_seed(item, "Movies", False, user))

    assert seed is not None
    assert seed["date"] == _epoch("1990-06-22T00:00:00Z")


def test_managed_history_seeds_are_added_to_skip_set_and_keep_rating():
    handler = _jellyfin_handler(None)
    repository = MagicMock()
    repository.get_watched_media_seeds.return_value = [{
        'tmdb_id': '44', 'media_type': 'movie', 'title': 'Imported',
        'rating': 9, 'source_origin': 'csv_import',
    }]
    handler.watched_history_repository = repository

    seeds = handler._augment_user_managed_history(12)

    assert seeds[0]['rating'] == 9
    assert seeds[0]['source_origin'] == 'csv_import'
    assert '44' in handler.existing_content_sets['movie']


def test_excluded_managed_history_is_skipped_as_seed_but_still_watched():
    handler = _jellyfin_handler(None)
    repository = MagicMock()
    repository.get_watched_media_seeds.return_value = [{
        'tmdb_id': '55', 'media_type': 'tv', 'title': 'Kids show', 'excluded': True,
    }]
    handler.watched_history_repository = repository

    seeds = handler._augment_user_managed_history(12)
    assert '55' in handler.existing_content_sets['tv']
    server_copy = {'tmdb_id': '55', 'media_type': 'tv', 'title': 'Kids show', 'date': 999}
    other = {'tmdb_id': '1', 'media_type': 'movie', 'title': 'Kept', 'date': 1}
    assert handler._merge_seeds(seeds + [server_copy, other]) == [other]


def test_merge_seeds_own_rating_wins_over_trakt_rating():
    handler = _jellyfin_handler(None)
    merged = handler._merge_seeds([
        {'tmdb_id': '1', 'media_type': 'movie', 'date': 9, 'title': 'Trakt', 'rating': 10,
         'source_origin': 'trakt_history'},
        {'tmdb_id': '1', 'media_type': 'movie', 'date': 1, 'title': 'Own', 'rating': 2,
         'source_origin': 'manual'},
        {'tmdb_id': '2', 'media_type': 'tv', 'date': 5, 'title': 'Trakt only', 'rating': 8,
         'source_origin': 'trakt_history'},
    ])
    assert [seed['title'] for seed in merged] == ['Trakt only', 'Own']


def test_trakt_source_adds_ratings_as_seeds_and_survives_rating_failure():
    from api_service.services.trakt import media_user_augmentor as module

    class FakeClient:
        ratings = [{'tmdb_id': '7', 'media_type': 'movie', 'title': 'Loved', 'rating': 9, 'watched_at': 5}]

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_recent_items(self, limit):
            return [{'tmdb_id': '1', 'media_type': 'movie', 'title': 'Recent'}]

        async def get_ratings(self, limit):
            if self.ratings is None:
                raise RuntimeError('trakt down')
            return self.ratings

    source = module.TraktWatchHistorySource('cid', '', db=MagicMock(), use_as_seed=True)
    source.resolver = MagicMock(resolve=MagicMock(return_value={'id': 1, 'access_token': 'a'}))
    with patch.object(module, 'TraktClient', FakeClient):
        seeds = asyncio.run(source.get_recent_items(1))
        assert [(s['title'], s.get('preference_signal')) for s in seeds] == [
            ('Recent', None), ('Loved', 'positive')]
        source.use_ratings = False
        assert [s['title'] for s in asyncio.run(source.get_recent_items(1))] == ['Recent']
        source.use_ratings = True
        FakeClient.ratings = None
        assert [s['title'] for s in asyncio.run(source.get_recent_items(1))] == ['Recent']


def test_merge_seeds_prioritizes_explicit_user_rating():
    handler = _jellyfin_handler(None)
    merged = handler._merge_seeds([
        {'tmdb_id': '1', 'media_type': 'movie', 'date': 100, 'title': 'Recent'},
        {'tmdb_id': '2', 'media_type': 'movie', 'date': 1, 'title': 'Loved', 'rating': 10},
    ])
    assert [seed['title'] for seed in merged] == ['Loved', 'Recent']


def test_merge_seeds_keeps_the_anime_flag_when_another_source_wins():
    handler = _jellyfin_handler(None)
    merged = handler._merge_seeds([
        {"tmdb_id": "1", "media_type": "tv", "date": 1000, "title": "Dark", "is_anime": True},
        {"tmdb_id": "1", "media_type": "tv", "date": 500, "title": "Dark", "rating": 9},
    ])
    assert len(merged) == 1
    assert merged[0]["rating"] == 9
    assert merged[0]["is_anime"] is True
