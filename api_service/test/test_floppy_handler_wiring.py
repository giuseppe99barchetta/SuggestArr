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
