"""Global timezone settings, calendar boundaries and live scheduler updates."""
from contextlib import nullcontext
from datetime import datetime, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
import yaml
from flask import Flask, g

from api_service.api.v1 import blueprint as public_api
from api_service.blueprints.auth.routes import auth_bp
from api_service.blueprints.config.routes import config_bp
from api_service.config import config
from api_service.db import database_manager
from api_service.jobs.job_manager import JobManager
from api_service.services.config_service import CURRENT_VERSION


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    path = tmp_path / 'config.yaml'
    monkeypatch.setattr(config, 'CONFIG_PATH', str(path))
    monkeypatch.setattr(database_manager, 'DB_PATH', str(tmp_path / 'requests.db'))
    monkeypatch.setattr(database_manager.DatabaseManager, '_instance', None)
    monkeypatch.setattr(JobManager, '_instance', None)
    config.invalidate_config_cache()
    yield path
    config.invalidate_config_cache()


@pytest.fixture
def scheduler():
    manager = JobManager()
    manager.scheduler.start(paused=True)
    yield manager
    manager.scheduler.shutdown()


def _client(role):
    app = Flask(__name__)
    app.register_blueprint(config_bp, url_prefix='/api/config')
    app.register_blueprint(auth_bp, url_prefix='/api/auth')

    @app.before_request
    def set_user():
        g.current_user = {'id': '1', 'role': role}

    return app.test_client()


def _schedule(manager, schedule_type, value):
    manager.schedule_job({
        'id': 1, 'name': 'Suggestions', 'schedule_type': schedule_type, 'schedule_value': value,
    })
    return manager.scheduler.get_job('discover_job_1')


def test_defaults_to_utc_on_a_non_utc_host(monkeypatch, isolated_config):
    # Simulate the fallback APScheduler would use if a timezone were omitted.
    monkeypatch.setattr('apscheduler.schedulers.base.get_localzone', lambda: ZoneInfo('Asia/Kathmandu'))
    isolated_config.write_text('LOG_LEVEL: INFO\n')

    assert config.load_env_vars()['TIMEZONE'] == 'UTC'
    assert JobManager().scheduler.timezone == ZoneInfo('UTC')


@pytest.mark.parametrize('invalid', ['Mars/Olympus', '', None, 42, 'localtime'])
def test_invalid_timezone_is_rejected_and_bad_config_falls_back(isolated_config, invalid):
    config.save_env_vars({'TIMEZONE': 'America/Los_Angeles'})
    original = isolated_config.read_text()
    response = _client('admin').post('/api/config/section/advanced', json={'TIMEZONE': invalid})
    assert response.status_code == 400
    assert 'valid IANA timezone' in response.json['message']
    assert isolated_config.read_text() == original

    isolated_config.write_text(yaml.safe_dump({'TIMEZONE': invalid}))
    assert config.load_env_vars(force_reload=True)['TIMEZONE'] == 'UTC'


def test_advanced_section_persists_timezone_and_status_exposes_it_to_users(isolated_config):
    admin = _client('admin')
    user = _client('user')

    assert admin.post('/api/config/section/advanced', json={'TIMEZONE': 'Asia/Kathmandu'}).status_code == 200
    assert yaml.safe_load(isolated_config.read_text())['TIMEZONE'] == 'Asia/Kathmandu'
    assert admin.get('/api/config/section/advanced').json['data']['TIMEZONE'] == 'Asia/Kathmandu'
    assert user.get('/api/config/section/advanced').status_code == 403
    assert user.get('/api/config/status').json['timezone'] == 'Asia/Kathmandu'


@pytest.mark.parametrize(('preset', 'fire_time'), [
    ('daily', '2026-01-06T18:15:00+00:00'),
    ('weekly', '2026-01-11T18:15:00+00:00'),
    ('every_12h', '2026-01-06T06:15:00+00:00'),
    ('every_6h', '2026-01-06T00:15:00+00:00'),
    ('every_hour', '2026-01-06T00:15:00+00:00'),
])
def test_presets_follow_local_clock(scheduler, preset, fire_time):
    config.save_env_vars({'TIMEZONE': 'Asia/Kathmandu'})
    scheduler.refresh_timezone()
    trigger = _schedule(scheduler, 'preset', preset).trigger

    now = datetime(2026, 1, 6, tzinfo=timezone.utc)
    assert trigger.get_next_fire_time(None, now) == datetime.fromisoformat(fire_time)


def test_custom_cron_uses_standard_weekdays_and_observes_dst(scheduler):
    config.save_env_vars({'TIMEZONE': 'America/Los_Angeles'})
    scheduler.refresh_timezone()
    trigger = _schedule(scheduler, 'cron', '30 9 * * 1-5').trigger

    # The next run after Friday's run is Monday at 09:30 in either season.
    winter = trigger.get_next_fire_time(None, datetime(2026, 1, 9, 20, tzinfo=timezone.utc))
    summer = trigger.get_next_fire_time(None, datetime(2026, 7, 10, 20, tzinfo=timezone.utc))
    assert winter.isoformat() == '2026-01-12T09:30:00-08:00'
    assert summer.isoformat() == '2026-07-13T09:30:00-07:00'


def test_config_changes_reschedule_active_scheduler(scheduler):
    admin = _client('admin')
    jobs = scheduler.scheduler
    user_job_id = _schedule(scheduler, 'preset', 'daily').id
    jobs.add_job(lambda: None, 'cron', hour=5, minute=0, id='retention')
    jobs.add_job(lambda: None, 'cron', hour=4, id='paused', next_run_time=None)
    jobs.add_job(lambda: None, 'interval', minutes=5, id='worker')
    interval_trigger = jobs.get_job('worker').trigger
    interval_next_run = jobs.get_job('worker').next_run_time
    cron_run_times = {job_id: jobs.get_job(job_id).next_run_time for job_id in (user_job_id, 'retention')}

    assert admin.post('/api/config/section/advanced', json={'TIMEZONE': 'Asia/Kathmandu'}).status_code == 200
    assert jobs.timezone == ZoneInfo('Asia/Kathmandu')
    for job_id, hour in [(user_job_id, 0), ('retention', 5)]:
        job = jobs.get_job(job_id)
        assert job.trigger.timezone == jobs.timezone
        assert job.next_run_time.tzinfo == jobs.timezone
        assert (job.next_run_time.hour, job.next_run_time.minute) == (hour, 0)
        assert job.next_run_time != cron_run_times[job_id]
    assert jobs.get_job('paused').next_run_time is None
    assert jobs.get_job('worker').trigger is interval_trigger
    assert jobs.get_job('worker').next_run_time == interval_next_run

    assert admin.post('/api/config/import', json={
        'version': CURRENT_VERSION, 'settings': {'TIMEZONE': 'America/Los_Angeles'},
    }).status_code == 200
    assert jobs.get_job('retention').trigger.timezone == ZoneInfo('America/Los_Angeles')
    assert config.load_env_vars()['TIMEZONE'] == 'America/Los_Angeles'

    assert admin.post('/api/config/reset').status_code == 200
    assert jobs.get_job('retention').trigger.timezone == ZoneInfo('UTC')
    assert config.load_env_vars()['TIMEZONE'] == 'UTC'


def test_local_midnights_span_dst_changes():
    """A local day can cover 23 or 25 elapsed hours."""
    from api_service.db.components.ai_search_mixin import period_starts

    zone = ZoneInfo('America/Los_Angeles')
    assert period_starts(datetime(2026, 3, 9, 8), zone)['today'] == (
        datetime(2026, 3, 9, 7), datetime(2026, 3, 8, 8))
    assert period_starts(datetime(2026, 11, 2, 9), zone)['today'] == (
        datetime(2026, 11, 2, 8), datetime(2026, 11, 1, 7))


def test_public_and_home_counts_share_the_local_calendar(monkeypatch):
    """Monday June 1 starts at 07:00 UTC in Los Angeles. Both SQLite date formats are in use."""
    config.save_env_vars({'TIMEZONE': 'America/Los_Angeles'})
    db = database_manager.DatabaseManager()
    with db.get_connection() as conn:
        conn.create_function('current_timestamp', 0, lambda: '2026-06-01 08:00:00')
        conn.executemany(
            "INSERT INTO requests (tmdb_request_id, media_type, requested_by, requested_at, user_id) "
            "VALUES (?, 'movie', 'SuggestArr', ?, ?)",
            [('1', '2026-06-01 06:59:59', '1'), ('2', '2026-06-01 07:00:00', '1'),
             ('3', '2026-06-01T07:30:00', '2')])
        monkeypatch.setattr(db, 'get_connection', lambda: nullcontext(conn))
        with patch.object(public_api, 'datetime') as clock:
            clock.now.return_value = datetime(2026, 6, 1, 8, tzinfo=timezone.utc)
            expected = {'total': 3, 'today': 2, 'this_week': 2, 'this_month': 2}
            assert public_api._request_statistics(db) == expected
            assert public_api._request_statistics(db, ['1'])['today'] == 1
            home = db.get_requests_stats()
            assert {key: home[key] for key in expected} == expected


def test_api_key_expiry_respects_local_end_of_day_and_explicit_offsets():
    config.save_env_vars({'TIMEZONE': 'Asia/Kathmandu'})
    user = _client('user')
    for value, expected in [('2099-01-01T23:59:59', '2099-01-01T18:14:59'),
                            ('2099-01-01T23:59:59Z', '2099-01-01T23:59:59')]:
        result = user.post('/api/auth/api-keys', json={'name': 'Example', 'expires_at': value})
        assert result.status_code == 201
        assert result.json['expires_at'] == expected


def test_existing_log_handlers_follow_the_saved_zone_and_keep_files_in_utc(scheduler):
    """Changing zones affects console output while the log viewer can convert old entries too."""
    record = scheduler.logger.makeRecord('test', 20, '', 0, 'Example', (), None)
    record.created = datetime(2026, 6, 1, 2, tzinfo=timezone.utc).timestamp()
    console, file = scheduler.logger.handlers
    assert console.format(record).startswith('2026-06-01 02:00:00')
    result = _client('admin').post('/api/config/save', json={'TIMEZONE': 'America/Los_Angeles'})
    assert result.status_code == 200
    assert console.format(record).startswith('2026-05-31 19:00:00')
    assert file.format(record).startswith('2026-06-01 02:00:00')
