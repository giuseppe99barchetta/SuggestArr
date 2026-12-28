"""AI Search requests keep their requester, and the list and counters follow ``REQUEST_VISIBILITY``."""
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from flask import Flask, g

from api_service.auth.limiter import limiter
from api_service.blueprints.ai_search import routes as ai_routes
from api_service.blueprints.automation import routes as automation_routes
from api_service.db import database_manager as dm_mod
from api_service.db.database_manager import DatabaseManager
from api_service.test.test_request_backend_gates import ARR
from api_service.test.test_request_ownership import (
    ACHIM, ACHIM_ID, ADMIN, ADMIN_ID, ROBERT, ROBERT_ID, USER, _client,
)

ACHIM_USER = {'id': ACHIM_ID, 'role': 'user'}
EVERYTHING = {'robert ai', 'achim ai', 'unowned ai'}


@pytest.fixture
def db(tmp_path):
    """A real SQLite database with three accounts and no media links yet."""
    with (
        patch.object(dm_mod, 'DB_PATH', str(tmp_path / 'scope.db')),
        patch('api_service.db.database_manager.load_env_vars', return_value={'DB_TYPE': 'sqlite'}),
    ):
        DatabaseManager._instance = None
        manager = DatabaseManager()
        for user_id, name in ((ADMIN_ID, 'admin'), (ACHIM_ID, 'achim'), (ROBERT_ID, 'robert')):
            _execute(manager, 'INSERT INTO auth_users (id, username, password_hash) VALUES (?, ?, ?)',
                     (user_id, name, 'x'))
        yield manager
    DatabaseManager._instance = None


def _execute(db, sql, params=()):
    with db.get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(sql, params)
        rows = [tuple(row) for row in cursor.fetchall()]
        conn.commit()
    return rows


def _link(db, user, media_user, provider='jellyfin', verified=True):
    db.create_user_media_profile(user['id'], provider, media_user, media_user, verified=verified)


def _ask(db, user, tmdb_id, search, service='jellyfin', **body):
    """Request a title from the AI Search page as ``user``; only Radarr/Sonarr is faked."""
    arr = MagicMock(add=AsyncMock(return_value=True))
    arr.__aenter__ = AsyncMock(return_value=arr)
    arr.__aexit__ = AsyncMock(return_value=False)
    app = Flask(__name__)
    app.config.update(TESTING=True, RATELIMIT_ENABLED=False)

    @app.before_request
    def authenticate():
        g.current_user = user

    limiter.init_app(app)
    app.register_blueprint(ai_routes.ai_search_bp, url_prefix='/api/ai-search')
    with patch.object(ai_routes.ConfigService, 'get_runtime_config',
                      return_value={**ARR, 'SELECTED_SERVICE': service}), \
            patch.object(ai_routes, 'ArrClient', return_value=arr), \
            patch.object(ai_routes, 'DatabaseManager', return_value=db):
        response = app.test_client().post('/api/ai-search/request', json={
            'tmdb_id': tmdb_id, 'media_type': 'movie', 'search_query': search,
            'metadata': {'title': f'Title {tmdb_id}'}, **body})
    assert response.status_code == 200


def _get(monkeypatch, db, user, mode, path):
    """Call an automation route as ``user``."""
    monkeypatch.setattr(automation_routes, '_localize', lambda *args, **kwargs: None)
    response = _client(monkeypatch, user, mode, db).get(f'/api/automation/requests/{path}')
    assert response.status_code == 200
    return response.get_json()


def _searches(monkeypatch, db, user, mode='own', query=''):
    """What ``user`` reads in the list, after checking that its total agrees."""
    listed = _get(monkeypatch, db, user, mode, f'ai-search{query}')
    assert listed['total'] == len(listed['data'])
    return {item['rationale'] for item in listed['data']}


def _total(monkeypatch, db, user, mode='own', query=''):
    stats = _get(monkeypatch, db, user, mode, f'stats{query}')
    # The rows were just inserted, so the monthly counter covers the period query too.
    assert stats['total'] == stats['this_month']
    return stats['total']


@pytest.fixture
def requests(db):
    """One AI request each by Robert, Achim (the admin's account too) and nobody, plus a job request for Robert."""
    _link(db, USER, ROBERT)
    _link(db, ADMIN, ACHIM)
    _ask(db, USER, 1, 'robert ai')
    _ask(db, ADMIN, 2, 'achim ai')
    _ask(db, ACHIM_USER, 3, 'unowned ai')
    db.save_user({'id': ROBERT, 'name': 'Robert'})
    db.save_request('movie', '4', '99', ROBERT)
    return db


@pytest.mark.parametrize('user, mode, searches, total', [
    (USER, 'all', EVERYTHING, 4),
    (USER, 'own', {'robert ai'}, 2),
    (USER, 'own_all', {'robert ai'}, 2),
    (ACHIM_USER, 'own', set(), 0),
    (ADMIN, 'all', EVERYTHING, 4),
    (ADMIN, 'own', EVERYTHING, 4),
    # own_all limits admins as well, exactly as in the other request lists.
    (ADMIN, 'own_all', {'achim ai'}, 1),
])
def test_ai_requests_and_stats_follow_the_visibility_mode(monkeypatch, requests, user, mode, searches, total):
    assert _searches(monkeypatch, requests, user, mode) == searches
    assert _total(monkeypatch, requests, user, mode) == total


def test_a_selected_account_narrows_but_never_widens(monkeypatch, requests):
    selected = f'?user_id={ACHIM}'
    assert _searches(monkeypatch, requests, USER, 'own', selected) == {'robert ai'}
    assert _total(monkeypatch, requests, USER, 'own', selected) == 2
    assert _searches(monkeypatch, requests, ADMIN, 'all', selected) == {'achim ai'}
    assert _total(monkeypatch, requests, ADMIN, 'all', selected) == 1


def test_an_unverified_link_neither_reads_nor_owns(monkeypatch, requests):
    _link(requests, ACHIM_USER, ROBERT, verified=False)
    assert _searches(monkeypatch, requests, ACHIM_USER) == set()
    # Only the job request counts: those lists accept any link, AI searches do not.
    assert _total(monkeypatch, requests, ACHIM_USER) == 1
    _ask(requests, ACHIM_USER, 5, 'typed by achim')
    assert _searches(monkeypatch, requests, USER) == {'robert ai'}


def test_the_same_id_on_another_server_is_another_person(monkeypatch, requests):
    _link(requests, ACHIM_USER, ROBERT, provider='plex')
    assert _searches(monkeypatch, requests, ACHIM_USER) == set()


def test_ids_sent_by_the_client_are_ignored(monkeypatch, db):
    _link(db, USER, ROBERT)
    _ask(db, ACHIM_USER, 1, 'forged', user_id=ROBERT, media_user_id=ROBERT, external_user_id=ROBERT,
         media_user_identity_id=1)
    assert _searches(monkeypatch, db, USER) == set()


def test_two_people_asking_for_one_title_each_see_their_own_search(monkeypatch, db):
    _link(db, USER, ROBERT)
    _link(db, ACHIM_USER, ACHIM)
    _ask(db, USER, 1, 'robert ai')
    _ask(db, ACHIM_USER, 1, 'achim ai')
    _ask(db, USER, 1, 'robert again')
    assert _searches(monkeypatch, db, USER) == {'robert ai'}
    assert _searches(monkeypatch, db, ACHIM_USER) == {'achim ai'}
    assert _total(monkeypatch, db, USER) == _total(monkeypatch, db, ACHIM_USER) == 1
    # Everyone's list still has one row per title.
    assert _searches(monkeypatch, db, ADMIN) == {'robert ai'}
    assert _total(monkeypatch, db, ADMIN) == 1


def test_asking_again_for_an_old_title_shows_the_new_search_and_date_only(monkeypatch, db):
    _link(db, USER, ROBERT)
    for tmdb_id, source in (('1', 'ai_search'), ('2', '99')):
        db.save_metadata({'id': tmdb_id, 'title': f'Title {tmdb_id}'}, 'movie')
        db.save_request('movie', tmdb_id, source, None, rationale='typed by someone else')
    _execute(db, "UPDATE requests SET requested_at='2020-01-01 00:00:00'")
    assert _searches(monkeypatch, db, USER) == set()
    _ask(db, USER, 1, 'mine 1')
    _ask(db, USER, 2, 'mine 2')
    assert _searches(monkeypatch, db, USER) == {'mine 1', 'mine 2'}
    assert _total(monkeypatch, db, USER) == 2


def test_one_person_on_two_servers_counts_a_title_once(monkeypatch, db):
    _link(db, USER, ROBERT)
    _link(db, USER, '42', provider='plex')
    _ask(db, USER, 1, 'on jellyfin')
    _ask(db, USER, 1, 'on plex', service='plex')
    assert _searches(monkeypatch, db, USER) == {'on plex'}
    assert _total(monkeypatch, db, USER) == 1


def test_a_title_requested_by_my_job_and_by_me_counts_once(monkeypatch, requests):
    _ask(requests, USER, 4, 'mine too')
    assert _searches(monkeypatch, requests, USER) == {'robert ai', 'mine too'}
    assert _total(monkeypatch, requests, USER) == 2


def test_ownership_follows_the_account_and_not_the_user(monkeypatch, requests):
    _link(requests, USER, ACHIM)
    assert _searches(monkeypatch, requests, USER) == {'achim ai'}
    # A media server reporting the account under another id keeps its requests.
    assert requests.move_media_user_identity('jellyfin', ACHIM, 'jf-new', user_id=ROBERT_ID)
    assert _searches(monkeypatch, requests, USER) == {'achim ai'}


def test_moving_an_account_never_drops_the_requests_of_the_destination(monkeypatch, requests):
    assert not requests.move_media_user_identity('jellyfin', ACHIM, ROBERT)
    assert _searches(monkeypatch, requests, USER) == {'robert ai'}


def test_a_page_of_a_restricted_list_keeps_its_total(monkeypatch, db):
    _link(db, USER, ROBERT)
    for tmdb_id in (1, 2, 3):
        _ask(db, USER, tmdb_id, f'search {tmdb_id}')
    listed = _get(monkeypatch, db, USER, 'own', 'ai-search?per_page=2&page=2&sort_by=title-asc')
    assert [item['rationale'] for item in listed['data']] == ['search 3']
    assert (listed['total'], listed['total_pages']) == (3, 2)


def test_cleaning_up_a_title_forgets_who_asked(requests):
    requests.delete_request_row('1', 'movie')
    assert _execute(requests, 'SELECT tmdb_id FROM ai_search_requests') == [('2',)]


def test_a_failure_to_store_the_requester_keeps_the_request(monkeypatch, db):
    _link(db, USER, ROBERT)
    with patch.object(db, 'save_ai_search_requester', side_effect=sqlite3.OperationalError('database is locked')):
        _ask(db, USER, 1, 'robert ai')
    assert _searches(monkeypatch, db, USER) == set()
    assert _searches(monkeypatch, db, ADMIN) == {'robert ai'}


def test_other_request_data_does_not_name_the_requester(requests):
    """``requests.user_id`` is read by lists that accept unverified links, so AI Search leaves it empty."""
    assert _execute(requests, "SELECT DISTINCT user_id FROM requests WHERE tmdb_source_id='ai_search'") == [(None,)]
