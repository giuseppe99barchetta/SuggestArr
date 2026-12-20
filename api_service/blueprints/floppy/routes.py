"""HTTP routes for linking a Floppy app token to a media user.

Admins manage any selected media user; ``/me`` acts on the caller's own
identity. The token is verified against Floppy before it is stored and is never
returned by any route.
"""
from typing import Optional

from asgiref.sync import async_to_sync
from flask import Blueprint, g, jsonify, request

from api_service.auth.middleware import require_role
from api_service.config.config import load_env_vars
from api_service.config.logger_manager import LoggerManager
from api_service.db.database_manager import DatabaseManager
from api_service.services.floppy.floppy_client import FloppyAuthError, FloppyClient, FloppyError
from api_service.services.floppy.media_user_augmentor import URL_CHANGED
from api_service.utils.ssrf_guard import normalize_base_url

logger = LoggerManager.get_logger("FloppyRoute")
floppy_bp = Blueprint("floppy", __name__)


def _error(message: str, code: int):
    return jsonify({"message": message, "status": "error"}), code


def _selected_provider() -> str:
    return str(load_env_vars().get("SELECTED_SERVICE") or "").lower()


def _find_selected_user(provider: str, external_user_id: str) -> Optional[dict]:
    if provider.lower() != _selected_provider():
        return None
    for user in load_env_vars().get("SELECTED_USERS") or []:
        if isinstance(user, dict) and str(user.get("id")) == str(external_user_id):
            return user
    return None


def _my_profile(db: DatabaseManager) -> Optional[dict]:
    provider = _selected_provider()
    if provider not in {"jellyfin", "emby", "plex"}:
        return None
    for profile in db.get_user_media_profiles(int(g.current_user["id"])):
        if profile.get("provider") == provider:
            return profile
    return None


def _current_url() -> str:
    """Normalized FLOPPY_URL, or '' when unset or invalid."""
    try:
        return normalize_base_url(str(load_env_vars().get("FLOPPY_URL") or "").strip())
    except ValueError:
        return ""


def _status(db: DatabaseManager, identity_id: int) -> dict:
    """Token-safe link status: the stored token is never part of it."""
    link = db.get_floppy_account_link(identity_id)
    if not link:
        return {"connected": False}
    status = {k: link[k] for k in ("connected", "status", "last_synced_at", "last_error")}
    if link.get("floppy_url") != _current_url():
        status.update(connected=False, status="needs_reauth", last_error=URL_CHANGED)
    return status


def _save(db: DatabaseManager, identity: dict):
    """Verify the posted token against Floppy, then store it."""
    raw = (request.get_json(silent=True) or {}).get("token")
    token = raw.strip() if isinstance(raw, str) else ""
    if not token:
        return _error("A Floppy token is required", 400)
    url = _current_url()
    if not url:
        return _error("Set the Floppy URL in Settings first", 409)
    try:
        async def verify():
            async with FloppyClient(url, token) as client:
                await client.verify()
        async_to_sync(verify)()
    except FloppyAuthError:
        return _error("Token not valid or missing the watchlist:read scope", 400)
    except FloppyError as exc:
        logger.warning("Floppy verification failed: %s", exc)
        return _error("Could not reach Floppy", 502)
    db.upsert_floppy_account_link(identity["id"], token, url)
    return jsonify({"floppy": _status(db, identity["id"]), "status": "success"}), 200


@floppy_bp.route("/media-users", methods=["GET"])
@require_role("admin")
def list_media_users():
    """Admin: token-safe Floppy status for each selected media user."""
    db = DatabaseManager()
    provider = _selected_provider()
    result = []
    for user in load_env_vars().get("SELECTED_USERS") or []:
        if not isinstance(user, dict):
            continue
        try:
            link = _status(db, db.get_media_user_identity(provider, str(user.get("id")))["id"])
        except ValueError:
            link = {"connected": False}
        result.append({"provider": provider, "external_user_id": str(user.get("id")),
                       "external_username": user.get("name"), "floppy": link})
    return jsonify({"media_users": result}), 200


@floppy_bp.route("/media-users/<provider>/<external_user_id>", methods=["PUT"])
@require_role("admin")
def put_media_user_token(provider: str, external_user_id: str):
    user = _find_selected_user(provider, external_user_id)
    if user is None:
        return _error("Media user not found", 404)
    db = DatabaseManager()
    identity = db.upsert_media_user_identity(provider.lower(), str(external_user_id), user.get("name"))
    return _save(db, identity)


@floppy_bp.route("/media-users/<provider>/<external_user_id>", methods=["DELETE"])
@require_role("admin")
def delete_media_user_token(provider: str, external_user_id: str):
    if _find_selected_user(provider, external_user_id) is None:
        return _error("Media user not found", 404)
    db = DatabaseManager()
    try:
        db.unlink_floppy_account(db.get_media_user_identity(provider.lower(), str(external_user_id))["id"])
    except ValueError:
        pass  # no identity yet: nothing was linked
    return jsonify({"status": "success"}), 200


def _my_identity(db: DatabaseManager):
    profile = _my_profile(db)
    if not profile:
        return None
    return db.upsert_media_user_identity(
        profile["provider"], str(profile["external_user_id"]), profile.get("external_username"),
    )


@floppy_bp.route("/me", methods=["GET"])
def get_my_status():
    db = DatabaseManager()
    identity = _my_identity(db)
    if not identity:
        return _error("Link your media server account first", 404)
    return jsonify({"floppy": _status(db, identity["id"])}), 200


@floppy_bp.route("/me", methods=["PUT"])
def put_my_token():
    db = DatabaseManager()
    identity = _my_identity(db)
    if not identity:
        return _error("Link your media server account first", 404)
    return _save(db, identity)


@floppy_bp.route("/me", methods=["DELETE"])
def delete_my_token():
    db = DatabaseManager()
    identity = _my_identity(db)
    if not identity:
        return _error("Link your media server account first", 404)
    db.unlink_floppy_account(identity["id"])
    return jsonify({"status": "success"}), 200
