"""Opt-in AAR discovery using an explicitly supplied user key."""

import asyncio
import time
from urllib.parse import quote

import aiohttp


class AarError(Exception):
    """An upstream error safe to display without request credentials."""

    def __init__(self, message, status=502):
        """Store a public error message and the corresponding route status."""
        super().__init__(message)
        self.status = status


class AarClient:
    """A fixed-origin AAR client with free-tier pacing and no automatic retries."""

    def __init__(self, key):
        """Keep the supplied key in memory for this discovery request."""
        self.key = key.strip()
        self.finished_at = 0.0

    async def _request(self, session, path, body=None):
        """Send a bounded request and expose only sanitized upstream failures."""
        if not self.key or len(self.key) > 512 or any(c in self.key for c in "\r\n"):
            raise AarError("Enter a valid AAR API key.", 400)
        delay = max(0.0, 1.05 - (time.monotonic() - self.finished_at))
        if delay:
            await asyncio.sleep(delay)
        try:
            async with session.request(
                "POST" if body is not None else "GET",
                "https://api.aarecords.tech/v2" + path,
                headers={"x-api-key": self.key, "Accept": "application/json"},
                json=body, allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=30),
            ) as response:
                if response.status in (401, 403):
                    raise AarError("AAR rejected this API key.", 400)
                if response.status in (402, 429):
                    raise AarError("AAR quota or rate limit reached. Try later or check your plan.", 429)
                if response.status != 200:
                    raise AarError("AAR is temporarily unavailable.")
                try:
                    data = await response.json()
                except (ValueError, aiohttp.ContentTypeError):
                    raise AarError("AAR returned an invalid response.") from None
                if not isinstance(data, dict):
                    raise AarError("AAR returned an invalid response.")
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise AarError("Could not connect to AAR or the request timed out.") from None
        finally:
            self.finished_at = time.monotonic()

    async def discover(self, query, seeds=None):
        """Find anime from a description or up to five explicit seed titles/IDs."""
        if seeds is not None:
            if (not isinstance(seeds, list) or not 1 <= len(seeds) <= 5
                    or any(not isinstance(s, str) or not s.strip() or len(s) > 300 for s in seeds)):
                raise AarError("Provide one to five anime titles or IDs.", 400)
        elif not isinstance(query, str) or not 1 <= len(query.strip()) <= 2000:
            raise AarError("Enter a description of 1 to 2,000 characters.", 400)
        async with aiohttp.ClientSession(trust_env=False) as session:
            if seeds is not None:
                ids = []
                for seed in seeds:
                    found = await self._request(session, "/resolve?name=" + quote(seed.strip(), safe=""))
                    work_id = found.get("resolved_work_id")
                    matches = found.get("matches")
                    if (not isinstance(work_id, str) or not work_id or not isinstance(matches, list)
                            or not any(isinstance(m, dict) and m.get("work_id") == work_id
                                       and m.get("type") == "anime" for m in matches)):
                        raise AarError("A seed could not be resolved to anime. Try an AniList or MAL ID.", 400)
                    if work_id not in ids:
                        ids.append(work_id)
                data = await self._request(session, "/recommend", {
                    "seed_work_ids": ids, "target_scope": "anime", "catalog": "all_sfw",
                    "include_adult": False, "exclude_same_franchise": True,
                    "required_ids": ["tmdb"], "limit": 24,
                })
                rows = data.get("recommendations")
            else:
                data = await self._request(session, "/search", {
                    "question": query.strip(), "catalog": "all_sfw", "mode": "hybrid",
                    "scope": {"types": ["anime"], "adult": False},
                    "required_ids": ["tmdb"], "include_text": False, "limit": 24,
                })
                rows = data.get("results")
        if not isinstance(rows, list):
            raise AarError("AAR returned an invalid result list.")
        return self.map_results(rows)

    @staticmethod
    def map_results(rows):
        """Map only unambiguous anime TMDb identifiers, preserving AAR order."""
        results, seen = [], set()
        for row in rows:
            if not isinstance(row, dict) or row.get("type") != "anime":
                continue
            media_type = row.get("tmdb_type")
            if media_type not in ("movie", "tv"):
                form = str(row.get("format") or "").upper()
                media_type = "movie" if form == "MOVIE" else "tv" if form in ("TV", "TV_SHORT") else None
            raw_id = row.get("tmdb_id")
            if isinstance(raw_id, bool) or not isinstance(raw_id, (int, str)):
                continue
            raw_id = str(raw_id)
            title = row.get("title_english") or row.get("title")
            if not media_type or not raw_id.isascii() or not raw_id.isdigit() or int(raw_id) < 1 or not isinstance(title, str) or not title.strip():
                continue
            key = (media_type, int(raw_id))
            if key in seen:
                continue
            seen.add(key)
            results.append({
                "title": title, "year": row.get("release_year"),
                "aar_tmdb_id": key[1], "aar_media_type": media_type,
                "rationale": "",
            })
        return results
