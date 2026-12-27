"""AAR transport, local filter reuse, authorization and input validation tests."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from flask import Flask, g

from api_service.services.ai_search.aar_client import AarClient, AarError
from api_service.services.ai_search.aar_search_service import AarSearchService
from api_service.blueprints.ai_search.routes import aar_discover, ai_search_bp, require_ai_search_page


ANIME = {
    "work_id": "v2:main:1", "type": "anime", "title": "Test anime",
    "tmdb_id": "42", "format": "TV", "release_year": 2023,
}


def context(value):
    """Build a mocked async context manager."""
    result = MagicMock()
    result.__aenter__ = AsyncMock(return_value=value)
    result.__aexit__ = AsyncMock(return_value=False)
    return result


def response(data, status=200):
    """Build an upstream response without real credentials."""
    result = MagicMock(status=status)
    result.json = AsyncMock(return_value=data)
    return context(result)


class TestAarClient(unittest.IsolatedAsyncioTestCase):
    """Verify the fixed-origin transport and typed identifier mapping."""

    def setUp(self):
        """Replace network sessions and request pacing for isolated tests."""
        self.session = MagicMock()
        factory = patch("api_service.services.ai_search.aar_client.aiohttp.ClientSession",
                        return_value=context(self.session))
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        delay = patch("api_service.services.ai_search.aar_client.asyncio.sleep", new_callable=AsyncMock)
        delay.start()
        self.addCleanup(delay.stop)
        self.client = AarClient("test-only-key")

    async def test_search_has_sfw_anime_scope_and_header_auth(self):
        self.session.request.return_value = response({"results": [ANIME]})
        rows = await self.client.discover(" quiet journey ")
        self.assertEqual(rows[0]["aar_tmdb_id"], 42)
        args, kwargs = self.session.request.call_args
        self.assertEqual(args, ("POST", "https://api.aarecords.tech/v2/search"))
        self.assertEqual(kwargs["headers"]["x-api-key"], "test-only-key")
        self.assertFalse(kwargs["allow_redirects"])
        self.assertEqual(kwargs["json"]["question"], "quiet journey")
        self.assertEqual(kwargs["json"]["catalog"], "all_sfw")
        self.assertEqual(kwargs["json"]["scope"], {"types": ["anime"], "adult": False})
        self.assertEqual(kwargs["json"]["required_ids"], ["tmdb"])

    async def test_invalid_inputs_do_not_send(self):
        for query in [None, 1, True, [], "", " ", "x" * 2001]:
            with self.subTest(query=query), self.assertRaises(AarError):
                await self.client.discover(query)
        for seeds in [[], ["a"] * 6, [None], [" "], ["x" * 301]]:
            with self.subTest(seeds=seeds), self.assertRaises(AarError):
                await self.client.discover("", seeds)
        self.session.request.assert_not_called()

    async def test_key_validation_precedes_network(self):
        for key in ["", " ", "x" * 513, "bad\r\nheader"]:
            with self.subTest(key=key), self.assertRaises(AarError):
                await AarClient(key).discover("story")
        self.session.request.assert_not_called()

    async def test_multiple_seeds_resolve_once_each_and_deduplicate(self):
        found = {"resolved_work_id": ANIME["work_id"], "matches": [ANIME]}
        self.session.request.side_effect = [
            response(found), response(found), response({"recommendations": [ANIME]}),
        ]
        await self.client.discover("", ["al:1", "Title & sequel?"])
        self.assertTrue(self.session.request.call_args_list[1].args[1].endswith("Title%20%26%20sequel%3F"))
        body = self.session.request.call_args.kwargs["json"]
        self.assertEqual(body["seed_work_ids"], ["v2:main:1"])
        self.assertTrue(body["exclude_same_franchise"])
        self.assertFalse(body["include_adult"])
        self.assertEqual(self.session.request.call_count, 3)

    async def test_unresolved_or_manga_seeds_never_recommend(self):
        for data in [
            {"resolved_work_id": None, "matches": []},
            {"resolved_work_id": "v2:main:1", "matches": [{**ANIME, "type": "manga"}]},
        ]:
            self.session.request.reset_mock()
            self.session.request.return_value = response(data)
            with self.assertRaises(AarError):
                await self.client.discover("", ["a"])
            self.assertEqual(self.session.request.call_count, 1)

    async def test_errors_do_not_echo_credentials_or_retry(self):
        for status in [301, 401, 403, 402, 429, 500]:
            self.session.request.reset_mock()
            self.session.request.return_value = response({"detail": "test-only-key"}, status)
            with self.subTest(status=status), self.assertRaises(AarError) as caught:
                await self.client.discover("story")
            self.assertNotIn("test-only-key", str(caught.exception))
            self.assertEqual(self.session.request.call_count, 1)

    async def test_invalid_json_and_result_shape(self):
        for data in [[], {"results": None}, {"results": {}}]:
            self.session.request.return_value = response(data)
            with self.assertRaises(AarError):
                await self.client.discover("story")

    def test_mapping_preserves_media_namespaces_and_order(self):
        rows = AarClient.map_results([
            ANIME, {**ANIME, "format": "MOVIE"}, ANIME, None,
            {**ANIME, "tmdb_id": True}, {**ANIME, "tmdb_id": "-1"},
            {**ANIME, "tmdb_id": "43", "format": "OVA"},
            {**ANIME, "tmdb_id": "44", "type": "manga"},
            {**ANIME, "tmdb_id": "45", "title": ""},
        ])
        self.assertEqual([(r["aar_media_type"], r["aar_tmdb_id"]) for r in rows],
                         [("tv", 42), ("movie", 42)])

    def test_explicit_media_type_allows_an_ova_mapping(self):
        rows = AarClient.map_results([{**ANIME, "format": "OVA", "tmdb_type": "movie"}])
        self.assertEqual(rows[0]["aar_media_type"], "movie")


class TestAarPipeline(unittest.IsolatedAsyncioTestCase):
    """Verify AAR replaces only candidate generation and keeps local policy."""

    def service(self):
        """Construct a service with isolated configuration and candidates."""
        with patch("api_service.services.ai_search.ai_search_service.ConfigService.get_runtime_config",
                   return_value={"TMDB_API_KEY": "test-tmdb"}):
            result = AarSearchService("test-only-key", "story", ["al:1"])
        result.aar = MagicMock()
        result.aar.discover = AsyncMock(return_value=[
            {"title": "Title", "year": 2023, "aar_tmdb_id": 42, "aar_media_type": "tv"},
            {"title": "Movie", "year": 2022, "aar_tmdb_id": 43, "aar_media_type": "movie"},
        ])
        return result

    async def test_both_media_types_share_one_fetch_and_no_private_context(self):
        service = self.service()
        movie, tv = await asyncio.gather(
            service._interpret_search_query("query", [{"title": "private history"}], "movie"),
            service._interpret_search_query("query", [{"title": "private history"}], "tv"),
        )
        service.aar.discover.assert_awaited_once_with("story", ["al:1"])
        self.assertEqual(movie["suggested_titles"][0]["aar_tmdb_id"], 43)
        self.assertEqual(tv["suggested_titles"][0]["aar_tmdb_id"], 42)

    async def test_global_aar_rank_is_preserved_before_top_k_and_seen_writes(self):
        service = self.service()
        candidates = [{"aar_media_type": "tv", "aar_tmdb_id": i} for i in range(1, 12)] + [
            {"aar_media_type": "movie", "aar_tmdb_id": 99}]
        service._candidates = asyncio.create_task(asyncio.sleep(0, result=candidates))
        interleaved = [{"media_type": "movie", "id": 99}] + [
            {"media_type": "tv", "id": i} for i in range(1, 12)]
        with patch("api_service.services.ai_search.ai_search_service.AiSearchService.search",
                   new_callable=AsyncMock, return_value={"results": interleaved, "total": 12}) as base, \
             patch("api_service.services.ai_search.ai_search_service.AiSearchService._record_seen_items") as seen:
            result = await service.search("story", max_results=5)
        self.assertEqual([row["id"] for row in result["results"]], [1, 2, 3, 4, 5])
        self.assertEqual(base.await_args.args[3], 24)
        seen.assert_called_once_with(service, result["results"], "both")

    async def test_metadata_resolution_uses_typed_ids_and_rejects_mismatches(self):
        service = self.service()
        tmdb = MagicMock()
        tmdb.get_metadata = AsyncMock(return_value={"id": 42})
        suggestion = {"aar_tmdb_id": 42, "aar_media_type": "tv"}
        self.assertEqual(await service._resolve_suggested_title(suggestion, "tv", tmdb), {"id": 42})
        tmdb.get_metadata.assert_awaited_once_with(42, "tv")
        tmdb.get_metadata.return_value = {"id": 99}
        self.assertIsNone(await service._resolve_suggested_title(suggestion, "tv", tmdb))
        self.assertIsNone(await service._resolve_suggested_title(suggestion, "movie", tmdb))

    async def test_details_retain_genre_and_year_filter_inputs(self):
        service = self.service()
        tmdb = MagicMock()
        tmdb.get_metadata = AsyncMock(return_value={
            "id": 42, "genres": [{"id": 16}, {"id": 18}], "release_date": "2023-09-29",
        })
        item = await service._resolve_suggested_title(
            {"aar_tmdb_id": 42, "aar_media_type": "tv"}, "tv", tmdb)
        self.assertEqual(item["genre_ids"], [16, 18])
        self.assertEqual(item["first_air_date"], "2023-09-29")

    async def test_rationales_do_not_call_an_llm(self):
        service = self.service()
        with patch("api_service.services.ai_search.ai_search_service.generate_search_result_rationales") as llm:
            await service._apply_suggestion_rationales([], {}, "query", {}, "tv")
        llm.assert_not_called()

    async def test_existing_local_exclusions_and_quality_filters_are_kept(self):
        service = self.service()
        service.aar.discover.return_value = [
            {"title": str(i), "aar_tmdb_id": i, "aar_media_type": "tv"}
            for i in [11, 12, 13, 14, 15]
        ]
        service._get_owned_tmdb_ids = AsyncMock(return_value={"tv": {"13"}})
        tmdb = MagicMock()
        tmdb.__aenter__ = AsyncMock(return_value=tmdb)
        tmdb.__aexit__ = AsyncMock(return_value=False)
        tmdb.omdb_client = None
        tmdb.get_metadata = AsyncMock(side_effect=lambda i, t: {"id": i, "title": str(i)})
        tmdb._apply_filters.side_effect = lambda item, t: {"passed": item["id"] != 15}
        service._make_tmdb_client = MagicMock(return_value=tmdb)
        with patch("api_service.db.database_manager.DatabaseManager") as database:
            db = database.return_value
            db.get_requested_tmdb_ids_by_type.return_value = {"11"}
            db.get_ai_dislike_ids.return_value = {12}
            db.get_ai_likes.return_value = []
            result = await service.search("story", "tv", None, 12, use_history=False)
        self.assertEqual([item["id"] for item in result["results"]], [14])
        service.aar.discover.assert_awaited_once()


class TestAarRoute(unittest.IsolatedAsyncioTestCase):
    """Validate inputs and enforce the existing AI Search authorization boundary."""

    def setUp(self):
        """Create a Flask context without starting SuggestArr background jobs."""
        self.app = Flask(__name__)

    async def test_invalid_inputs_are_rejected_before_external_services(self):
        for payload in [
            [], {"api_key": ""}, {"api_key": "x", "query": []},
            {"api_key": "x", "query": "x" * 501},
            {"api_key": "x", "seed_ids": []}, {"api_key": "x", "seed_ids": [False]},
        ]:
            with self.subTest(payload=payload), self.app.test_request_context(json=payload), \
                 patch("api_service.blueprints.ai_search.routes.AarSearchService") as service:
                _, status = await aar_discover.__wrapped__()
                self.assertEqual(status, 400)
                service.assert_not_called()

    async def test_search_does_not_use_an_llm_or_export_history(self):
        with self.app.test_request_context(json={
            "api_key": "test-only-key", "query": "story", "user_ids": ["another-user"],
        }), patch("api_service.blueprints.ai_search.routes.AarSearchService") as service, \
             patch("api_service.blueprints.ai_search.routes.DatabaseManager"), \
             patch("api_service.blueprints.ai_search.routes._feedback_scope", return_value=(7, None)), \
             patch("api_service.blueprints.ai_search.routes.get_llm_client") as llm:
            g.current_user = {"id": 7, "role": "user"}
            service.return_value.config = {"TMDB_API_KEY": "test-tmdb"}
            service.return_value.search = AsyncMock(return_value={"results": [], "total": 0})
            _, status = await aar_discover.__wrapped__()
            self.assertEqual(status, 200)
            kwargs = service.return_value.search.await_args.kwargs
            self.assertIsNone(kwargs["user_ids"])
            self.assertFalse(kwargs["use_history"])
            self.assertEqual(kwargs["feedback_scope"], (7, None))
            llm.assert_not_called()

    async def test_upstream_errors_are_sanitized(self):
        with self.app.test_request_context(json={"api_key": "test-only-key", "query": "story"}), \
             patch("api_service.blueprints.ai_search.routes.AarSearchService") as service, \
             patch("api_service.blueprints.ai_search.routes.DatabaseManager"), \
             patch("api_service.blueprints.ai_search.routes._feedback_scope"):
            service.return_value.config = {"TMDB_API_KEY": "test-tmdb"}
            service.return_value.search = AsyncMock(side_effect=RuntimeError("test-only-key"))
            result, status = await aar_discover.__wrapped__()
            self.assertEqual(status, 502)
            self.assertNotIn("test-only-key", result.get_json()["message"])

    async def test_tab_permission_applies_to_aar_endpoint(self):
        self.app.register_blueprint(ai_search_bp, url_prefix="/api/ai-search")
        with self.app.test_request_context("/api/ai-search/aar", method="POST"), \
             patch("api_service.blueprints.ai_search.routes.require_tab", return_value="denied") as permission:
            self.assertEqual(require_ai_search_page(), "denied")
            permission.assert_called_once_with("ai_search")
