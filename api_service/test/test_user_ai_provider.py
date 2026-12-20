"""A person can set up their own AI provider; everyone else uses the one the administrator shared."""
from unittest.mock import patch

import pytest
from flask import Flask, g

import api_service.db.database_manager as dm_mod
from api_service.blueprints.config import routes
from api_service.db.database_manager import DatabaseManager
from api_service.services.llm import llm_service

PUBLIC = 'https://api.example.com/v1'
SHARED = {'OPENAI_API_KEY': 'admin-key', 'OPENAI_BASE_URL': '', 'LLM_MODEL': 'shared-model'}


@pytest.fixture
def db(tmp_path):
    with patch.object(dm_mod, 'DB_PATH', str(tmp_path / 'ai.db')), \
            patch('api_service.db.database_manager.load_env_vars', return_value={'DB_TYPE': 'sqlite'}):
        DatabaseManager._instance = None
        yield DatabaseManager()
        DatabaseManager._instance = None


@pytest.fixture(autouse=True)
def no_dns():
    """Addresses are checked for real only where a test says so."""
    with patch.object(routes, 'validate_url'):
        yield


@pytest.fixture
def shared_config():
    with patch.object(llm_service.ConfigService, 'get_runtime_config', return_value=dict(SHARED)):
        yield


def make_user(db, name, role='user', can_manage_ai=0):
    user_id = db.create_auth_user(name, 'hash', role)
    db.update_auth_user(user_id, {'can_manage_ai': can_manage_ai})
    return user_id


def save_personal(db, user_id, **values):
    import json
    db.create_user_media_profile(user_id=user_id, provider='openai', external_user_id=str(user_id),
                                 external_username='x', access_token=json.dumps(
                                     {'api_key': '', 'base_url': '', 'model': '', **values}))


def test_a_person_with_permission_and_their_own_provider_uses_it(db, shared_config):
    user = make_user(db, 'ann', can_manage_ai=1)
    save_personal(db, user, api_key='ann-key', model='ann-model')
    config = llm_service.llm_runtime_config(user)
    assert (config['OPENAI_API_KEY'], config['LLM_MODEL']) == ('ann-key', 'ann-model')
    assert llm_service.get_llm_client(user).api_key == 'ann-key'


def test_everyone_else_gets_the_shared_provider(db, shared_config):
    user = make_user(db, 'bob', can_manage_ai=1)
    assert llm_service.llm_runtime_config(user)['OPENAI_API_KEY'] == 'admin-key'  # no personal provider yet
    assert llm_service.llm_runtime_config(None)['OPENAI_API_KEY'] == 'admin-key'  # scheduled work, no person
    save_personal(db, user, api_key='bob-key')
    db.update_auth_user(user, {'can_manage_ai': 0})  # permission taken away
    assert llm_service.llm_runtime_config(user)['OPENAI_API_KEY'] == 'admin-key'
    db.update_auth_user(user, {'can_manage_ai': 1, 'is_active': 0})  # account disabled
    assert llm_service.llm_runtime_config(user)['OPENAI_API_KEY'] == 'admin-key'


def test_an_administrator_may_have_a_personal_provider_too(db, shared_config):
    admin = make_user(db, 'root', role='admin')
    save_personal(db, admin, api_key='root-key')
    assert llm_service.llm_runtime_config(admin)['OPENAI_API_KEY'] == 'root-key'


def test_the_admin_key_never_goes_to_an_address_a_person_chose(db, shared_config):
    user = make_user(db, 'cy', can_manage_ai=1)
    save_personal(db, user, base_url='http://ollama.lan:11434/v1')  # a local provider, no key
    config = llm_service.llm_runtime_config(user)
    assert config['OPENAI_API_KEY'] == '' and config['OPENAI_BASE_URL'] == 'http://ollama.lan:11434/v1'
    assert config['LLM_MODEL'] == 'shared-model'  # no personal model: the shared setting
    client = llm_service.get_llm_client(user)
    assert client.api_key != 'admin-key' and 'ollama.lan' in str(client.base_url)


def test_a_personal_provider_is_not_a_media_server_account(db):
    user = make_user(db, 'di', can_manage_ai=1)
    save_personal(db, user, api_key='k')
    assert db.get_user_media_profiles(user) == []  # it would otherwise count as a media identity


# ---- the settings endpoints ---------------------------------------------------

def call(db, user_id, method, body=None):
    app = Flask(__name__)
    app.register_blueprint(routes.config_bp, url_prefix='/api/config')
    account = db.get_auth_user_by_id(user_id) if user_id else None

    @app.before_request
    def _caller():
        if account:
            g.current_user = {'id': str(account['id']), 'username': account['username'], 'role': account['role'],
                              'can_manage_ai': account['can_manage_ai']}

    with patch.object(routes, 'DatabaseManager', return_value=db):
        return getattr(app.test_client(), method)('/api/config/openai/user', json=body)


def test_only_people_allowed_to_manage_ai_reach_the_endpoints(db):
    plain = make_user(db, 'eve')
    assert call(db, None, 'get').status_code == 401
    for method in ('get', 'post', 'delete'):
        assert call(db, plain, method, {'openai_api_key': 'k'} if method == 'post' else None).status_code == 403


def test_save_read_edit_and_remove_a_personal_provider(db, shared_config):
    user = make_user(db, 'fay', can_manage_ai=1)
    assert call(db, user, 'get').status_code == 404
    assert call(db, user, 'post', {'openai_api_key': 'sk-secret-1234', 'llm_model': 'm1'}).status_code == 200
    shown = call(db, user, 'get').get_json()
    assert shown['openai_api_key'] == '****1234' and 'secret' not in str(shown) and shown['llm_model'] == 'm1'
    # editing only the model keeps the saved key
    assert call(db, user, 'post', {'llm_model': 'm2', 'openai_base_url': ''}).status_code == 200
    assert llm_service.llm_runtime_config(user)['OPENAI_API_KEY'] == 'sk-secret-1234'
    assert llm_service.llm_runtime_config(user)['LLM_MODEL'] == 'm2'
    assert call(db, user, 'delete').status_code == 200
    assert llm_service.llm_runtime_config(user)['OPENAI_API_KEY'] == 'admin-key'


def test_a_changed_address_does_not_keep_the_old_key(db):
    user = make_user(db, 'gus', can_manage_ai=1)
    call(db, user, 'post', {'openai_api_key': 'k-old', 'openai_base_url': 'https://a.example/v1'})
    call(db, user, 'post', {'openai_base_url': 'https://b.example/v1'})
    stored = llm_service.personal_llm_settings(user)
    assert stored['api_key'] == '' and stored['base_url'] == 'https://b.example/v1'


@pytest.mark.parametrize('body', [
    {}, {'openai_api_key': 5}, {'openai_base_url': 'ftp://x'}, {'openai_base_url': 'not a url'},
    {'openai_api_key': 'k' * 600}, {'openai_api_key': 'k', 'llm_model': ['m']},
])
def test_invalid_provider_settings_are_refused(db, body):
    user = make_user(db, 'hal', can_manage_ai=1)
    assert call(db, user, 'post', body).status_code == 400
    assert llm_service.personal_llm_settings(user) is None


# ---- where a personal address may point --------------------------------------

def test_only_an_administrator_may_point_the_server_at_a_private_address(db):
    from api_service.utils import ssrf_guard
    plain = make_user(db, 'ivy', can_manage_ai=1)
    admin = make_user(db, 'root2', role='admin')
    body = {'openai_base_url': 'http://127.0.0.1:11434/v1'}
    with patch.object(routes, 'validate_url', ssrf_guard.validate_url):
        assert call(db, plain, 'post', body).status_code == 400
        assert call(db, admin, 'post', body).status_code == 200
    assert llm_service.personal_llm_settings(plain) is None
    assert llm_service.personal_llm_settings(admin)['base_url'] == body['openai_base_url']


def test_a_non_admin_personal_address_is_connected_to_only_through_the_public_only_transport(db, shared_config):
    from api_service.services.http.public_only_transport import PublicOnlyTransport
    user = make_user(db, 'jo', can_manage_ai=1)
    save_personal(db, user, api_key='jo-key', base_url=PUBLIC)
    client = llm_service.get_llm_client(user)
    assert isinstance(client._client._transport, PublicOnlyTransport) and client._client.follow_redirects is False
    admin = make_user(db, 'root3', role='admin')
    save_personal(db, admin, api_key='k', base_url='http://127.0.0.1:11434/v1')
    assert not isinstance(llm_service.get_llm_client(admin)._client._transport, PublicOnlyTransport)  # the LAN is allowed
    assert not isinstance(llm_service.get_llm_client(None)._client._transport, PublicOnlyTransport)  # the shared provider


def test_a_personal_provider_decides_about_reasoning_effort_itself(db):
    shared = {**SHARED, 'LLM_REASONING_EFFORT': 'medium', 'LLM_REASONING_EFFORT_ANY_PROVIDER': True}
    with patch.object(llm_service.ConfigService, 'get_runtime_config', return_value=shared):
        user = make_user(db, 'kim', can_manage_ai=1)
        # saved before the fields existed: shared level, automatic rule, the admin switch does not apply
        save_personal(db, user, api_key='k', base_url=PUBLIC)
        config = llm_service.llm_runtime_config(user)
        assert config['LLM_REASONING_EFFORT'] == 'medium' and config['LLM_REASONING_EFFORT_ANY_PROVIDER'] is False
        assert llm_service.resolve_reasoning_effort(config, 'qwen') is None
        save_personal(db, user, api_key='k', base_url=PUBLIC, reasoning_effort='LOW', reasoning_effort_any_provider=True)
        config = llm_service.llm_runtime_config(user)
        assert llm_service.resolve_reasoning_effort(config, 'qwen') == 'low'
        save_personal(db, user, api_key='k', base_url=PUBLIC, reasoning_effort='bogus', reasoning_effort_any_provider='yes')
        config = llm_service.llm_runtime_config(user)
        assert (config['LLM_REASONING_EFFORT'], config['LLM_REASONING_EFFORT_ANY_PROVIDER']) == ('medium', False)


def test_reasoning_settings_are_saved_returned_and_validated(db, shared_config):
    user = make_user(db, 'lou', can_manage_ai=1)
    assert call(db, user, 'post', {'openai_api_key': 'sk-1', 'reasoning_effort': 'High',
                                   'reasoning_effort_any_provider': True}).status_code == 200
    shown = call(db, user, 'get').get_json()
    assert (shown['reasoning_effort'], shown['reasoning_effort_any_provider']) == ('high', True)
    for body in ({'reasoning_effort': 'max'}, {'reasoning_effort': 3}, {'reasoning_effort': None},
                 {'reasoning_effort_any_provider': 'true'}):
        assert call(db, user, 'post', {'openai_api_key': 'sk-1', **body}).status_code == 400
    # the edit-the-model path keeps the key and resets the fields left out to their defaults
    assert call(db, user, 'post', {'llm_model': 'm2'}).status_code == 200
    shown = call(db, user, 'get').get_json()
    assert (shown['reasoning_effort'], shown['reasoning_effort_any_provider']) == ('', False)


def test_ai_search_reads_the_provider_once_per_call(db):
    """A provider removed mid-call cannot mix the shared settings with the personal address."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock
    # Every read returns a different provider, so any second read inside one call would show.
    reads = []
    providers = [
        {'OPENAI_API_KEY': 'first', 'LLM_MODEL': 'first-model', 'LLM_REASONING_EFFORT': 'low',
         'LLM_REASONING_EFFORT_ANY_PROVIDER': True, 'OPENAI_BASE_URL': PUBLIC, 'LLM_MAX_RETRIES': 0},
        {'OPENAI_API_KEY': 'second', 'LLM_MODEL': 'second-model', 'LLM_REASONING_EFFORT': 'medium',
         'LLM_REASONING_EFFORT_ANY_PROVIDER': True, 'OPENAI_BASE_URL': PUBLIC, 'LLM_MAX_RETRIES': 0},
        {'OPENAI_API_KEY': 'third', 'LLM_MODEL': 'third-model', 'LLM_REASONING_EFFORT': 'high',
         'LLM_REASONING_EFFORT_ANY_PROVIDER': False, 'OPENAI_BASE_URL': PUBLIC, 'LLM_MAX_RETRIES': 0},
    ]

    def runtime(user_id=None):
        reads.append(user_id)
        return dict(providers[min(len(reads), 3) - 1])

    fake = MagicMock()
    fake.chat.completions.create = AsyncMock(side_effect=RuntimeError('stop after the request is built'))
    with patch.object(llm_service, 'llm_runtime_config', side_effect=runtime), \
            patch.object(llm_service, 'get_llm_client', return_value=fake) as client:
        for search in (lambda: llm_service.interpret_search_query('q', [], user_id=7),
                       lambda: llm_service.generate_search_result_rationales('q', 'movie', {}, [{'title': 'T'}], user_id=7)):
            try:
                asyncio.run(search())
            except Exception:
                pass
    assert reads == [7, 7]  # one read per call
    assert [c.kwargs['config']['OPENAI_API_KEY'] for c in client.call_args_list] == ['first', 'second']
    sent = [(k['model'], k.get('reasoning_effort')) for k in
            (c.kwargs for c in fake.chat.completions.create.call_args_list)]
    assert sent == [('first-model', 'low'), ('second-model', 'medium')]
