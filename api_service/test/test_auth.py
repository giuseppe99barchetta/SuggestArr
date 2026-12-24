"""
Tests for the authentication system.

Covers:
  - AuthService: password hashing, JWT issuance/verification, refresh tokens
  - enforce_authentication middleware: allow/deny, setup-mode, DISABLE_AUTH
  - require_role decorator: role matching, 401/403 responses
  - Auth blueprint endpoints: setup, login, refresh, logout, me, status
  - Timing-safe login (verify_password always called)

Strategy
--------
AuthService tests are pure unit tests with no Flask or database required.

Middleware and blueprint tests use a minimal Flask app with DatabaseManager
patched at every import site so no real DB is touched.  An in-memory
dict simulates the auth_users and refresh_tokens tables.
"""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, MagicMock

import logging
logging.disable(logging.CRITICAL)

# Inject a stable test secret so secret_key.py never writes to disk.
TEST_SECRET = "test-secret-for-unit-tests-only-not-for-production"
os.environ['SUGGESTARR_SECRET_KEY'] = TEST_SECRET


# ---------------------------------------------------------------------------
# Helpers shared across test classes
# ---------------------------------------------------------------------------

def _make_valid_token(user_id=1, username="alice", role="admin"):
    """Return a valid JWT for use in test requests."""
    from api_service.auth.auth_service import AuthService
    return AuthService.create_access_token(user_id, username, role)


def _make_expired_token():
    """Return a JWT whose exp is in the past."""
    import jwt as pyjwt
    from api_service.auth.secret_key import load_secret_key
    past = datetime.now(tz=timezone.utc) - timedelta(seconds=1)
    payload = {
        "sub": "1", "username": "alice", "role": "admin",
        "iat": past - timedelta(minutes=16), "exp": past, "jti": "x",
    }
    return pyjwt.encode(payload, load_secret_key(), algorithm="HS256")


# ---------------------------------------------------------------------------
# AuthService — pure unit tests
# ---------------------------------------------------------------------------

class TestAuthService(unittest.TestCase):
    """Cryptographic primitives: no Flask, no DB."""

    def setUp(self):
        from api_service.auth.secret_key import invalidate_cache
        invalidate_cache()
        os.environ['SUGGESTARR_SECRET_KEY'] = TEST_SECRET

    def tearDown(self):
        from api_service.auth.secret_key import invalidate_cache
        invalidate_cache()

    # --- Password hashing ---

    def test_correct_password_verifies(self):
        from api_service.auth.auth_service import AuthService
        h = AuthService.hash_password("hunter2")
        self.assertTrue(AuthService.verify_password("hunter2", h))

    def test_wrong_password_rejected(self):
        from api_service.auth.auth_service import AuthService
        h = AuthService.hash_password("hunter2")
        self.assertFalse(AuthService.verify_password("wrong", h))

    def test_malformed_hash_returns_false(self):
        from api_service.auth.auth_service import AuthService
        self.assertFalse(AuthService.verify_password("anything", "not-a-bcrypt-hash"))

    def test_each_hash_unique_for_same_input(self):
        from api_service.auth.auth_service import AuthService
        h1 = AuthService.hash_password("same")
        h2 = AuthService.hash_password("same")
        self.assertNotEqual(h1, h2)
        self.assertTrue(AuthService.verify_password("same", h1))
        self.assertTrue(AuthService.verify_password("same", h2))

    # --- JWT ---

    def test_valid_token_round_trips(self):
        from api_service.auth.auth_service import AuthService
        token = AuthService.create_access_token(42, "bob", "user")
        payload = AuthService.verify_access_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["sub"], "42")
        self.assertEqual(payload["username"], "bob")
        self.assertEqual(payload["role"], "user")

    def test_expired_token_returns_none(self):
        from api_service.auth.auth_service import AuthService
        self.assertIsNone(AuthService.verify_access_token(_make_expired_token()))

    def test_tampered_signature_returns_none(self):
        import jwt as pyjwt
        from api_service.auth.auth_service import AuthService
        now = datetime.now(tz=timezone.utc)
        fake = pyjwt.encode(
            {"sub": "1", "username": "x", "role": "admin",
             "iat": now, "exp": now + timedelta(minutes=15), "jti": "y"},
            "wrong-secret-that-is-long-enough-for-hs256-minimum", algorithm="HS256",
        )
        self.assertIsNone(AuthService.verify_access_token(fake))

    def test_garbage_token_returns_none(self):
        from api_service.auth.auth_service import AuthService
        self.assertIsNone(AuthService.verify_access_token("not.a.jwt.at.all"))

    def test_deeply_nested_payload_returns_none(self):
        import jwt as pyjwt
        from api_service.auth.auth_service import AuthService

        depth = 20_000
        payload = b'{"nested":' + b'[' * depth + b']' * depth + b'}'
        token = pyjwt.api_jws.encode(payload, TEST_SECRET, algorithm="HS256")
        self.assertIsNone(AuthService.verify_access_token(token))

    def test_each_token_has_unique_jti(self):
        from api_service.auth.auth_service import AuthService
        p1 = AuthService.verify_access_token(AuthService.create_access_token(1, "a", "admin"))
        p2 = AuthService.verify_access_token(AuthService.create_access_token(1, "a", "admin"))
        self.assertNotEqual(p1["jti"], p2["jti"])

    # --- Refresh tokens ---

    def test_refresh_token_structure(self):
        from api_service.auth.auth_service import AuthService
        raw, digest = AuthService.generate_refresh_token()
        self.assertIsInstance(raw, str)
        self.assertEqual(len(digest), 64)   # SHA-256 hex
        self.assertNotEqual(raw, digest)

    def test_hash_refresh_token_deterministic(self):
        from api_service.auth.auth_service import AuthService
        raw, _ = AuthService.generate_refresh_token()
        self.assertEqual(
            AuthService.hash_refresh_token(raw),
            AuthService.hash_refresh_token(raw),
        )

    def test_refresh_tokens_unique(self):
        from api_service.auth.auth_service import AuthService
        r1, _ = AuthService.generate_refresh_token()
        r2, _ = AuthService.generate_refresh_token()
        self.assertNotEqual(r1, r2)


# ---------------------------------------------------------------------------
# Middleware — enforce_authentication
# ---------------------------------------------------------------------------

class TestMiddleware(unittest.TestCase):
    """
    Test enforce_authentication by calling it directly inside a Flask
    request context.  DatabaseManager is replaced with a configurable stub.
    """

    def setUp(self):
        from api_service.auth.secret_key import invalidate_cache
        invalidate_cache()
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        os.environ['SUGGESTARR_SECRET_KEY'] = TEST_SECRET
        os.environ.pop('SUGGESTARR_AUTH_DISABLED', None)
        os.environ['AUTH_MODE'] = 'enabled'
        os.environ.pop('AUTH_TRUSTED_CIDRS', None)
        os.environ.pop('AUTH_BYPASS_USERNAME', None)

    def tearDown(self):
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        os.environ.pop('SUGGESTARR_AUTH_DISABLED', None)
        os.environ.pop('AUTH_MODE', None)
        os.environ.pop('AUTH_TRUSTED_CIDRS', None)
        os.environ.pop('AUTH_BYPASS_USERNAME', None)

    def _call_middleware(self, path, headers=None, user_count=1, remote_addr='127.0.0.1', include_user=False):
        """
        Run enforce_authentication for a synthetic request and return its result.
        Returns None if the middleware allows the request, or a (response, code) tuple.
        """
        from flask import Flask, g
        from api_service.auth.middleware import enforce_authentication, invalidate_setup_cache

        app = Flask(__name__)
        stub_db = MagicMock()
        stub_db.return_value.get_auth_user_count.return_value = user_count

        invalidate_setup_cache()

        with patch('api_service.auth.middleware.DatabaseManager', stub_db):
            with app.test_request_context(path, headers=headers or {}, environ_base={"REMOTE_ADDR": remote_addr}):
                result = enforce_authentication()
                if include_user:
                    return result, getattr(g, 'current_user', None)
                return result

    # --- Non-API paths always pass ---

    def test_frontend_root_always_passes(self):
        self.assertIsNone(self._call_middleware('/'))

    def test_frontend_asset_always_passes(self):
        self.assertIsNone(self._call_middleware('/assets/main.js'))

    # --- Explicit public routes ---

    def test_health_live_is_public(self):
        self.assertIsNone(self._call_middleware('/api/health/live'))

    def test_auth_login_is_public(self):
        self.assertIsNone(self._call_middleware('/api/auth/login'))

    def test_auth_refresh_is_public(self):
        self.assertIsNone(self._call_middleware('/api/auth/refresh'))

    def test_auth_setup_is_public(self):
        self.assertIsNone(self._call_middleware('/api/auth/setup'))

    def test_auth_status_is_public(self):
        self.assertIsNone(self._call_middleware('/api/auth/status'))

    # --- Setup mode (no users) opens everything ---

    def test_setup_mode_opens_protected_routes(self):
        result = self._call_middleware('/api/config/fetch', user_count=0)
        self.assertIsNone(result)

    # --- Protected routes require a Bearer token ---

    def test_no_token_returns_401(self):
        result = self._call_middleware('/api/config/fetch', user_count=1)
        self.assertIsNotNone(result)
        _resp, code = result
        self.assertEqual(code, 401)

    def test_invalid_token_returns_401(self):
        result = self._call_middleware(
            '/api/config/fetch',
            headers={"Authorization": "Bearer garbage"},
            user_count=1,
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)

    def test_expired_token_returns_401(self):
        result = self._call_middleware(
            '/api/config/fetch',
            headers={"Authorization": f"Bearer {_make_expired_token()}"},
            user_count=1,
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)

    def test_valid_token_passes(self):
        token = _make_valid_token()
        result = self._call_middleware(
            '/api/config/fetch',
            headers={"Authorization": f"Bearer {token}"},
            user_count=1,
        )
        self.assertIsNone(result)

    def test_wrong_scheme_returns_401(self):
        result = self._call_middleware(
            '/api/config/fetch',
            headers={"Authorization": "Basic dXNlcjpwYXNz"},
            user_count=1,
        )
        _, code = result
        self.assertEqual(code, 401)

    # --- DISABLE_AUTH escape hatch ---

    def test_disable_auth_bypasses_protected_routes(self):
        os.environ['SUGGESTARR_AUTH_DISABLED'] = 'true'
        result, current_user = self._call_middleware('/api/config/fetch', user_count=1, include_user=True)
        self.assertIsNone(result)
        self.assertIsNotNone(current_user)

    def test_disable_auth_false_still_enforces(self):
        os.environ['SUGGESTARR_AUTH_DISABLED'] = 'false'
        result = self._call_middleware('/api/config/fetch', user_count=1)
        _, code = result
        self.assertEqual(code, 401)

    def test_local_bypass_trusted_ip_skips_jwt_and_sets_user(self):
        os.environ['AUTH_MODE'] = 'local_bypass'
        result, current_user = self._call_middleware(
            '/api/config/fetch',
            user_count=1,
            remote_addr='192.168.1.50',
            include_user=True,
        )
        self.assertIsNone(result)
        self.assertIsNotNone(current_user)
        self.assertIn('id', current_user)

    def test_local_bypass_remote_ip_still_requires_jwt(self):
        os.environ['AUTH_MODE'] = 'local_bypass'
        result = self._call_middleware(
            '/api/config/fetch',
            user_count=1,
            remote_addr='8.8.8.8',
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)

    def test_disabled_mode_always_sets_current_user(self):
        os.environ['AUTH_MODE'] = 'disabled'
        result, current_user = self._call_middleware(
            '/api/config/fetch',
            user_count=1,
            remote_addr='8.8.8.8',
            include_user=True,
        )
        self.assertIsNone(result)
        self.assertIsNotNone(current_user)
        self.assertIn('id', current_user)

    # --- Error response must not leak internals ---

    def test_401_body_has_no_debug_info(self):
        result = self._call_middleware('/api/config/fetch', user_count=1)
        resp, _ = result
        data = resp.get_json()
        body = str(data).lower()
        self.assertIn("error", body)
        self.assertNotIn("traceback", body)
        self.assertNotIn("exception", body)
        self.assertNotIn("token", body)


# ---------------------------------------------------------------------------
# Middleware — trusted-header (reverse proxy / SSO) mode
# ---------------------------------------------------------------------------

class TestTrustedHeaderAuth(unittest.TestCase):
    """
    Test AUTH_MODE=trusted_header, where a reverse proxy has already
    authenticated the user and passes the username in a request header.

    The security-critical property is that the header is only believed when
    the request comes from a trusted address: otherwise anyone able to reach
    the app directly could choose an identity by setting a header.
    """

    def setUp(self):
        from api_service.auth.secret_key import invalidate_cache
        invalidate_cache()
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        os.environ['SUGGESTARR_SECRET_KEY'] = TEST_SECRET
        os.environ.pop('SUGGESTARR_AUTH_DISABLED', None)
        os.environ['AUTH_MODE'] = 'trusted_header'
        os.environ['AUTH_TRUSTED_CIDRS'] = '10.0.20.0/24'
        os.environ.pop('AUTH_TRUSTED_HEADER', None)
        os.environ.pop('AUTH_TRUSTED_HEADER_AUTO_CREATE', None)

    def tearDown(self):
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        for key in ('SUGGESTARR_AUTH_DISABLED', 'AUTH_MODE', 'AUTH_TRUSTED_CIDRS',
                    'AUTH_TRUSTED_HEADER', 'AUTH_TRUSTED_HEADER_AUTO_CREATE'):
            os.environ.pop(key, None)

    def _call(self, headers=None, remote_addr='10.0.20.11', existing_user=None,
              path='/api/config/fetch', proxy_orig_addr=None):
        """
        Run enforce_authentication against a stubbed database.

        Args:
            headers:         Request headers to send.
            remote_addr:     Client address the middleware sees — i.e. what
                             ProxyFix has already put there.
            existing_user:   Record returned by get_auth_user_by_username, or
                             None to simulate an unknown username.
            path:            Request path.
            proxy_orig_addr: When set, reproduce ProxyFix's environ key
                             'werkzeug.proxy_fix.orig' with this as the REAL
                             peer.  Needed to test that trust is decided on
                             the peer and not on X-Forwarded-For.

        Returns:
            tuple: (middleware result, g.current_user or None, stub db instance)
        """
        from flask import Flask, g
        from api_service.auth.middleware import enforce_authentication, invalidate_setup_cache

        app = Flask(__name__)
        stub_db = MagicMock()
        db_instance = stub_db.return_value
        db_instance.get_auth_user_count.return_value = 1

        created = {}

        def fake_get_by_username(username):
            if existing_user is not None:
                return existing_user
            return created.get(username)

        def fake_create(username, password_hash, role='user'):
            created[username] = {
                "id": 42, "username": username, "password_hash": password_hash,
                "role": role, "is_active": True,
            }
            return 42

        def fake_get_by_id(user_id):
            source = existing_user if existing_user is not None else next(iter(created.values()), None)
            if source is None:
                return None
            record = dict(source)
            record.setdefault("can_manage_ai", 0)
            record.setdefault("visible_tabs", "requests,jobs,profile")
            return record

        db_instance.get_auth_user_by_username.side_effect = fake_get_by_username
        db_instance.create_auth_user.side_effect = fake_create
        db_instance.get_auth_user_by_id.side_effect = fake_get_by_id

        umgebung = {"REMOTE_ADDR": remote_addr}
        if proxy_orig_addr is not None:
            # Exactly what werkzeug's ProxyFix leaves behind: remote_addr
            # rewritten from the header, the untouched original stashed away.
            umgebung["werkzeug.proxy_fix.orig"] = {"REMOTE_ADDR": proxy_orig_addr}

        invalidate_setup_cache()
        with patch('api_service.auth.middleware.DatabaseManager', stub_db):
            with app.test_request_context(path, headers=headers or {},
                                          environ_base=umgebung):
                result = enforce_authentication()
                return result, getattr(g, 'current_user', None), db_instance

    # --- The security boundary ---

    def test_default_cidrs_do_not_let_any_lan_host_pick_an_identity(self):
        """With the whole-private-network defaults, only loopback is trusted."""
        server_default = '127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128,fc00::/7'
        settings_page_default = '127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16'
        admin = {"id": 1, "username": "admin", "role": "admin", "is_active": True}
        for cidrs in (server_default, settings_page_default):
            os.environ['AUTH_TRUSTED_CIDRS'] = cidrs
            result, current_user, _ = self._call(
                headers={'X-Forwarded-User': 'admin'}, remote_addr='192.168.1.50', existing_user=admin,
            )
            self.assertEqual(result[1], 401)
            self.assertIsNone(current_user)

            result, current_user, _ = self._call(
                headers={'X-Forwarded-User': 'admin'}, remote_addr='127.0.0.1', existing_user=admin,
            )
            self.assertIsNone(result)
            self.assertEqual(current_user['username'], 'admin')

    def test_default_cidrs_still_allow_local_bypass_on_the_lan(self):
        """The fallback only narrows trusted_header; local_bypass keeps its defaults."""
        from api_service.auth.middleware import _local_bypass_allowed
        from flask import Flask
        os.environ.pop('AUTH_TRUSTED_CIDRS', None)
        with patch('api_service.auth.middleware.load_env_vars', return_value={}):
            with Flask(__name__).test_request_context('/', environ_base={"REMOTE_ADDR": '192.168.1.50'}):
                self.assertTrue(_local_bypass_allowed())

    def test_header_from_untrusted_ip_is_rejected(self):
        """A header from outside the trusted CIDRs must never be believed."""
        result, current_user, _ = self._call(
            headers={'X-Forwarded-User': 'mallory'}, remote_addr='8.8.8.8'
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)
        self.assertIsNone(current_user)

    def test_spoofed_x_forwarded_for_is_rejected(self):
        """
        The decisive one: X-Forwarded-For must not buy trust.

        app.py wraps the app in ProxyFix(x_for=1), which REPLACES remote_addr
        with the client-supplied header and stashes the real one under
        'werkzeug.proxy_fix.orig'.  This test reproduces that exact state:
        remote_addr already shows the trusted proxy (as ProxyFix would leave
        it), while the true peer is an unrelated host.

        WITHOUT reproducing ProxyFix the test would be worthless — a plain
        request context leaves remote_addr untouched, so a check against it
        would pass and the test would go green either way.
        """
        result, current_user, _ = self._call(
            headers={'X-Forwarded-User': 'achim'},
            remote_addr='10.0.20.11',
            proxy_orig_addr='10.0.10.10',
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)
        self.assertIsNone(current_user)

    def test_real_proxy_behind_proxyfix_is_accepted(self):
        """The counterpart: a genuine proxy hop must still work."""
        existing = {"id": 7, "username": "bob", "password_hash": "x",
                    "role": "user", "is_active": True}
        result, current_user, _ = self._call(
            headers={'X-Forwarded-User': 'bob'},
            remote_addr='203.0.113.9',       # what ProxyFix derived
            proxy_orig_addr='10.0.20.11',    # the actual peer: the proxy
            existing_user=existing,
        )
        self.assertIsNone(result)
        self.assertEqual(current_user['username'], 'bob')

    def test_missing_header_is_rejected(self):
        """Trusted IP alone is not an identity — without a header: 401."""
        result, current_user, _ = self._call(headers={})
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)
        self.assertIsNone(current_user)

    def test_provisioned_account_is_never_admin(self):
        """Auto-provisioned accounts get role='user', never 'admin'."""
        _, current_user, db_instance = self._call(headers={'X-Forwarded-User': 'alice'})
        self.assertIsNotNone(current_user)
        self.assertEqual(current_user['role'], 'user')
        _, kwargs = db_instance.create_auth_user.call_args
        self.assertEqual(kwargs.get('role', 'user'), 'user')

    # --- Normal operation ---

    def test_known_user_is_authenticated(self):
        existing = {"id": 7, "username": "bob", "password_hash": "x",
                    "role": "user", "is_active": True}
        result, current_user, db_instance = self._call(
            headers={'X-Forwarded-User': 'bob'}, existing_user=existing
        )
        self.assertIsNone(result)
        self.assertEqual(current_user['username'], 'bob')
        db_instance.create_auth_user.assert_not_called()

    def test_unknown_user_is_provisioned(self):
        result, current_user, db_instance = self._call(
            headers={'X-Forwarded-User': 'carol'}
        )
        self.assertIsNone(result)
        self.assertEqual(current_user['username'], 'carol')
        db_instance.create_auth_user.assert_called_once()

    def test_auto_create_disabled_rejects_unknown_user(self):
        os.environ['AUTH_TRUSTED_HEADER_AUTO_CREATE'] = 'false'
        result, current_user, db_instance = self._call(
            headers={'X-Forwarded-User': 'dave'}
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)
        self.assertIsNone(current_user)
        db_instance.create_auth_user.assert_not_called()

    def test_deactivated_account_is_rejected(self):
        existing = {"id": 9, "username": "eve", "password_hash": "x",
                    "role": "user", "is_active": False}
        result, current_user, _ = self._call(
            headers={'X-Forwarded-User': 'eve'}, existing_user=existing
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)
        self.assertIsNone(current_user)

    def test_admin_keeps_role_and_tabs(self):
        """An existing admin must not be downgraded by this path."""
        existing = {"id": 1, "username": "root", "password_hash": "x",
                    "role": "admin", "is_active": True, "can_manage_ai": 1,
                    "visible_tabs": "requests,services,advanced"}
        result, current_user, _ = self._call(
            headers={'X-Forwarded-User': 'root'}, existing_user=existing
        )
        self.assertIsNone(result)
        self.assertEqual(current_user['role'], 'admin')
        self.assertEqual(current_user['visible_tabs'], 'requests,services,advanced')

    def test_custom_header_name_is_honoured(self):
        os.environ['AUTH_TRUSTED_HEADER'] = 'Remote-User'
        result, current_user, _ = self._call(headers={'Remote-User': 'frank'})
        self.assertIsNone(result)
        self.assertEqual(current_user['username'], 'frank')

    def test_default_header_ignored_when_custom_configured(self):
        os.environ['AUTH_TRUSTED_HEADER'] = 'Remote-User'
        result, current_user, _ = self._call(headers={'X-Forwarded-User': 'grace'})
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)
        self.assertIsNone(current_user)

    def test_overlong_username_is_rejected(self):
        result, current_user, _ = self._call(
            headers={'X-Forwarded-User': 'h' * 65}
        )
        self.assertIsNotNone(result)
        _, code = result
        self.assertEqual(code, 401)
        self.assertIsNone(current_user)

    def test_public_route_still_public(self):
        result, _, _ = self._call(headers={}, path='/api/health/live')
        self.assertIsNone(result)


# ---------------------------------------------------------------------------
# require_role decorator
# ---------------------------------------------------------------------------

class TestRequireRole(unittest.TestCase):
    """Test the require_role decorator in isolation via a minimal Flask app."""

    def _app_with_route(self, route_roles, current_user):
        from flask import Flask, g
        from api_service.auth.middleware import require_role

        app = Flask(__name__)

        @app.route('/test')
        @require_role(*route_roles)
        def protected():
            return "ok", 200

        @app.before_request
        def set_user():
            g.current_user = current_user

        return app

    def test_matching_role_allowed(self):
        app = self._app_with_route(["admin"], {"id": "1", "username": "a", "role": "admin"})
        resp = app.test_client().get('/test')
        self.assertEqual(resp.status_code, 200)

    def test_wrong_role_returns_403(self):
        app = self._app_with_route(["admin"], {"id": "2", "username": "b", "role": "user"})
        resp = app.test_client().get('/test')
        self.assertEqual(resp.status_code, 403)
        self.assertIn("error", resp.get_json())

    def test_no_current_user_returns_401(self):
        from flask import Flask
        from api_service.auth.middleware import require_role

        app = Flask(__name__)

        @app.route('/test')
        @require_role("admin")
        def protected():
            return "ok", 200

        # No before_request sets g.current_user
        resp = app.test_client().get('/test')
        self.assertEqual(resp.status_code, 401)

    def test_multiple_roles_any_match(self):
        app = self._app_with_route(
            ["admin", "user"],
            {"id": "3", "username": "c", "role": "user"},
        )
        resp = app.test_client().get('/test')
        self.assertEqual(resp.status_code, 200)


# ---------------------------------------------------------------------------
# Auth blueprint — endpoint-level tests
# ---------------------------------------------------------------------------

class _AuthBlueprintBase(unittest.TestCase):
    """
    Base for blueprint tests.

    Creates a minimal Flask app with the auth blueprint registered and
    DatabaseManager replaced by an in-memory dict store.
    """

    def setUp(self):
        from api_service.auth.secret_key import invalidate_cache
        invalidate_cache()
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        os.environ['SUGGESTARR_SECRET_KEY'] = TEST_SECRET
        os.environ['AUTH_MODE'] = 'enabled'
        os.environ['SUGGESTARR_AUTH_DISABLED'] = 'true'   # bypass middleware for blueprint tests

        # In-memory stores
        self._users: dict = {}     # username → row dict
        self._user_id_seq = iter(range(1, 10000))
        self._refresh_tokens: dict = {}   # hash → row dict

        self._build_fake_db()
        self._setup_app()

    def tearDown(self):
        os.environ.pop('SUGGESTARR_AUTH_DISABLED', None)
        os.environ.pop('AUTH_MODE', None)
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        from api_service.auth.secret_key import invalidate_cache
        invalidate_cache()
        for p in self._patches:
            p.stop()

    def _build_fake_db(self):
        """Create a FakeDB class closed over this test's in-memory dicts."""
        users = self._users
        uid_seq = self._user_id_seq
        tokens = self._refresh_tokens

        class FakeDB:
            def __init__(self_inner):
                pass

            def get_auth_user_count(self_inner):
                return len(users)

            def create_auth_user(self_inner, username, password_hash, role='user'):
                if username in users:
                    raise Exception("UNIQUE constraint failed: auth_users.username")
                uid = next(uid_seq)
                users[username] = {
                    "id": uid, "username": username,
                    "password_hash": password_hash, "role": role,
                    "is_active": True, "last_login": None,
                }
                return uid

            def get_auth_user_by_username(self_inner, username):
                return users.get(username)

            def get_auth_user_by_id(self_inner, user_id):
                for u in users.values():
                    if u["id"] == user_id:
                        return u
                return None

            def update_auth_user(self_inner, user_id, updates):
                for u in users.values():
                    if u["id"] == user_id:
                        u.update(updates)
                        return True
                return False

            def update_last_login(self_inner, user_id):
                for u in users.values():
                    if u["id"] == user_id:
                        u["last_login"] = datetime.now(timezone.utc).isoformat()

            def store_refresh_token(self_inner, user_id, token_hash, expires_at):
                tokens[token_hash] = {
                    "id": len(tokens) + 1,
                    "user_id": user_id,
                    "expires_at": expires_at,
                    "revoked": False,
                }

            def get_refresh_token(self_inner, token_hash):
                row = tokens.get(token_hash)
                if row is None or row["revoked"]:
                    return None
                return {"id": row["id"], "user_id": row["user_id"], "expires_at": row["expires_at"]}

            def revoke_refresh_token(self_inner, token_hash):
                if token_hash in tokens:
                    tokens[token_hash]["revoked"] = True

        self.FakeDB = FakeDB

    def _setup_app(self):
        from flask import Flask, jsonify
        from api_service.blueprints.auth.routes import auth_bp
        from api_service.auth.middleware import enforce_authentication
        from api_service.auth.limiter import limiter

        app = Flask(__name__)
        app.config['TESTING'] = True

        # Patch DatabaseManager in every module that imports it
        self._patches = [
            patch('api_service.blueprints.auth.routes.DatabaseManager', self.FakeDB),
            patch('api_service.auth.middleware.DatabaseManager', self.FakeDB),
            patch('api_service.blueprints.auth.routes.load_env_vars',
                  return_value={'SETUP_COMPLETED': False}),
            patch.object(limiter, 'enabled', False),
        ]
        for p in self._patches:
            p.start()

        app.before_request(enforce_authentication)
        app.register_blueprint(auth_bp, url_prefix='/api/auth')

        @app.errorhandler(429)
        def handle_429(exc):
            return jsonify({"error": "Too many requests"}), 429

        self.app = app
        self.client = app.test_client()

    # --- Helpers ---

    def _create_user(self, username="alice", password="StrongPass1!", role="admin"):
        from api_service.auth.auth_service import AuthService
        db = self.FakeDB()
        pw_hash = AuthService.hash_password(password)
        return db.create_auth_user(username, pw_hash, role)

    def _login(self, username="alice", password="StrongPass1!"):
        return self.client.post('/api/auth/login',
                                json={"username": username, "password": password})


class TestAuthSetupEndpoint(_AuthBlueprintBase):

    def test_setup_creates_first_admin(self):
        resp = self.client.post('/api/auth/setup',
                                json={"username": "admin", "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 201)

    def test_concurrent_setups_create_one_admin(self):
        """Two setup requests at once (requests now run in parallel) must not create two admins."""
        import threading
        from api_service.auth.auth_service import AuthService

        real_hash = AuthService.hash_password
        both_hashing = threading.Barrier(2)

        def slow_hash(password):
            both_hashing.wait(5)  # both requests are past the first count check
            return real_hash(password)

        statuses = []

        def post(name):
            client = self.app.test_client()
            statuses.append(client.post('/api/auth/setup',
                                        json={"username": name, "password": "StrongPass1!"}).status_code)

        with patch.object(AuthService, 'hash_password', side_effect=slow_hash):
            threads = [threading.Thread(target=post, args=(n,)) for n in ('admin1', 'admin2')]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)

        self.assertEqual(sorted(statuses), [201, 403])
        self.assertEqual(self.FakeDB().get_auth_user_count(), 1)

    def test_setup_blocked_after_first_user(self):
        self._create_user()
        resp = self.client.post('/api/auth/setup',
                                json={"username": "hacker", "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 403)

    def test_setup_requires_both_fields(self):
        resp = self.client.post('/api/auth/setup', json={})
        self.assertEqual(resp.status_code, 400)

    def test_setup_enforces_min_password_length(self):
        from api_service.auth.auth_service import MIN_PASSWORD_LENGTH
        resp = self.client.post('/api/auth/setup',
                                json={"username": "admin",
                                      "password": "x" * (MIN_PASSWORD_LENGTH - 1)})
        self.assertEqual(resp.status_code, 400)

    def test_setup_and_registration_refuse_a_password_bcrypt_cannot_hash(self):
        for path in ('/api/auth/setup', '/api/auth/register'):
            resp = self.client.post(path, json={"username": "admin", "password": "x" * 73})
            self.assertIn(resp.status_code, (400, 403), path)

    def test_setup_enforces_max_username_length(self):
        resp = self.client.post('/api/auth/setup',
                                json={"username": "a" * 65,
                                      "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 400)


class TestAuthLoginEndpoint(_AuthBlueprintBase):

    def test_valid_login_returns_token(self):
        self._create_user("alice", "StrongPass1!")
        resp = self._login("alice", "StrongPass1!")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("access_token", data)
        self.assertIn("role", data)
        self.assertIn("username", data)

    def test_valid_login_sets_refresh_cookie(self):
        self._create_user("alice", "StrongPass1!")
        resp = self._login("alice", "StrongPass1!")
        self.assertIn("suggestarr_refresh", resp.headers.get("Set-Cookie", ""))

    def test_wrong_password_returns_401(self):
        self._create_user("alice", "StrongPass1!")
        resp = self._login("alice", "WrongPassword!")
        self.assertEqual(resp.status_code, 401)

    def test_nonexistent_user_returns_401(self):
        resp = self._login("nobody", "StrongPass1!")
        self.assertEqual(resp.status_code, 401)

    def test_missing_fields_returns_400(self):
        resp = self.client.post('/api/auth/login', json={})
        self.assertEqual(resp.status_code, 400)

    def test_verify_password_called_for_missing_user(self):
        """Timing safety: verify_password must be called even when username is absent."""
        from api_service.auth.auth_service import AuthService
        calls = []
        original = AuthService.verify_password.__func__ if hasattr(AuthService.verify_password, '__func__') else AuthService.verify_password

        with patch.object(AuthService, 'verify_password',
                          staticmethod(lambda pw, h: calls.append(1) or False)):
            self._login("no_such_user", "AnyPassword!")

        self.assertGreaterEqual(len(calls), 1,
            "verify_password must always be called to prevent timing-based username enumeration")

    def test_error_response_does_not_leak_hash(self):
        self._create_user("alice", "StrongPass1!")
        resp = self._login("alice", "WrongPassword!")
        body = str(resp.get_json()).lower()
        self.assertNotIn("hash", body)
        self.assertNotIn("bcrypt", body)
        self.assertNotIn("password", body)


class TestAuthRefreshEndpoint(_AuthBlueprintBase):

    def test_refresh_with_valid_cookie_returns_new_token(self):
        self._create_user("alice", "StrongPass1!")
        login_resp = self._login("alice", "StrongPass1!")
        self.assertEqual(login_resp.status_code, 200)

        refresh_resp = self.client.post('/api/auth/refresh')
        self.assertEqual(refresh_resp.status_code, 200)
        data = refresh_resp.get_json()
        self.assertIn("access_token", data)

    def test_refresh_without_cookie_returns_401(self):
        resp = self.client.post('/api/auth/refresh')
        self.assertEqual(resp.status_code, 401)

    def test_refresh_with_expired_token_returns_401(self):
        self._create_user("alice", "StrongPass1!")
        from api_service.auth.auth_service import AuthService
        raw = "test-raw-token-for-expiry"
        token_hash = AuthService.hash_refresh_token(raw)
        past = datetime.now(tz=timezone.utc) - timedelta(days=1)
        self.FakeDB().store_refresh_token(1, token_hash, past)

        self.client.set_cookie('suggestarr_refresh', raw, path='/api/auth/refresh')
        resp = self.client.post('/api/auth/refresh')
        self.assertEqual(resp.status_code, 401)


class TestAuthLogoutEndpoint(_AuthBlueprintBase):

    def test_logout_returns_200(self):
        self._create_user("alice", "StrongPass1!")
        self._login("alice", "StrongPass1!")
        resp = self.client.post('/api/auth/logout')
        self.assertEqual(resp.status_code, 200)

    def test_logout_clears_cookie(self):
        self._create_user("alice", "StrongPass1!")
        self._login("alice", "StrongPass1!")
        resp = self.client.post('/api/auth/logout')
        # Cookie should be cleared (expired)
        self.assertIn("suggestarr_refresh", resp.headers.get("Set-Cookie", ""))

    def test_refresh_after_logout_returns_401(self):
        self._create_user("alice", "StrongPass1!")
        self._login("alice", "StrongPass1!")
        self.client.post('/api/auth/logout')
        resp = self.client.post('/api/auth/refresh')
        self.assertEqual(resp.status_code, 401)

    def test_revoke_under_cookie_path_revokes_token_server_side(self):
        """The SPA logs out at /api/auth/refresh/revoke: the browser sends the cookie there."""
        self._create_user("alice", "StrongPass1!")
        self._login("alice", "StrongPass1!")
        self.assertEqual(len(self._refresh_tokens), 1)
        raw = self.client.get_cookie('suggestarr_refresh', path='/api/auth/refresh').value
        resp = self.client.post('/api/auth/refresh/revoke')
        self.assertEqual(resp.status_code, 200)
        from api_service.auth.auth_service import AuthService
        row = self._refresh_tokens[AuthService.hash_refresh_token(raw)]
        self.assertTrue(row["revoked"])
        # A copy of the cookie kept elsewhere no longer works either.
        self.client.set_cookie('suggestarr_refresh', raw, path='/api/auth/refresh')
        self.assertEqual(self.client.post('/api/auth/refresh').status_code, 401)

    def test_logout_without_cookie_is_safe(self):
        """Calling logout with no cookie must not crash."""
        resp = self.client.post('/api/auth/logout')
        self.assertEqual(resp.status_code, 200)


class TestAuthMeEndpoint(_AuthBlueprintBase):

    def test_me_returns_current_user(self):
        self._create_user("alice", "StrongPass1!", role="admin")
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        # Disable DISABLE_AUTH so middleware runs properly
        os.environ.pop('SUGGESTARR_AUTH_DISABLED', None)

        token = _make_valid_token(user_id=1, username="alice", role="admin")
        resp = self.client.get('/api/auth/me',
                               headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["username"], "alice")
        self.assertEqual(data["role"], "admin")

    def test_me_without_token_returns_401(self):
        self._create_user("alice", "StrongPass1!")
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        os.environ.pop('SUGGESTARR_AUTH_DISABLED', None)

        resp = self.client.get('/api/auth/me')
        self.assertEqual(resp.status_code, 401)


class TestAuthStatusEndpoint(_AuthBlueprintBase):

    def test_status_no_users(self):
        resp = self.client.get('/api/auth/status')
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertFalse(data["auth_setup_complete"])

    def test_status_after_user_created(self):
        self._create_user()
        resp = self.client.get('/api/auth/status')
        data = resp.get_json()
        self.assertTrue(data["auth_setup_complete"])


# ===========================================================================
# Extended base: FakeDB with extra methods for /me PATCH and /register
# ===========================================================================

class _ExtendedAuthBlueprintBase(_AuthBlueprintBase):
    """
    Like _AuthBlueprintBase but the FakeDB also implements
    update_auth_user_profile — required for testing PATCH /api/auth/me.
    """

    def _build_fake_db(self):
        super()._build_fake_db()          # Builds self.FakeDB via the parent
        users = self._users               # Capture closure for the extension
        ParentFakeDB = self.FakeDB

        class ExtendedFakeDB(ParentFakeDB):

            def update_auth_user_profile(self_inner, user_id, updates):
                # Find the target by id.
                target = None
                old_username = None
                for uname, u in list(users.items()):
                    if u["id"] == user_id:
                        target = u
                        old_username = uname
                        break
                if target is None:
                    return False

                new_username = updates.get('username')
                if new_username and new_username != old_username:
                    if new_username in users:
                        raise Exception("UNIQUE constraint failed: auth_users.username")
                    target['username'] = new_username
                    users[new_username] = users.pop(old_username)

                if 'password_hash' in updates:
                    target['password_hash'] = updates['password_hash']

                return True

            def revoke_user_refresh_tokens(self_inner, user_id):
                for row in tokens.values():
                    if row["user_id"] == user_id:
                        row["revoked"] = True

        tokens = self._refresh_tokens
        self.FakeDB = ExtendedFakeDB


# ---------------------------------------------------------------------------
# Login with disabled account
# ---------------------------------------------------------------------------

class TestAuthLoginDisabledAccount(_AuthBlueprintBase):

    def test_disabled_account_returns_403(self):
        """A user whose is_active is False must receive 403, not 200 or 401."""
        from api_service.auth.auth_service import AuthService
        db = self.FakeDB()
        pw_hash = AuthService.hash_password("StrongPass1!")
        db.create_auth_user("disabled_user", pw_hash, role="user")
        # Manually flip the is_active flag in the in-memory store.
        self._users["disabled_user"]["is_active"] = False

        resp = self.client.post('/api/auth/login',
                                json={"username": "disabled_user",
                                      "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertIn("error", data)

    def test_active_account_still_returns_200(self):
        """Sanity-check: active account continues to work alongside a disabled one."""
        self._create_user("active_user", "StrongPass1!", role="user")
        resp = self._login("active_user", "StrongPass1!")
        self.assertEqual(resp.status_code, 200)


# ---------------------------------------------------------------------------
# last_login tracked after successful login
# ---------------------------------------------------------------------------

class TestAuthLastLoginTracking(_AuthBlueprintBase):

    def test_last_login_updated_after_successful_login(self):
        """
        After a successful login the in-memory FakeDB must show a non-None
        last_login value for that user.
        """
        self._create_user("alice", "StrongPass1!")
        # Verify it starts out as None.
        self.assertIsNone(self._users["alice"]["last_login"])

        resp = self._login("alice", "StrongPass1!")
        self.assertEqual(resp.status_code, 200)

        # FakeDB.update_last_login stores the ISO string; must be non-None.
        self.assertIsNotNone(self._users["alice"]["last_login"])

    def test_last_login_not_updated_on_wrong_password(self):
        """A failed login must NOT update last_login."""
        self._create_user("alice", "StrongPass1!")
        self._login("alice", "WrongPassword!")
        self.assertIsNone(self._users["alice"]["last_login"])

    def test_login_returns_username_and_role_in_body(self):
        """Response body must include username and role fields."""
        self._create_user("alice", "StrongPass1!", role="admin")
        resp = self._login("alice", "StrongPass1!")
        data = resp.get_json()
        self.assertEqual(data["username"], "alice")
        self.assertEqual(data["role"], "admin")

    def test_access_token_is_valid_jwt(self):
        """The returned access_token must decode with the test secret."""
        from api_service.auth.auth_service import AuthService
        self._create_user("alice", "StrongPass1!")
        resp = self._login("alice", "StrongPass1!")
        token = resp.get_json()["access_token"]
        payload = AuthService.verify_access_token(token)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["username"], "alice")


# ---------------------------------------------------------------------------
# /register endpoint
# ---------------------------------------------------------------------------

class TestAuthRegisterEndpoint(_AuthBlueprintBase):
    """
    /api/auth/register is gated by ALLOW_REGISTRATION config flag.
    Uses patch to control the flag for each test.
    """

    def _with_registration(self, enabled: bool):
        """Context manager that patches ConfigService.get_runtime_config."""
        from unittest.mock import patch as _patch
        return _patch(
            'api_service.blueprints.auth.routes.ConfigService.get_runtime_config',
            return_value={'ALLOW_REGISTRATION': enabled},
        )

    def test_register_disabled_by_default_returns_403(self):
        with self._with_registration(False):
            resp = self.client.post('/api/auth/register',
                                    json={"username": "newbie",
                                          "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 403)
        self.assertIn("error", resp.get_json())

    def test_register_enabled_creates_user(self):
        with self._with_registration(True):
            resp = self.client.post('/api/auth/register',
                                    json={"username": "newbie",
                                          "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 201)
        self.assertIn("message", resp.get_json())

    def test_register_applies_default_pages(self):
        from unittest.mock import patch as _patch
        config = {'ALLOW_REGISTRATION': True, 'REGISTRATION_DEFAULT_TABS': 'requests,ai_search'}
        with _patch('api_service.blueprints.auth.routes.ConfigService.get_runtime_config', return_value=config):
            resp = self.client.post('/api/auth/register',
                                    json={"username": "newbie", "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 201)
        self.assertEqual(self._users["newbie"]["visible_tabs"], "ai_search,profile,requests")

    def test_register_ignores_invalid_default_pages(self):
        from unittest.mock import patch as _patch
        config = {'ALLOW_REGISTRATION': True, 'REGISTRATION_DEFAULT_TABS': 'settings'}
        with _patch('api_service.blueprints.auth.routes.ConfigService.get_runtime_config', return_value=config):
            resp = self.client.post('/api/auth/register',
                                    json={"username": "newbie", "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 201)
        self.assertNotIn("visible_tabs", self._users["newbie"])

    def test_register_duplicate_username_returns_409(self):
        self._create_user("existing", "StrongPass1!")
        with self._with_registration(True):
            resp = self.client.post('/api/auth/register',
                                    json={"username": "existing",
                                          "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 409)

    def test_register_short_password_returns_400(self):
        from api_service.auth.auth_service import MIN_PASSWORD_LENGTH
        with self._with_registration(True):
            resp = self.client.post('/api/auth/register',
                                    json={"username": "newbie",
                                          "password": "x" * (MIN_PASSWORD_LENGTH - 1)})
        self.assertEqual(resp.status_code, 400)

    def test_register_missing_fields_returns_400(self):
        with self._with_registration(True):
            resp = self.client.post('/api/auth/register', json={})
        self.assertEqual(resp.status_code, 400)

    def test_register_too_long_username_returns_400(self):
        with self._with_registration(True):
            resp = self.client.post('/api/auth/register',
                                    json={"username": "a" * 65,
                                          "password": "StrongPass1!"})
        self.assertEqual(resp.status_code, 400)

    def test_registered_user_role_is_user(self):
        with self._with_registration(True):
            self.client.post('/api/auth/register',
                             json={"username": "viewer",
                                   "password": "StrongPass1!"})
        self.assertEqual(self._users["viewer"]["role"], "user")


# ---------------------------------------------------------------------------
# PATCH /api/auth/me
# ---------------------------------------------------------------------------

class TestAuthMePatchEndpoint(_ExtendedAuthBlueprintBase):
    """
    Tests for the PATCH /api/auth/me endpoint.

    Middleware is enabled (SUGGESTARR_AUTH_DISABLED removed) so that
    g.current_user is populated by the JWT, just like in production.
    """

    def setUp(self):
        super().setUp()
        # Create user with id=1 in the FakeDB (uid_seq starts at 1).
        self._uid = self._create_user("alice", "StrongPass1!", role="admin")
        # Enable real middleware so g.current_user is populated from JWT.
        from api_service.auth.middleware import invalidate_setup_cache
        invalidate_setup_cache()
        os.environ.pop('SUGGESTARR_AUTH_DISABLED', None)

    def tearDown(self):
        super().tearDown()

    def _auth_headers(self, user_id=None, username="alice", role="admin"):
        uid = user_id if user_id is not None else self._uid
        token = _make_valid_token(user_id=uid, username=username, role=role)
        return {"Authorization": f"Bearer {token}"}

    def test_patch_me_update_username(self):
        resp = self.client.patch(
            '/api/auth/me',
            json={"username": "alice_new"},
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("message", data)
        # A fresh access_token must be issued when the username changes.
        self.assertIn("access_token", data)

    def test_patch_me_update_password(self):
        resp = self.client.patch(
            '/api/auth/me',
            json={
                "current_password": "StrongPass1!",
                "new_password": "NewSecurePass2!",
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn("message", data)

    def test_password_change_revokes_old_sessions_and_keeps_this_browser_signed_in(self):
        from api_service.auth.auth_service import AuthService
        db = self.FakeDB()
        far = datetime.now(timezone.utc) + timedelta(days=7)
        db.store_refresh_token(self._uid, AuthService.hash_refresh_token("stolen"), far)
        db.store_refresh_token(999, AuthService.hash_refresh_token("someone-else"), far)

        resp = self.client.patch(
            '/api/auth/me',
            json={"current_password": "StrongPass1!", "new_password": "NewSecurePass2!"},
            headers=self._auth_headers(),
        )

        self.assertEqual(resp.status_code, 200)
        self.assertIsNone(db.get_refresh_token(AuthService.hash_refresh_token("stolen")))
        self.assertIsNotNone(db.get_refresh_token(AuthService.hash_refresh_token("someone-else")))
        cookie = resp.headers.get("Set-Cookie", "")
        self.assertIn("suggestarr_refresh=", cookie)
        self.assertIn("Path=/api/auth/refresh", cookie)
        self.assertEqual(self.client.post('/api/auth/refresh').status_code, 200)

    def test_username_change_alone_keeps_sessions(self):
        from api_service.auth.auth_service import AuthService
        db = self.FakeDB()
        far = datetime.now(timezone.utc) + timedelta(days=7)
        db.store_refresh_token(self._uid, AuthService.hash_refresh_token("other-device"), far)

        resp = self.client.patch('/api/auth/me', json={"username": "alice2"}, headers=self._auth_headers())

        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("Set-Cookie", resp.headers)
        self.assertIsNotNone(db.get_refresh_token(AuthService.hash_refresh_token("other-device")))

    def test_patch_me_wrong_current_password_returns_401(self):
        resp = self.client.patch(
            '/api/auth/me',
            json={
                "current_password": "WrongPassword!",
                "new_password": "NewSecurePass2!",
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 401)

    def test_patch_me_new_password_without_current_returns_400(self):
        resp = self.client.patch(
            '/api/auth/me',
            json={"new_password": "NewSecurePass2!"},
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_me_short_new_password_returns_400(self):
        from api_service.auth.auth_service import MIN_PASSWORD_LENGTH
        resp = self.client.patch(
            '/api/auth/me',
            json={
                "current_password": "StrongPass1!",
                "new_password": "x" * (MIN_PASSWORD_LENGTH - 1),
            },
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_me_no_changes_returns_400(self):
        resp = self.client.patch(
            '/api/auth/me',
            json={},
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_me_duplicate_username_returns_409(self):
        # Create a second user with a different name.
        self._create_user("bob", "StrongPass1!", role="user")
        resp = self.client.patch(
            '/api/auth/me',
            json={"username": "bob"},
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 409)

    def test_patch_me_too_long_username_returns_400(self):
        resp = self.client.patch(
            '/api/auth/me',
            json={"username": "a" * 65},
            headers=self._auth_headers(),
        )
        self.assertEqual(resp.status_code, 400)

    def test_patch_me_without_token_returns_401(self):
        resp = self.client.patch('/api/auth/me', json={"username": "hacker"})
        self.assertEqual(resp.status_code, 401)


if __name__ == '__main__':
    unittest.main()
