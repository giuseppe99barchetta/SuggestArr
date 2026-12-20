"""Floppy watch history as seeds and exclusions for a media user.

Same contract as the Trakt/Simkl augmentors (``augment(identity_id)``), but
live: the lists are read on every job, with no cache. All failures are isolated.
"""
from dataclasses import dataclass, field
from typing import Optional

from api_service.config.logger_manager import LoggerManager
from api_service.db.database_manager import DatabaseManager
from api_service.services.floppy.floppy_client import (
    STATUS_COMPLETED, FloppyAuthError, FloppyClient,
)
from api_service.utils.ssrf_guard import normalize_base_url


URL_CHANGED = "The Floppy URL changed since this token was linked: link it again"


@dataclass
class FloppyAugmentation:
    seed_items: list = field(default_factory=list)
    watched_ids: dict = field(default_factory=lambda: {"movie": set(), "tv": set()})


class MediaUserFloppyAugmentor:
    def __init__(self, base_url: str, db=None, logger=None, max_content: int = 10, client_factory=FloppyClient):
        self.base_url = base_url
        self.db = db or DatabaseManager()
        self.logger = logger or LoggerManager.get_logger("FloppyAugmentor")
        self.max_content = max_content
        self._client_factory = client_factory

    @classmethod
    def from_env(cls, env_vars: dict, max_content: int = 10):
        """Build from ``FLOPPY_URL``; None when it is empty or not a valid URL."""
        url = str((env_vars or {}).get("FLOPPY_URL") or "").strip()
        if not url:
            return None
        try:
            return cls(normalize_base_url(url), max_content=max_content)
        except ValueError:
            LoggerManager.get_logger("FloppyAugmentor").warning("FLOPPY_URL is not a valid URL; Floppy skipped")
            return None

    async def augment(self, media_user_identity_id: int) -> Optional[FloppyAugmentation]:
        link = self.db.get_floppy_account_link(media_user_identity_id)
        # needs_reauth: the token was already rejected, retrying would only repeat it.
        if not link or link["status"] == "needs_reauth" or not link["access_token"]:
            return None
        # A token is only ever sent to the server it was verified against (FLOPPY_URL may change).
        if link.get("floppy_url") != self.base_url:
            self.logger.warning("Floppy URL changed since media user %s linked; link again", media_user_identity_id)
            self._mark(media_user_identity_id, "needs_reauth", URL_CHANGED)
            return None
        try:
            async with self._client_factory(self.base_url, link["access_token"]) as client:
                rows = [r for kind in ("movie", "tv") for r in await client.iter_finished(kind)]
        except FloppyAuthError:
            self.logger.warning("Floppy token rejected for media user %s", media_user_identity_id)
            self._mark(media_user_identity_id, "needs_reauth", "Floppy rejected the token")
            return None
        except Exception as exc:
            # last_error is shown in the UI: keep detail in the log only.
            self.logger.warning("Floppy read failed for media user %s: %s", media_user_identity_id, exc)
            self._mark(media_user_identity_id, "connected", "Could not read Floppy watch history")
            return None

        self._mark(media_user_identity_id, "connected", None, synced=True)
        watched = {"movie": set(), "tv": set()}
        for row in rows:
            watched[row["media_type"]].add(row["tmdb_id"])
        seeds = [
            {k: r[k] for k in ("tmdb_id", "media_type", "title", "year", "watched_at")}
            for r in sorted(rows, key=lambda r: r["watched_at"], reverse=True)
            if r["status"] == STATUS_COMPLETED
        ][:self.max_content]
        if not seeds and not any(watched.values()):
            return None
        return FloppyAugmentation(seed_items=seeds, watched_ids=watched)

    def _mark(self, identity_id, status, message, synced=False):
        try:
            self.db.mark_floppy_account_link(identity_id, status, message, synced=synced)
        except Exception:
            pass
