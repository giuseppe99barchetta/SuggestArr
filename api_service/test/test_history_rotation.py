"""AI history rotation (issue #611): each AI run draws its watched titles from the whole history."""

import asyncio
import random
from collections import Counter
from copy import deepcopy
from unittest.mock import MagicMock, patch

import pytest

from api_service.handler.base_handler import _rotation_weight, _sample_seeds
from api_service.services.llm.llm_service import MAX_HISTORY_ITEMS
from api_service.test.test_handler_trakt_augmentation import _jellyfin_handler


def _seeds(ratings):
    """Seeds sorted strongest first, as ``_merge_seeds`` orders them."""
    return [{'tmdb_id': str(i), 'media_type': 'movie', 'date': 1000 - i, 'title': f'T{i}', 'rating': rating}
            for i, rating in enumerate(ratings)]


def test_weights_favour_liked_titles():
    assert [_rotation_weight({'rating': r}) for r in (10, 9, 8, 7, 6, 3)] == [16, 9, 4, 1, 0, 0]
    assert _rotation_weight({}) == 4            # an unrated watch counts like an 8
    assert _rotation_weight({'rating': 'x'}) == 4


def test_sample_keeps_order_and_uses_disliked_titles_only_to_fill():
    seeds = _seeds([10, 9, 3, 8, 2])
    picked = _sample_seeds(seeds, 3, random.Random(1))
    assert [s['title'] for s in picked] == ['T0', 'T1', 'T3']   # the liked ones, in their order
    picked = _sample_seeds(seeds, 4, random.Random(1))
    assert len(picked) == 4 and picked == [s for s in seeds if s in picked]


def test_sampling_reaches_the_whole_history_and_prefers_high_ratings():
    seeds = _seeds([10] * 10 + [7] * 90)
    counts = Counter()
    for run in range(300):
        counts.update(s['title'] for s in _sample_seeds(seeds, 20, random.Random(run)))
    assert len(counts) == len(seeds)            # every title shows up over the runs
    top = sum(counts[f'T{i}'] for i in range(10)) / 10
    low = sum(counts[f'T{i}'] for i in range(10, 100)) / 90
    assert top > 4 * low                        # but a 10 is drawn far more often than a 7


def _merge(handler, seeds, seed=0):
    with patch('api_service.handler.base_handler.random', random.Random(seed)):
        return handler._merge_seeds(deepcopy(seeds))


def test_rotation_draws_a_different_slice_each_run():
    handler = _jellyfin_handler(None)
    handler.use_llm, handler.rotate_history, handler.max_content = True, True, 50
    seeds = _seeds([9] * 60)
    runs = [[s['title'] for s in _merge(handler, seeds, run)] for run in range(3)]
    assert all(len(r) == MAX_HISTORY_ITEMS for r in runs)   # never more than reaches the prompt
    assert runs[0] != runs[1] != runs[2]


@pytest.mark.parametrize('use_llm,rotate', [(True, False), (False, True)])
def test_without_ai_rotation_the_top_titles_are_kept(use_llm, rotate):
    handler = _jellyfin_handler(None)
    handler.use_llm, handler.rotate_history, handler.max_content = use_llm, rotate, 5
    seeds = _seeds([9] * 30)
    assert [s['title'] for s in _merge(handler, seeds)] == [f'T{i}' for i in range(5)]


def test_mixed_jobs_draw_up_to_the_prompt_limit_of_each_media_type():
    handler = _jellyfin_handler(None)
    handler.use_llm, handler.rotate_history, handler.max_content = True, True, 50
    seeds = _seeds([9] * 60) + [{**s, 'tmdb_id': f'tv{i}', 'media_type': 'tv'} for i, s in enumerate(_seeds([9] * 60))]
    assert len(_merge(handler, seeds)) == 2 * MAX_HISTORY_ITEMS


def test_small_history_is_sent_whole():
    handler = _jellyfin_handler(None)
    handler.use_llm, handler.rotate_history, handler.max_content = True, True, 50
    seeds = _seeds([8] * 12)
    assert [s['title'] for s in _merge(handler, seeds)] == [s['title'] for s in seeds]


def test_trakt_source_fetches_every_rating_when_rotating():
    from api_service.services.trakt import media_user_augmentor as module
    limits = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get_recent_items(self, limit):
            return []

        async def get_ratings(self, limit):
            limits.append(limit)
            return []

    source = module.TraktWatchHistorySource('cid', '', db=MagicMock(), use_as_seed=True, max_content=10)
    source.resolver = MagicMock(resolve=MagicMock(return_value={'id': 1, 'access_token': 'a'}))
    with patch.object(module, 'TraktClient', FakeClient):
        asyncio.run(source.get_recent_items(1))
        source.all_ratings = True
        asyncio.run(source.get_recent_items(1))
    assert limits == [10, None]


@pytest.mark.asyncio
@pytest.mark.parametrize('filters,rotating', [
    ({'use_llm': True, 'rotate_history': True}, True),
    ({'use_llm': True}, False),                         # existing jobs keep today's behaviour
    ({'use_llm': False, 'rotate_history': True}, False),
])
async def test_job_turns_rotation_on_only_for_ai_jobs(monkeypatch, filters, rotating):
    from api_service.jobs import recommendation_automation as recommendation_module
    from api_service.jobs.recommendation_automation import RecommendationAutomation
    from api_service.test.test_media_handler_integration import (
        FakeDatabaseManager, FakeJellyfinClient, FakeJobRepository, FakeSeerClient, FakeTMDbClient,
        build_job_data, build_runtime_config,
    )
    job_data = build_job_data('rotation')
    job_data['filters'].update(filters)
    augmentor = MagicMock()
    augmentor.source.all_ratings = False
    monkeypatch.setattr(recommendation_module.ConfigService, 'get_runtime_config',
                        lambda: deepcopy(build_runtime_config('jellyfin')))
    monkeypatch.setattr(recommendation_module, 'JobRepository', lambda: FakeJobRepository(job_data))
    monkeypatch.setattr(recommendation_module, 'DatabaseManager', lambda: FakeDatabaseManager())
    monkeypatch.setattr('api_service.utils.clients.SeerClient', lambda *args, **kwargs: FakeSeerClient())
    monkeypatch.setattr(recommendation_module, 'TMDbClient', lambda *args, **kwargs: FakeTMDbClient())
    monkeypatch.setattr(recommendation_module, 'JellyfinClient', lambda *args, **kwargs: FakeJellyfinClient())
    monkeypatch.setattr(recommendation_module.MediaUserTraktAugmentor, 'from_env', lambda *a, **k: augmentor)
    with patch('api_service.handler.base_handler.is_llm_configured', return_value=True):
        automation = await RecommendationAutomation.create(job_id=1, dry_run=True)
    assert automation.media_handler.rotate_history is rotating
    assert getattr(automation.media_handler.jellyfin_client, "rotate_history", False) is rotating
    assert augmentor.source.all_ratings is rotating
