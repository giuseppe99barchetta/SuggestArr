"""Floppy is a peer of Trakt/Simkl in the handlers (AC1, AC5, AC10)."""
import asyncio

from api_service.services.floppy.media_user_augmentor import FloppyAugmentation
from api_service.test.test_simkl_handler_wiring import FakeAugmentor, make_handler

RESULT = FloppyAugmentation(
    seed_items=[{"tmdb_id": "550", "media_type": "movie", "title": "Fight Club", "watched_at": 500}],
    watched_ids={"movie": {"550", "9"}, "tv": set()},
)


def test_seed_is_tagged_floppy_history_and_ids_are_excluded():
    aug = FakeAugmentor(RESULT)
    h = make_handler(floppy_augmentor=aug)
    seeds = asyncio.run(h._augment_user_floppy(7))
    assert aug.calls == [7]
    assert seeds[0]["tmdb_id"] == "550" and seeds[0]["source_origin"] == "floppy_history"
    assert h.existing_content_sets["movie"] == {"550", "9"}


def test_without_augmentor_nothing_happens():
    h = make_handler()
    assert asyncio.run(h._augment_user_floppy(7)) == []
    assert h.existing_content_sets == {}


def test_jobs_build_the_augmentor_only_with_a_url():
    from api_service.services.floppy.media_user_augmentor import MediaUserFloppyAugmentor
    assert MediaUserFloppyAugmentor.from_env({"FLOPPY_URL": ""}) is None


def _job(env):
    from unittest.mock import MagicMock
    from api_service.jobs.recommendation_automation import RecommendationAutomation
    job = RecommendationAutomation.__new__(RecommendationAutomation)
    job.env_vars, job.logger, job.db_manager = env, MagicMock(), MagicMock()
    job.job_data = {}
    return job


def test_jellyfin_and_plex_jobs_pass_a_floppy_augmentor_when_the_url_is_set():
    from unittest.mock import AsyncMock, MagicMock, patch
    mod = "api_service.jobs.recommendation_automation"
    env = {"FLOPPY_URL": "http://floppy.lan:8000", "JELLYFIN_API_URL": "http://jf", "JELLYFIN_TOKEN": "t",
           "PLEX_API_URL": "http://plex", "PLEX_TOKEN": "t"}
    client = MagicMock(init_existing_content=AsyncMock())
    for init, handler in (("_init_jellyfin_handler", "JellyfinHandler"), ("_init_plex_handler", "PlexHandler")):
        with patch(f"{mod}.JellyfinClient", return_value=client), patch(f"{mod}.PlexClient", return_value=client), \
             patch(f"{mod}.MediaUserTraktAugmentor.from_env", return_value=None), \
             patch(f"{mod}.MediaUserSimklAugmentor.from_env", return_value=None), \
             patch("api_service.services.floppy.media_user_augmentor.DatabaseManager", MagicMock()), \
             patch(f"{mod}.{handler}") as built:
            asyncio.run(getattr(_job(env), init)(MagicMock(), MagicMock(), 5, 5, [], 10))
        aug = built.call_args.kwargs["floppy_augmentor"]
        assert aug is not None and aug.base_url == "http://floppy.lan:8000", handler
