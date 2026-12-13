"""Tests for batched TMDb flatrate watch-provider lookups."""
import unittest
from unittest.mock import MagicMock, patch

from flask import Flask, g

from api_service.blueprints.tmdb import routes


class TestWatchProvidersBatchRoute(unittest.TestCase):
    """Tests for POST /api/tmdb/watch-providers/batch and provider helper functions."""

    def setUp(self):
        """Set up Flask test client and mocked configuration/database state."""
        routes.clear_cache()
        app = Flask(__name__)
        app.register_blueprint(routes.tmdb_bp, url_prefix='/api/tmdb')

        @app.before_request
        def _user():
            g.current_user = {'id': '1'}

        self.client = app.test_client()
        self.db = MagicMock()
        self.db.get_integration.return_value = {'api_key': 'secret'}
        self.db.get_user_language.return_value = 'en-US'
        self.patches = [
            patch.object(routes, 'DatabaseManager', return_value=self.db),
            patch.object(routes, 'load_env_vars', return_value={
                'FILTER_REGION_PROVIDER': 'it',
                'FILTER_STREAMING_SERVICES': [{'provider_id': 8, 'provider_name': 'Netflix'}],
            }),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        """Stop patches and clear the module-level TMDb route cache."""
        for item in self.patches:
            item.stop()
        routes.clear_cache()

    def test_extract_flatrate_providers_includes_provider_id(self):
        """Verify _extract_flatrate_providers preserves provider ID, name, and logo."""
        regional = {
            'flatrate': [
                {'provider_id': 8, 'provider_name': 'Netflix', 'logo_path': '/netflix.png'},
            ]
        }
        self.assertEqual(
            routes._extract_flatrate_providers(regional),
            [{'id': 8, 'name': 'Netflix', 'logo_path': '/netflix.png'}],
        )

    def test_configured_provider_ids_deduplicates_and_ignores_invalid_entries(self):
        """Verify _configured_provider_ids normalizes ints, dicts, and skips bad values."""
        env = {
            'FILTER_STREAMING_SERVICES': [
                {'provider_id': '8'},
                8,
                {'provider_id': 'bad'},
                None,
                {'provider_id': 283},
            ]
        }
        self.assertEqual(routes._configured_provider_ids(env), [8, 283])

    def test_validates_items_list_and_max_length(self):
        """Verify 400 is returned when items is not a list or exceeds 50 items."""
        res_not_list = self.client.post('/api/tmdb/watch-providers/batch', json={'items': 'bad'})
        self.assertEqual(res_not_list.status_code, 400)

        oversized = [{'media_type': 'movie', 'tmdb_id': idx + 1} for idx in range(51)]
        res_too_many = self.client.post('/api/tmdb/watch-providers/batch', json={'items': oversized})
        self.assertEqual(res_too_many.status_code, 400)

    def test_returns_empty_gracefully_when_region_or_api_key_missing(self):
        """Verify missing region or TMDb API key returns an empty 200 payload."""
        self.db.get_user_language.return_value = 'en'
        with patch.object(routes, 'load_env_vars', return_value={}):
            res = self.client.post(
                '/api/tmdb/watch-providers/batch',
                json={'items': [{'media_type': 'movie', 'tmdb_id': 27205}]},
            )
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.get_json(), {
            'status': 'success',
            'region': None,
            'configured_provider_ids': [],
            'providers': {},
        })

        self.db.get_integration.return_value = None
        res_no_key = self.client.post(
            '/api/tmdb/watch-providers/batch',
            json={'items': [{'media_type': 'movie', 'tmdb_id': 27205}]},
        )
        self.assertEqual(res_no_key.status_code, 200)
        self.assertEqual(res_no_key.get_json()['providers'], {})

    def test_fetches_deduplicates_caches_and_does_not_cache_failures(self):
        """Verify batch deduplication, caching of successes, and retry of failed/exception items."""
        calls = []
        fail_tv = True

        async def fake_fetch(path, api_key, params=None):
            """Simulate TMDb watch/providers responses including transient failures."""
            calls.append(path)
            if path == '/movie/27205/watch/providers':
                return ({
                    'results': {
                        'IT': {
                            'flatrate': [
                                {'provider_id': 8, 'provider_name': 'Netflix', 'logo_path': '/n.png'},
                                {'provider_id': 283, 'provider_name': 'Crunchyroll', 'logo_path': '/c.png'},
                            ],
                            'rent': [{'provider_id': 2, 'provider_name': 'Apple TV', 'logo_path': '/a.png'}],
                        }
                    }
                }, 200)
            if path == '/tv/999999/watch/providers':
                if fail_tv:
                    return (None, 503)
                return ({'results': {'IT': {'flatrate': []}}}, 200)
            raise RuntimeError('network error')

        payload = {
            'items': [
                {'media_type': 'movie', 'tmdb_id': 27205},
                {'media_type': 'movie', 'tmdb_id': '27205'},
                {'media_type': 'tv', 'tmdb_id': 999999},
                {'media_type': 'tv', 'tmdb_id': 888888},
                {'media_type': 'person', 'tmdb_id': 1},
                {'media_type': 'movie', 'tmdb_id': 'bad'},
            ]
        }

        with patch.object(routes, '_fetch_tmdb', side_effect=fake_fetch):
            first = self.client.post('/api/tmdb/watch-providers/batch', json=payload)
            fail_tv = False
            second = self.client.post(
                '/api/tmdb/watch-providers/batch',
                json={'items': [
                    {'media_type': 'movie', 'tmdb_id': 27205},
                    {'media_type': 'tv', 'tmdb_id': 999999},
                ]},
            )

        self.assertEqual(first.status_code, 200)
        body = first.get_json()
        self.assertEqual(body['region'], 'IT')
        self.assertEqual(body['configured_provider_ids'], [8])
        self.assertEqual(body['providers']['movie:27205'], [
            {'id': 8, 'name': 'Netflix', 'logo_path': '/n.png'},
            {'id': 283, 'name': 'Crunchyroll', 'logo_path': '/c.png'},
        ])
        # Transient 503 and raised exception must not be cached or included in providers.
        self.assertNotIn('tv:999999', body['providers'])
        self.assertNotIn('tv:888888', body['providers'])

        # Second call: movie:27205 is served from cache; tv:999999 is retried and succeeds.
        self.assertEqual(calls, [
            '/movie/27205/watch/providers',
            '/tv/999999/watch/providers',
            '/tv/888888/watch/providers',
            '/tv/999999/watch/providers',
        ])
        second_body = second.get_json()
        self.assertEqual(second_body['providers']['movie:27205'], body['providers']['movie:27205'])
        self.assertEqual(second_body['providers']['tv:999999'], [])
