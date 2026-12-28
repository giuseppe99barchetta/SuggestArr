"""The AI Search list and the request counters follow ``REQUEST_VISIBILITY`` like every other request list."""
from unittest.mock import patch

import pytest

from api_service.blueprints.automation import routes as automation_routes
from api_service.db import database_manager as dm_mod
from api_service.db.components.ai_search_mixin import AiSearchMixin
from api_service.db.database_manager import DatabaseManager
from api_service.test.test_request_ownership import ACHIM, ADMIN, ROBERT, USER, _client

EVERYTHING = {'robert ai', 'achim ai', 'unowned ai'}


@pytest.fixture
def db(tmp_path):
    """A real SQLite database with AI Search requests of Robert, Achim and nobody, plus one other request."""
    with (
        patch.object(dm_mod, 'DB_PATH', str(tmp_path / 'scope.db')),
        patch('api_service.db.database_manager.load_env_vars', return_value={'DB_TYPE': 'sqlite'}),
    ):
        DatabaseManager._instance = None
        manager = DatabaseManager()
        for tmdb_id, source, media_user, rationale in (
                ('1', 'ai_search', ROBERT, 'robert ai'), ('2', 'ai_search', ACHIM, 'achim ai'),
                ('3', 'ai_search', None, 'unowned ai'), ('4', '99', ROBERT, None)):
            manager.save_metadata({'id': tmdb_id, 'title': f'Title {tmdb_id}'}, 'movie')
            manager.save_request('movie', tmdb_id, source, media_user, rationale=rationale)
        yield manager
    DatabaseManager._instance = None


def _get(monkeypatch, db, user, mode, linked, path):
    """Call an automation route as ``user``, whose linked media accounts are ``linked``."""
    monkeypatch.setattr(db, 'get_user_media_profiles', lambda user_id: [{'external_user_id': i} for i in linked])
    monkeypatch.setattr(automation_routes, '_localize', lambda *args, **kwargs: None)
    response = _client(monkeypatch, user, mode, db).get(f'/api/automation/requests/{path}')
    assert response.status_code == 200
    return response.get_json()


@pytest.mark.parametrize('user, mode, linked, rationales, total', [
    (USER, 'all', [ROBERT], EVERYTHING, 4),
    (USER, 'own', [ROBERT], {'robert ai'}, 2),
    (USER, 'own_all', [ROBERT], {'robert ai'}, 2),
    (USER, 'own', [], set(), 0),
    (ADMIN, 'all', [ACHIM], EVERYTHING, 4),
    (ADMIN, 'own', [ACHIM], EVERYTHING, 4),
    # own_all limits admins as well, exactly as in the other request lists.
    (ADMIN, 'own_all', [ACHIM], {'achim ai'}, 1),
    (ADMIN, 'own_all', [], set(), 0),
])
def test_ai_requests_and_stats_follow_the_visibility_mode(monkeypatch, db, user, mode, linked, rationales, total):
    listed = _get(monkeypatch, db, user, mode, linked, 'ai-search')
    assert {item['rationale'] for item in listed['data']} == rationales
    assert listed['total'] == len(rationales)

    stats = _get(monkeypatch, db, user, mode, linked, 'stats')
    # The rows were just inserted, so the monthly counter covers the period query too.
    assert (stats['total'], stats['this_month']) == (total, total)


def test_a_selected_account_never_widens_the_list(monkeypatch, db):
    listed = _get(monkeypatch, db, USER, 'own', [ROBERT], f'ai-search?user_id={ACHIM}')
    assert {item['rationale'] for item in listed['data']} == {'robert ai'}
    assert _get(monkeypatch, db, USER, 'own', [ROBERT], f'stats?user_id={ACHIM}')['total'] == 2


def test_a_page_of_a_restricted_list_keeps_its_total(monkeypatch, db):
    listed = _get(monkeypatch, db, USER, 'own', [ROBERT, ACHIM], 'ai-search?per_page=1&page=2&sort_by=title-asc')
    assert [item['rationale'] for item in listed['data']] == ['achim ai']
    assert (listed['total'], listed['total_pages']) == (2, 2)


@pytest.mark.parametrize('db_type, placeholder', [
    ('sqlite', '?'), ('postgres', '%s'), ('mysql', '%s'), ('mariadb', '%s')])
def test_the_filter_uses_each_databases_placeholders(db_type, placeholder):
    mixin = AiSearchMixin()
    mixin.db_type = db_type
    assert mixin._user_ids_filter('user_id', ['a', 'b']) == (
        f' AND user_id IN ({placeholder},{placeholder})', ['a', 'b'])
