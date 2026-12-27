"""AAR candidates passed through SuggestArr's existing local filter pipeline."""

import asyncio

from api_service.services.ai_search.ai_search_service import AiSearchService
from api_service.services.ai_search.aar_client import AarClient


class AarSearchService(AiSearchService):
    """Replace candidate generation while preserving local filtering and requests."""

    def __init__(self, key, query, seeds=None):
        """Bind only the user's explicitly supplied search or recommendation seeds."""
        super().__init__()
        self.aar = AarClient(key)
        self.aar_query = query
        self.aar_seeds = seeds
        self._candidates = None

    async def search(self, query, media_type="both", user_ids=None, max_results=12, **kwargs):
        """Filter all AAR candidates, then restore global rank before truncation."""
        result = await super().search(query, media_type, user_ids, 24, **kwargs)
        candidates = await self._candidates if self._candidates is not None else []
        rank = {(row["aar_media_type"], row["aar_tmdb_id"]): index
                for index, row in enumerate(candidates)}
        ordered = sorted(result["results"], key=lambda row: rank.get(
            (row.get("media_type"), row.get("id")), len(rank)))[:max_results]
        AiSearchService._record_seen_items(self, ordered, media_type)
        return {**result, "results": ordered, "total": len(ordered)}

    def _record_seen_items(self, items, media_type):
        """Delay seen-history writes until the final globally ranked slice exists."""
        return None

    async def _interpret_search_query(self, query, history, media_type, **kwargs):
        """Fetch once for both movie and TV pipelines without exporting history."""
        if self._candidates is None:
            self._candidates = asyncio.create_task(self.aar.discover(self.aar_query, self.aar_seeds))
        candidates = await self._candidates
        return {
            "suggested_titles": [row for row in candidates if row["aar_media_type"] == media_type],
            "reference_titles": [], "discover_params": {},
            "explanation": "Anime discovery from AAR. Results follow your local SuggestArr filters.",
        }

    async def _resolve_suggested_title(self, suggestion, media_type, tmdb_client):
        """Resolve a typed TMDb ID directly, never falling back to a title guess."""
        if suggestion.get("aar_media_type") != media_type:
            return None
        expected = suggestion.get("aar_tmdb_id")
        item = await tmdb_client.get_metadata(expected, media_type)
        if not item or str(item.get("id")) != str(expected):
            return None
        if not item.get("genre_ids") and isinstance(item.get("genres"), list):
            item["genre_ids"] = [genre["id"] for genre in item["genres"]
                                 if isinstance(genre, dict) and isinstance(genre.get("id"), int)]
        if media_type == "tv" and item.get("release_date"):
            item["first_air_date"] = item["release_date"]
        return item

    async def _apply_suggestion_rationales(self, *args, **kwargs):
        """Avoid additional LLM calls and transmission of personal viewing context."""
        return None
