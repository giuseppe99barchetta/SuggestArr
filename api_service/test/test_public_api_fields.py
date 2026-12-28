from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml
from flask import Flask, g

from api_service.api.v1.blueprint import public_api_v1_bp


def _client():
    app = Flask(__name__)
    app.config['TESTING'] = True

    @app.before_request
    def authenticate_test_request():
        g.current_user = {'id': 1, 'username': 'tester', 'role': 'admin'}
        g.auth_method = 'test'
        g.api_key_id = None
        g.api_key_name = None

    app.register_blueprint(public_api_v1_bp, url_prefix='/api/v1')
    return app.test_client()


@pytest.mark.parametrize('status', ['all', 'already_requested'])
def test_suggestion_status_reaches_repository(status):
    class SuggestionsDatabase:
        db_type = 'sqlite'

        def __init__(self):
            self.status = None

        def list_suggestions(self, _owner_id, status, *_args, **_kwargs):
            self.status = status
            return [], 0

    database = SuggestionsDatabase()
    with patch('api_service.api.v1.blueprint.DatabaseManager', return_value=database):
        response = _client().get(f'/api/v1/suggestions?status={status}')

    assert response.status_code == 200
    assert database.status == status


def test_job_payload_includes_all_safe_job_configuration_fields():
    job = {
        'id': 1, 'name': 'Daily recommendations', 'job_type': 'recommendation', 'enabled': True,
        'media_type': 'both', 'filters': {'vote_average_gte': 7}, 'schedule_type': 'preset',
        'schedule_value': 'daily', 'max_results': 20, 'user_ids': ['media-user'], 'is_system': True,
        'owner_id': 1, 'pause_if_pending_requests': True, 'prevent_suggestions_if_unwatched': False,
        'unwatched_suggestion_days': 7, 'delivery_mode': 'inherit',
        'seer_identity_mode': 'technical_user', 'request_profiles': {'movie': {'serverId': 1}},
        'approval_pause_mode': 'inherit', 'max_requests_per_user': 0,
        'request_limit_window_hours': 24, 'max_pending_approvals_per_user': 2, 'created_at': None, 'updated_at': None,
    }

    class JobsRepository:
        def get_all_jobs(self):
            return [job]

    with patch('api_service.api.v1.blueprint.JobRepository', return_value=JobsRepository()):
        response = _client().get('/api/v1/jobs')

    assert response.status_code == 200
    assert response.get_json()['data'][0] == job


def test_openapi_documents_public_filters_and_full_resource_schemas():
    spec = yaml.safe_load(
        (Path(__file__).parents[1] / 'openapi' / 'public-api-v1.yaml').read_text(encoding='utf-8')
    )

    suggestion_status = next(
        parameter for parameter in spec['paths']['/api/v1/suggestions']['get']['parameters']
        if parameter['name'] == 'status'
    )
    assert {'all', 'already_requested'} <= set(suggestion_status['schema']['enum'])
    assert 'already_requested' in spec['components']['schemas']['Suggestion']['properties']['status']['enum']
    assert {'filters', 'request_profiles', 'approval_pause_mode', 'max_requests_per_user', 'request_limit_window_hours', 'max_pending_approvals_per_user'} <= set(spec['components']['schemas']['Job']['properties'])
    assert {'request_profile', 'media_user_id', 'user_name'} <= set(spec['components']['schemas']['Suggestion']['properties'])
    assert {'source_origin', 'source_media_id', 'media_user', 'metadata'} <= set(spec['components']['schemas']['Request']['properties'])
    action_request = spec['paths']['/api/v1/suggestions/actions']['post']['requestBody']
    assert action_request['required'] is True
    assert action_request['content']['application/json']['example'] == {
        'action': 'approve', 'ids': [123], 'remove_blacklist': False,
    }


def test_run_detail_includes_credential_free_delivery_correlation():
    run = {'id': 9, 'job_id': 1, 'job_name': 'Daily', 'status': 'completed',
           'trigger_source': 'api', 'results_count': 1, 'requested_count': 1,
           'error_message': None, 'started_at': None, 'finished_at': None}
    delivery = {'id': 14, 'execution_id': 9, 'job_id': 1, 'status': 'queued',
                'retry_count': 0, 'last_attempt_at': None, 'next_attempt_at': None,
                'last_error': None, 'created_at': None}

    class JobsRepository:
        def get_execution(self, execution_id):
            return run if execution_id == 9 else None

        def get_job(self, job_id):
            return {'id': job_id, 'owner_id': 1}

        def get_execution_deliveries(self, execution_id):
            return [delivery] if execution_id == 9 else []

    with patch('api_service.api.v1.blueprint.JobRepository', return_value=JobsRepository()):
        response = _client().get('/api/v1/runs/9')

    assert response.status_code == 200
    assert response.get_json()['data']['deliveries'] == [delivery]


@pytest.mark.parametrize('action', ['reject', 'blacklist'])
@pytest.mark.parametrize('enabled', [True, False])
def test_rejecting_over_the_api_asks_for_an_alternative_like_the_dashboard(action, enabled):
    database = MagicMock()
    database.decide_suggestions.return_value = 1
    with patch('api_service.api.v1.blueprint.DatabaseManager', return_value=database), \
            patch('api_service.api.v1.blueprint._suggestion_scope'), \
            patch('api_service.api.v1.blueprint.load_env_vars', return_value={'REPLACE_REJECTED_REQUESTS': enabled}):
        response = _client().post('/api/v1/suggestions/actions', json={'action': action, 'ids': [1]})

    assert response.status_code == 200
    assert database.decide_suggestions.call_args.kwargs.get('replace_rejected', False) is enabled
