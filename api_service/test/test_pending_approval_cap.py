"""Per-user cap on suggestions awaiting approval (#600), on a real SQLite database."""
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api_service.db import database_manager as dm_mod
from api_service.db.database_manager import DatabaseManager
from api_service.db.job_repository import JobRepository
from api_service.handler.jellyfin_handler import JellyfinHandler
from api_service.handler.plex_handler import PlexHandler


@pytest.fixture
def db(tmp_path):
    """A fresh SQLite DatabaseManager on a temp file, with the real schema."""
    with (
        patch.object(dm_mod, "DB_PATH", str(tmp_path / "cap.db")),
        patch("api_service.db.database_manager.load_env_vars", return_value={"DB_TYPE": "sqlite"}),
    ):
        DatabaseManager._instance = None
        yield DatabaseManager()
    DatabaseManager._instance = None


def _execute(db, query, params=()):
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(query, params)
        conn.commit()
        return cursor.lastrowid


def _job(db, cap):
    return _execute(
        db,
        "INSERT INTO discover_jobs (name, media_type, filters, schedule_type, schedule_value, "
        "max_pending_approvals_per_user) VALUES ('j', 'movie', '{}', 'preset', 'daily', ?)",
        (cap,),
    )


def _row(db, tmdb_id, status, job_id, user_id):
    _execute(
        db,
        "INSERT INTO pending_requests (tmdb_id, media_type, user_id, payload, status, job_id) "
        "VALUES (?, 'movie', ?, '{}', ?, ?)",
        (tmdb_id, user_id, status, job_id),
    )


def _enqueue(db, tmdb_id, job_id, user_id, status="awaiting_approval"):
    return db.enqueue_request(tmdb_id, "movie", user_id, {}, status=status, job_id=job_id)


def test_user_at_the_cap_is_skipped_while_others_are_queued(db, caplog):
    job = _job(db, 2)
    other_job = _job(db, 2)
    _row(db, "1", "awaiting_approval", job, "u")
    _row(db, "2", "awaiting_approval", job, "u")
    # Other jobs and closed or delivered rows never count.
    _row(db, "3", "awaiting_approval", other_job, "v")
    _row(db, "4", "rejected", job, "v")
    _row(db, "5", "queued", job, "v")

    with caplog.at_level(logging.INFO):
        assert _enqueue(db, "10", job, "u") is False
    assert "2 suggestion(s) awaiting approval per user" in caplog.text
    assert _enqueue(db, "11", job, "v") is True
    assert _enqueue(db, "12", other_job, "u") is True


def test_zero_cap_and_direct_delivery_ignore_the_limit(db):
    uncapped = _job(db, 0)
    capped = _job(db, 1)
    for job in (uncapped, capped):
        _row(db, f"9{job}", "awaiting_approval", job, "u")

    assert _enqueue(db, "20", uncapped, "u") is True
    assert _enqueue(db, "21", capped, "u", status="queued") is True
    assert _enqueue(db, "22", capped, "u") is False


def test_rows_without_a_media_user_share_one_cap(db):
    job = _job(db, 1)
    _row(db, "1", "awaiting_approval", job, None)

    assert _enqueue(db, "2", job, None) is False
    assert db.count_pending_approvals(job, None) == 1


def test_cap_round_trips_through_the_job_repository(db):
    with patch("api_service.db.job_repository.DatabaseManager", return_value=db):
        repository = JobRepository()
        job_id = repository.create_job({
            "name": "j", "media_type": "movie", "schedule_type": "preset", "schedule_value": "daily",
            "max_pending_approvals_per_user": 3,
        })
        assert repository.get_job(job_id)["max_pending_approvals_per_user"] == 3
        repository.update_job(job_id, {"max_pending_approvals_per_user": 0})
        assert repository.get_job(job_id)["max_pending_approvals_per_user"] == 0
        assert repository.get_all_jobs()[0]["max_pending_approvals_per_user"] == 0


def _seer(job_id, cap=2, delivery_mode="manual"):
    return SimpleNamespace(queue_context={
        "job_id": job_id, "max_pending_approvals_per_user": cap, "delivery_mode": delivery_mode,
    })


@pytest.fixture
def capped_db(db):
    """Job 1 capped at 2 with user ``u`` at the cap, handlers reading this database."""
    job = _job(db, 2)
    _row(db, "1", "awaiting_approval", job, "u")
    _row(db, "2", "awaiting_approval", job, "u")
    with (
        patch("api_service.handler.base_handler.DatabaseManager", return_value=db),
        patch("api_service.handler.base_handler.load_env_vars", return_value={}),
    ):
        yield job


@pytest.mark.asyncio
async def test_jellyfin_skips_a_capped_user_before_fetching_anything(capped_db):
    client = MagicMock(existing_content={}, get_recent_items=AsyncMock(return_value={}))
    handler = JellyfinHandler(client, _seer(capped_db), MagicMock(), logging.getLogger("t"), 1, 1,
                              selected_users=[{"id": "u", "name": "U"}, {"id": "v", "name": "V"}],
                              use_llm=False)

    await handler.process_recent_items()

    assert [call.args[0]["id"] for call in client.get_recent_items.await_args_list] == ["v"]


@pytest.mark.asyncio
async def test_jellyfin_direct_delivery_ignores_the_cap(capped_db):
    client = MagicMock(existing_content={}, get_recent_items=AsyncMock(return_value={}))
    handler = JellyfinHandler(client, _seer(capped_db, delivery_mode="automatic"), MagicMock(),
                              logging.getLogger("t"), 1, 1,
                              selected_users=[{"id": "u", "name": "U"}], use_llm=False)

    await handler.process_recent_items()

    client.get_recent_items.assert_awaited_once()


@pytest.mark.asyncio
async def test_plex_skips_the_capped_user_group_before_the_llm(capped_db):
    handler = PlexHandler(MagicMock(existing_content={}), _seer(capped_db), MagicMock(),
                          logging.getLogger("t"), 1, 1, use_llm=True)
    handler.process_llm_recommendations = AsyncMock()
    seeds = [{"tmdb_id": "10", "media_type": "movie", "title": "A", "date": 1, "user_id": user}
             for user in ("u", "v")]

    await handler._process_seed_groups(seeds)

    assert [call.args[0]["id"] for call in handler.process_llm_recommendations.await_args_list] == ["v"]
