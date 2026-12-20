"""Minimal async client for the Floppy REST API (``/api/v1``), read-only.

Floppy has no Trakt-compatible server, so this talks to its own tracked-media
list (``listTrackedMediaByType``, scope ``watchlist:read``) with a per-user app
token. The base URL is admin-configured, so private addresses are allowed for
that origin only.
"""
import asyncio
from datetime import datetime, timezone
from typing import Optional

import aiohttp

from api_service.services.http.base_client import BaseHTTPClient
from api_service.utils.ssrf_guard import normalize_base_url
from api_service.version import USER_AGENT

STATUS_COMPLETED = 3
STATUS_DROPPED = 4
PAGE_SIZE = 200  # Floppy's maximum
# shortcut: 2000 titles per media type per job, raise the cap if real libraries need more.
MAX_PAGES = 10


class FloppyError(RuntimeError):
    """Any Floppy failure other than a rejected token. Messages never carry the token."""


class FloppyAuthError(FloppyError):
    """HTTP 401/403: the token is invalid, revoked, or lacks ``watchlist:read``."""


def _to_unix(value) -> int:
    """ISO 8601 → unix seconds; 0 when missing or unparsable."""
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _tmdb_id(item: dict) -> Optional[str]:
    """Floppy does not guess ids: use TMDB only when the item says so."""
    ids = item.get("ids") if isinstance(item.get("ids"), dict) else {}
    value = item.get("media_id") if item.get("source") == "tmdb" else ids.get("tmdb")
    return str(value) if value not in (None, "") else None


class FloppyClient(BaseHTTPClient):
    def __init__(self, base_url: str, token: str, session=None):
        super().__init__()
        self.base_url = normalize_base_url(base_url.strip())
        self.guard_outbound = True
        self.private_urls = self.allowed_urls = (self.base_url,)
        self.session = session
        self.headers = {
            "Authorization": f"Bearer {(token or '').strip()}",
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }

    async def _get(self, path: str, params=None) -> dict:
        try:
            session = await self._get_session()
            async with session.get(
                f"{self.base_url}{path}", params=params, headers=self.headers,
                timeout=aiohttp.ClientTimeout(total=self.REQUEST_TIMEOUT),
            ) as response:
                if response.status in (401, 403):
                    raise FloppyAuthError("Floppy rejected the token")
                if response.status != 200:
                    raise FloppyError(f"Floppy returned HTTP {response.status}")
                return await response.json(content_type=None)
        except FloppyError:
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            # str(exc) can embed the request URL; keep only the type.
            raise FloppyError(f"Floppy request failed ({type(exc).__name__})") from None

    async def verify(self) -> None:
        """Check the token can read the list (raises FloppyAuthError/FloppyError)."""
        await self._get("/api/v1/media/movie/", [("limit", 1), ("representation", "sync")])

    async def iter_finished(self, media_type: str) -> list:
        """Completed and Dropped titles of one type, newest first.

        Returns ``{tmdb_id, media_type, title, year, status, watched_at}`` dicts;
        items without a TMDB id are skipped.
        """
        found = []
        for page in range(MAX_PAGES):
            data = await self._get(f"/api/v1/media/{media_type}/", [
                ("status", STATUS_COMPLETED), ("status", STATUS_DROPPED),
                ("representation", "sync"), ("sort", "end_date"), ("direction", "desc"),
                ("limit", PAGE_SIZE), ("offset", page * PAGE_SIZE),
            ])
            for entry in data.get("results") or []:
                item = entry.get("item") or {}
                tmdb_id = _tmdb_id(item)
                if not tmdb_id or entry.get("status") not in (STATUS_COMPLETED, STATUS_DROPPED):
                    continue
                released = _to_unix(item.get("release_datetime"))
                found.append({
                    "tmdb_id": tmdb_id,
                    "media_type": media_type,
                    "title": item.get("title") or "",
                    "year": datetime.fromtimestamp(released, timezone.utc).year if released else None,
                    "status": entry["status"],
                    "watched_at": _to_unix(entry.get("progressed_at") or entry.get("updated_at")),
                })
            if not (data.get("pagination") or {}).get("next"):
                break
        else:
            self.logger.warning("Floppy %s list capped at %d pages", media_type, MAX_PAGES)
        # Do not rely on Floppy's sort=end_date meaning "most recently watched".
        return sorted(found, key=lambda r: r["watched_at"], reverse=True)
