"""
User management and media profile linking blueprint.

Admin endpoints (require role='admin'):
  GET    /api/users               — list all SuggestArr accounts
  POST   /api/users               — admin create a new account
  PATCH  /api/users/<id>          — update role / active status
    POST   /api/users/<id>/permissions — update per-user permissions and visible tabs
  DELETE /api/users/<id>          — permanently delete an account

Per-user media profile endpoints (any authenticated user):
  GET    /api/users/me/links                   — list current user's media links
  GET    /api/users/<id>/avatar                — own image, or any image for admins
  DELETE /api/users/me/link/<provider>         — unlink a media account
  GET    /api/users/me/link/plex/oauth-start   — begin Plex OAuth device flow
  POST   /api/users/me/link/plex/oauth-poll    — poll Plex OAuth completion

Security decisions
------------------
- password_hash is never included in any response.
- access_token is never included in list responses; only fetched internally.
- Admins cannot delete or demote themselves.
- The last active admin account cannot be deleted or demoted.
- Jellyfin / Emby passwords are validated once then discarded — only the
  external user ID and username are persisted.
- Plex tokens are stored to allow future server-side API calls on behalf of
  the user (e.g. personalised recommendations).
"""
import time
from typing import Optional

from api_service.services.http import sync_client as http_requests
from api_service.utils.ssrf_guard import normalize_base_url

from flask import Blueprint, jsonify, request, g

from api_service.auth.auth_service import AuthService
from api_service.auth.limiter import limiter
from api_service.auth.middleware import TAB_ALIASES, require_role
from api_service.blueprints.avatar import user_avatar_response
from api_service.config.logger_manager import LoggerManager
from api_service.db.database_manager import DatabaseManager
from api_service.exceptions.database_exceptions import RatingPromptConfigError
from api_service.services.notification_formats import notification_target_error, telegram_bot_base, telegram_chat_id
from api_service.db.components.rating_prompt_mixin import (
    SERIES_WHEN, TELEGRAM_DESTINATION_HINT, discord_credentials_complete,
)
from api_service.jobs.rating_prompts import send_test_message
from api_service.services.watch_history_sync import identity_for_user, selected_provider
from api_service.utils.ssrf_guard import validate_url
from api_service.services.plex.account_resolver import (
    PLEX_OWNER_ID,
    canonical_plex_account_id,
    get_plex_owner_account_id,
)

logger = LoggerManager.get_logger("UsersRoute")

users_bp = Blueprint('users', __name__)

_VALID_ROLES = {'admin', 'user'}
_VALID_PROVIDERS = {'jellyfin', 'plex', 'emby'}
_VALID_VISIBLE_TABS = {
    'requests', 'ai_search', 'jobs', 'profile',
}
_TAB_ALIASES = TAB_ALIASES

# Plex application identifier — stable across instances.
_PLEX_CLIENT_NAME = "SuggestArr"
_PLEX_PRODUCT = "SuggestArr"
_PLEX_VERSION = "1.0"

# Every account shares one Plex client id, so a PIN may only be redeemed by the
# user it was issued to: pin id -> (SuggestArr user id, issued at).
# shortcut: kept in memory, fine for the single uvicorn process; move to the DB if
# SuggestArr ever runs several workers. A restart mid-link just means linking again.
_PLEX_PIN_TTL_S = 30 * 60

PLEX_OWNER_UNKNOWN_ERROR = "Could not verify the Plex server owner. Please try again."
_issued_plex_pins: dict = {}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _current_user_id() -> int:
    """Return the integer user id from the JWT payload attached by middleware."""
    return int(g.current_user["id"])


def _plex_headers() -> dict:
    """Return the headers required by Plex.tv API calls."""
    from api_service.services.config_service import ConfigService
    client_id = ConfigService.get_runtime_config().get('PLEX_CLIENT_ID')
    return {
        "X-Plex-Client-Identifier": client_id,
        "X-Plex-Product": _PLEX_PRODUCT,
        "X-Plex-Version": _PLEX_VERSION,
        "Accept": "application/json",
    }


def _normalize_visible_tabs(raw_tabs) -> list[str]:
    """Normalize and validate a visible-tab payload from string or array input."""
    if raw_tabs is None:
        return []

    if isinstance(raw_tabs, str):
        tab_candidates = raw_tabs.split(',')
    elif isinstance(raw_tabs, (list, tuple, set)):
        tab_candidates = raw_tabs
    else:
        raise ValueError("allowed_tabs must be an array of tab ids or a comma-separated string")

    normalized_tabs = []
    seen_tabs = set()
    invalid_tabs = []

    for raw_tab in tab_candidates:
        tab = str(raw_tab or '').strip()
        if not tab:
            continue

        canonical_tab = _TAB_ALIASES.get(tab, tab)
        if canonical_tab not in _VALID_VISIBLE_TABS:
            invalid_tabs.append(tab)
            continue

        if canonical_tab not in seen_tabs:
            seen_tabs.add(canonical_tab)
            normalized_tabs.append(canonical_tab)

    if invalid_tabs:
        allowed_tabs = ', '.join(sorted(_VALID_VISIBLE_TABS))
        invalid = ', '.join(sorted(set(invalid_tabs)))
        raise ValueError(f"Invalid tab ids: {invalid}. Allowed: {allowed_tabs}")

    return normalized_tabs


def _extract_permission_updates(data: dict) -> dict:
    """Build the permission-related update payload from request JSON."""
    updates = {}

    if 'can_manage_ai' in data:
        updates['can_manage_ai'] = 1 if data['can_manage_ai'] else 0
    if 'seer_user_id' in data:
        value = data['seer_user_id']
        if value is not None and not isinstance(value, int):
            raise ValueError('seer_user_id must be an integer or null')
        updates['seer_user_id'] = value

    if 'allowed_tabs' in data or 'visible_tabs' in data:
        raw_tabs = data['allowed_tabs'] if 'allowed_tabs' in data else data['visible_tabs']
        updates['visible_tabs'] = ','.join(_normalize_visible_tabs(raw_tabs))

    return updates


# ---------------------------------------------------------------------------
# Admin: list users
# ---------------------------------------------------------------------------

@users_bp.route('', methods=['GET'])
@require_role('admin')
def list_users():
    """
    Return all SuggestArr accounts (password hashes excluded).

    Response (200): account details plus token-free media_profiles.
    """
    db = DatabaseManager()
    users = db.get_all_auth_users()
    for user in users:
        user['media_profiles'] = [
            {key: profile.get(key) for key in ('provider', 'external_user_id', 'external_username', 'verified')}
            for profile in db.get_user_media_profiles(user['id'])
        ]
    return jsonify(users), 200


# ---------------------------------------------------------------------------
# Profile image: own account or admin
# ---------------------------------------------------------------------------

@users_bp.route('/<int:user_id>/avatar', methods=['GET'])
@limiter.limit('120 per minute')
def get_user_avatar(user_id: int):
    """Read your own profile image; admins may read other accounts' images."""
    caller = getattr(g, 'current_user', None)
    if not caller:
        return jsonify({'error': 'Authentication required'}), 401
    if caller.get('role') != 'admin' and str(caller.get('id')) != str(user_id):
        return jsonify({'error': 'Insufficient permissions'}), 403
    return user_avatar_response(user_id)


# ---------------------------------------------------------------------------
# Admin: create user
# ---------------------------------------------------------------------------

@users_bp.route('', methods=['POST'])
@require_role('admin')
def create_user():
    """
    Admin-create a new SuggestArr account.

    Request JSON:
      username  (str)  — desired login name
      password  (str)  — must be >= MIN_PASSWORD_LENGTH characters
      role      (str)  — one of 'admin', 'user' (default: 'user')

    Response (201): { "id": <int>, "username": <str>, "role": <str> }
    Response (400): { "error": "<validation message>" }
    Response (409): { "error": "Username already taken" }
    """
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    role = (data.get("role") or "user").strip()

    if not username or not password:
        return jsonify({"error": "Username and password are required"}), 400
    if len(username) > 64:
        return jsonify({"error": "Username must be 64 characters or fewer"}), 400
    password_error = AuthService.password_error(password)
    if password_error:
        return jsonify({"error": password_error}), 400
    if role not in _VALID_ROLES:
        return jsonify({"error": f"Role must be one of: {', '.join(sorted(_VALID_ROLES))}"}), 400

    password_hash = AuthService.hash_password(password)
    try:
        db = DatabaseManager()
        user_id = db.create_auth_user(username, password_hash, role=role)
    except Exception:
        return jsonify({"error": "Username already taken"}), 409

    logger.info("Admin %r created account %r with role %r", g.current_user["username"], username, role)
    return jsonify({"id": user_id, "username": username, "role": role}), 201


# ---------------------------------------------------------------------------
# Admin: update user
# ---------------------------------------------------------------------------

@users_bp.route('/<int:user_id>', methods=['PATCH'])
@require_role('admin')
def update_user(user_id: int):
    """
    Update a user's role and/or active status.

    Guards:
      - Admins cannot change their own role or active status.
      - The last active admin cannot be demoted or deactivated.

    Request JSON (all optional):
      role       (str)  — one of 'admin', 'user'
      is_active  (bool) — True to activate, False to deactivate

    Response (200): { "message": "User updated" }
    Response (400): { "error": "<validation message>" }
    Response (403): { "error": "<guard message>" }
    Response (404): { "error": "User not found" }
    """
    caller_id = _current_user_id()
    if user_id == caller_id:
        return jsonify({"error": "Admins cannot modify their own account"}), 403

    data = request.get_json(silent=True) or {}
    updates = {}

    if "role" in data:
        role = (data["role"] or "").strip()
        if role not in _VALID_ROLES:
            return jsonify({"error": f"Role must be one of: {', '.join(sorted(_VALID_ROLES))}"}), 400
        updates["role"] = role

    if "is_active" in data:
        updates["is_active"] = 1 if data["is_active"] else 0

    try:
        updates.update(_extract_permission_updates(data))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    if not updates:
        return jsonify({"error": "No valid fields to update"}), 400

    db = DatabaseManager()
    target = db.get_auth_user_by_id(user_id)
    if not target:
        return jsonify({"error": "User not found"}), 404

    # Guard: prevent removing the last active admin.
    if target["role"] == "admin":
        demoting = updates.get("role") not in (None, "admin")
        deactivating = updates.get("is_active") == 0
        if (demoting or deactivating) and db.get_admin_count() <= 1:
            return jsonify({"error": "Cannot remove the last active admin account"}), 403

    updated = db.update_auth_user(user_id, updates)
    if not updated:
        return jsonify({"error": "User not found"}), 404

    logger.info(
        "Admin %r updated user id=%d: %s",
        g.current_user["username"], user_id, updates,
    )
    return jsonify({"message": "User updated"}), 200


@users_bp.route('/<int:user_id>/permissions', methods=['POST'])
@require_role('admin')
def update_user_permissions(user_id: int):
    """
    Update a user's permission flags and visible tab list.

    Request JSON:
      can_manage_ai  (bool)       — optional flag for user AI settings access
      allowed_tabs   (str | list) — optional array or comma-separated tab ids
      visible_tabs   (str | list) — legacy alias for allowed_tabs

    Response (200):
      {
        "success": true,
        "message": "Permissions updated",
        "visible_tabs": ["requests", "jobs", "profile"],
        "can_manage_ai": false
      }
    """
    data = request.get_json(silent=True) or {}

    try:
        updates = _extract_permission_updates(data)
    except ValueError as exc:
        logger.warning(
            "Invalid permission update payload for user_id=%s: %s",
            user_id,
            exc,
            exc_info=True,
        )
        return jsonify({"error": "Invalid permission update payload"}), 400

    if not updates:
        return jsonify({"error": "No valid permission fields to update"}), 400

    db = DatabaseManager()
    target = db.get_auth_user_by_id(user_id)
    if not target:
        return jsonify({"error": "User not found"}), 404

    updated = db.update_auth_user(user_id, updates)
    if not updated:
        return jsonify({"error": "User not found"}), 404

    visible_tabs = updates.get('visible_tabs', target.get('visible_tabs', ''))
    can_manage_ai = bool(updates.get('can_manage_ai', target.get('can_manage_ai', 0)))

    logger.info(
        "Admin %r updated permissions for user id=%d: %s",
        g.current_user['username'], user_id, updates,
    )
    return jsonify({
        'success': True,
        'message': 'Permissions updated',
        'visible_tabs': [tab for tab in visible_tabs.split(',') if tab],
        'can_manage_ai': can_manage_ai,
    }), 200


# ---------------------------------------------------------------------------
# Admin: delete user
# ---------------------------------------------------------------------------

@users_bp.route('/<int:user_id>', methods=['DELETE'])
@require_role('admin')
def delete_user(user_id: int):
    """
    Permanently delete a SuggestArr account.

    Guards:
      - Admins cannot delete their own account.
      - The last active admin cannot be deleted.

    Response (200): { "message": "User deleted" }
    Response (403): { "error": "<guard message>" }
    Response (404): { "error": "User not found" }
    """
    caller_id = _current_user_id()
    if user_id == caller_id:
        return jsonify({"error": "Admins cannot delete their own account"}), 403

    db = DatabaseManager()
    target = db.get_auth_user_by_id(user_id)
    if not target:
        return jsonify({"error": "User not found"}), 404

    if target["role"] == "admin" and db.get_admin_count() <= 1:
        return jsonify({"error": "Cannot delete the last active admin account"}), 403

    db.delete_auth_user(user_id)
    logger.info("Admin %r deleted user id=%d (%r)", g.current_user["username"], user_id, target["username"])
    return jsonify({"message": "User deleted"}), 200

# ---------------------------------------------------------------------------
# Admin: link provider instance to user
# ---------------------------------------------------------------------------

@users_bp.route('/<int:user_id>/link/<provider>', methods=['POST'])
@require_role('admin')
def admin_link_provider(user_id: int, provider: str):
    """
    Admin-force a media server username map for any user profile.

    Request JSON:
      external_user_id   (str)
      external_username  (str)

    Response (200): { "message": "Account linked" }
    """
    if provider not in _VALID_PROVIDERS:
        return jsonify({"error": f"Invalid provider. Must be one of: {', '.join(sorted(_VALID_PROVIDERS))}"}), 400

    data = request.get_json(silent=True) or {}
    external_user_id = (data.get("external_user_id") or "").strip()
    external_username = (data.get("external_username") or "").strip()

    if not external_user_id or not external_username:
        return jsonify({"error": "external_user_id and external_username are required"}), 400

    db = DatabaseManager()
    
    target = db.get_auth_user_by_id(user_id)
    if not target:
        return jsonify({"error": "User not found"}), 404

    # An admin assigning the account is what makes the link trustworthy.
    db.create_user_media_profile(
        user_id, provider, external_user_id, external_username, verified=True
    )
    logger.info("Admin %r linked %s account for user id=%d: %r", g.current_user["username"], provider, user_id, external_username)
    return jsonify({"message": f"{provider.capitalize()} account linked for user"}), 200


# ===========================================================================
# Media profile linking — any authenticated user
# ===========================================================================

# ---------------------------------------------------------------------------
# List linked profiles
# ---------------------------------------------------------------------------

# Chat services a user can be told on when their own requests are ready to watch.
_PERSONAL_FORMATS = ('discord', 'telegram', 'ntfy')


def _public_personal_notification(config):
    """Return the user's settings, defaulting to alerts on for older destinations."""
    return {
        'format': config.get('format'),
        'url': config.get('url'),
        'availability_enabled': config.get('availability_enabled') is not False,
    }


@users_bp.route('/me/notifications', methods=['GET'])
def get_my_notifications():
    """
    Return the current user's notification destination and availability preference.

    Response (200): { format, url, availability_enabled }. Format and URL are null when unset.
    Availability notifications are enabled by default.
    """
    config = DatabaseManager().get_personal_notification(_current_user_id()) or {}
    return jsonify(_public_personal_notification(config)), 200


@users_bp.route('/me/notifications', methods=['PUT'])
@limiter.limit('20 per minute')
def set_my_notifications():
    """
    Save the destination and whether to send notifications when requests are ready to watch.

    Request JSON: { format: 'discord'|'telegram'|'ntfy', url: str, availability_enabled?: bool }
    Omitting availability_enabled keeps the saved preference.

    The same checks as shared webhooks apply (SSRF guard, the administrator's
    destination allowlist); private-network addresses are accepted only from
    administrators, since anyone else could otherwise make the server call
    internal services.
    """
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify({'error': 'Request body must be a JSON object'}), 400
    fmt, url = data.get('format'), data.get('url')
    if fmt not in _PERSONAL_FORMATS:
        return jsonify({'error': f"format must be one of {', '.join(_PERSONAL_FORMATS)}"}), 400
    if not isinstance(url, str) or not url.strip() or len(url) > 500:
        return jsonify({'error': 'url is required (at most 500 characters)'}), 400
    url = url.strip()
    is_admin = g.current_user.get('role') == 'admin'
    config = {'format': fmt, 'url': url, 'allow_private': is_admin}
    if 'availability_enabled' in data:
        enabled = data['availability_enabled']
        if not isinstance(enabled, bool):
            return jsonify({'error': 'availability_enabled must be true or false'}), 400
        config['availability_enabled'] = enabled
    try:
        validate_url(url, allow_private=is_admin)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    target_error = notification_target_error(fmt, url)
    if target_error:
        return jsonify({'error': target_error}), 400
    db = DatabaseManager()
    if not db.is_webhook_destination_allowed(url):
        return jsonify({'error': "This destination is not in the administrator's webhook allowlist."}), 400
    saved = db.set_personal_notification(_current_user_id(), config)
    if saved is None:
        return jsonify({'error': 'User not found'}), 404
    return jsonify(_public_personal_notification(saved)), 200


@users_bp.route('/me/notifications', methods=['DELETE'])
def delete_my_notifications():
    """Stop personal notifications for the current user.

    While rating prompts go to Telegram the writer also switches them off (and invalidates their
    buttons) in the same statement; Discord rating-prompt settings are untouched.
    """
    DatabaseManager().set_personal_notification(_current_user_id(), None)
    return '', 204


def _rating_prompt_blocker(db, user_id, channel, discord):
    """Why rating prompts cannot work for this user yet, or None."""
    if channel == 'discord':
        if not discord_credentials_complete(discord):
            return 'Discord needs the bot token, the application public key and your user id.'
    else:
        config = db.get_personal_notification(user_id) or {}
        if config.get('format') != 'telegram' or not telegram_chat_id(config.get('url')) or not telegram_bot_base(config.get('url')):
            return TELEGRAM_DESTINATION_HINT
    if not identity_for_user(db, user_id, selected_provider(), verified_only=True):
        return 'Link your media server account first.'
    return None


@users_bp.route('/me/rating-prompts', methods=['GET'])
def get_my_rating_prompts():
    """
    Return the current user's rating-prompt settings.

    Response (200): { enabled, delay_hours, series_when, channel, discord: {public_key, user_id, has_token},
    available, reason } where ``reason`` explains why ``available`` is false. The Discord bot
    token is never returned.
    """
    db = DatabaseManager()
    user_id = _current_user_id()
    config = db.get_rating_prompt_config(user_id)
    blocker = _rating_prompt_blocker(db, user_id, config['channel'], config['discord'])
    return jsonify({**db.public_rating_prompt_config(config), 'available': blocker is None, 'reason': blocker}), 200


@users_bp.route('/me/rating-prompts', methods=['PUT'])
@limiter.limit('20 per minute')
def set_my_rating_prompts():
    """
    Turn "ask me to rate what I watched" on or off, and choose where and how long after a play.

    Request JSON: { enabled: bool, delay_hours: int 0-48, channel: 'telegram'|'discord',
    discord: { bot_token?, public_key, user_id }, series_when?: 'library'|'ended' (omitted keeps it) }.
    Discord fields are saved even with
    ``enabled: false`` so setup can happen in steps; an omitted ``bot_token`` keeps the stored one.
    """
    data = request.get_json(silent=True) or {}
    enabled, delay = data.get('enabled'), data.get('delay_hours', 12)
    if not isinstance(enabled, bool):
        return jsonify({'error': 'enabled must be true or false'}), 400
    db = DatabaseManager()
    user_id = _current_user_id()
    channel = data.get('channel', db.get_rating_prompt_config(user_id)['channel'])
    discord = data.get('discord')
    if 'series_when' in data and data['series_when'] not in SERIES_WHEN:
        return jsonify({'error': 'series_when must be library or ended'}), 400
    if enabled and channel == 'telegram':
        blocker = _rating_prompt_blocker(db, user_id, 'telegram', {})
    elif enabled:
        blocker = (None if identity_for_user(db, user_id, selected_provider(), verified_only=True)
                   else 'Link your media server account first.')
    else:
        blocker = None
    if blocker:
        return jsonify({'error': blocker}), 400
    try:
        saved = db.set_rating_prompt_config(user_id, enabled, delay, channel, discord, data.get('series_when'))
    except RatingPromptConfigError as exc:
        logger.warning("Invalid rating prompt configuration for user_id=%s: %s", user_id, exc.user_message)
        return jsonify({'error': exc.user_message}), 400
    return jsonify(db.public_rating_prompt_config(saved)), 200


@users_bp.route('/me/rating-prompts/test', methods=['POST'])
@limiter.limit('5 per minute')
def test_my_rating_prompts():
    """Send a plain test DM through the saved Discord bot, or explain why Discord refused."""
    db = DatabaseManager()
    config = db.get_rating_prompt_config(_current_user_id())
    if config['channel'] != 'discord':
        return jsonify({'error': 'Choose Discord and save its settings first.'}), 400
    ok, reason = send_test_message(db, config)
    if not ok:
        return jsonify({'error': reason}), 400
    return jsonify({'ok': True}), 200


@users_bp.route('/me/notifications/test', methods=['POST'])
@limiter.limit('5 per minute')
def test_my_notifications():
    """Queue a test message to the current user's destination (delivered within a minute)."""
    queued = DatabaseManager().enqueue_personal_notification(
        _current_user_id(), 'personal.test',
        'SuggestArr: notifications for your requests are working.',
    )
    if not queued:
        return jsonify({'error': 'Set a destination first'}), 400
    return jsonify({'queued': True}), 202


@users_bp.route('/me/links', methods=['GET'])
def get_my_links():
    """
    Return the current user's linked external media accounts.

    Access tokens are never included in the response.

    Response (200): list of { id, provider, external_username, created_at }
    """
    db = DatabaseManager()
    links = db.get_user_media_profiles(_current_user_id())
    return jsonify(links), 200


# ---------------------------------------------------------------------------
# List users from the configured media server (Jellyfin / Emby)
# ---------------------------------------------------------------------------

@users_bp.route('/me/link/<provider>/users', methods=['GET'])
def list_provider_users(provider: str):
    """
    Return the user list from the configured Jellyfin or Emby server.

    Uses the admin API token from the application configuration so the
    calling user does not need to supply any credentials.  The frontend
    displays the result in a dropdown so the user can pick their own
    account without entering a password.

    Only 'jellyfin' and 'emby' are supported — Plex uses OAuth.
    Both providers share the same JELLYFIN_API_URL / JELLYFIN_TOKEN config
    keys since they expose the same REST API surface.

    Response (200): list of { id: str, name: str }
    Response (400): { "error": "User listing not supported for <provider>" }
    Response (503): { "error": "Media server not configured" }
    Response (502): { "error": "Could not reach <Provider> server" }
    """
    if provider not in ('jellyfin', 'emby'):
        return jsonify({"error": f"User listing not supported for {provider}"}), 400

    from api_service.services.config_service import ConfigService
    config = ConfigService.get_runtime_config()

    server_url = (config.get('JELLYFIN_API_URL') or "").rstrip("/")
    api_key = config.get('JELLYFIN_TOKEN') or ""

    if not server_url or not api_key:
        return jsonify({"error": "Media server not configured"}), 503

    try:
        server_url = normalize_base_url(server_url)
        resp = http_requests.get(
            f"{server_url}/Users",
            headers={
                "X-Emby-Token": api_key,
                "Authorization": f'MediaBrowser Token="{api_key}"'
                },
            timeout=10,
            allow_private=True,
        )
        resp.raise_for_status()
        users_data = resp.json()
    except Exception as exc:
        logger.error("Failed to list %s users: %s", provider.capitalize(), exc)
        return jsonify({"error": f"Could not reach {provider.capitalize()} server"}), 502

    users = [{"id": u["Id"], "name": u["Name"]} for u in users_data]
    return jsonify(users), 200


# ---------------------------------------------------------------------------
# Unlink a provider
# ---------------------------------------------------------------------------

@users_bp.route('/me/link/<provider>', methods=['DELETE'])
def unlink_provider(provider: str):
    """
    Remove the current user's link to an external media account.

    Response (200): { "message": "Account unlinked" }
    Response (400): { "error": "Invalid provider" }
    Response (404): { "error": "No linked account found for provider" }
    """
    if provider not in _VALID_PROVIDERS:
        return jsonify({"error": f"Invalid provider. Must be one of: {', '.join(sorted(_VALID_PROVIDERS))}"}), 400

    db = DatabaseManager()
    deleted = db.delete_user_media_profile(_current_user_id(), provider)
    if not deleted:
        return jsonify({"error": f"No linked account found for {provider}"}), 404

    logger.info("User id=%d unlinked %s account", _current_user_id(), provider)
    return jsonify({"message": "Account unlinked"}), 200


# ---------------------------------------------------------------------------
# Plex OAuth: start
# ---------------------------------------------------------------------------

@users_bp.route('/me/link/plex/oauth-start', methods=['GET'])
def plex_oauth_start():
    """
    Begin the Plex OAuth device flow.

    Calls plex.tv to generate a one-time PIN and returns the PIN id and
    the Plex auth URL for the frontend to open in a popup/tab.

    Response (200): { "pin_id": <int>, "auth_url": <str> }
    Response (502): { "error": "Could not reach Plex.tv" }
    """
    try:
        resp = http_requests.post(
            "https://plex.tv/api/v2/pins",
            headers={**_plex_headers(), "Content-Type": "application/x-www-form-urlencoded"},
            data={"strong": "true"},
            timeout=10,
        )
        resp.raise_for_status()
        body = resp.json()
    except Exception as exc:
        logger.error("Failed to create Plex PIN: %s", exc)
        return jsonify({"error": "Could not reach Plex.tv"}), 502

    pin_id = body["id"]
    pin_code = body["code"]
    now = time.monotonic()
    for stale in [pin for pin, (_, at) in _issued_plex_pins.items() if now - at > _PLEX_PIN_TTL_S]:
        _issued_plex_pins.pop(stale, None)
    _issued_plex_pins[str(pin_id)] = (_current_user_id(), now)

    from api_service.services.config_service import ConfigService
    client_id = ConfigService.get_runtime_config().get('PLEX_CLIENT_ID')
    auth_url = (
        f"https://app.plex.tv/auth#?"
        f"clientID={client_id}"
        f"&code={pin_code}"
        f"&context%5Bdevice%5D%5Bproduct%5D={_PLEX_PRODUCT}"
    )

    logger.debug("Plex OAuth started: pin_id=%s for user id=%d", pin_id, _current_user_id())
    return jsonify({"pin_id": pin_id, "auth_url": auth_url}), 200


def _reconcile_plex_account_id(db, plex_account_id: str) -> Optional[str]:
    """Map a plex.tv account id onto the id this Plex server uses.

    The server owner is a local account, so their plex.tv id is absent from
    the server's user list and a profile stored under it matches no monitored
    user. When the ids differ, any identity already created under the plex.tv
    id is renamed rather than abandoned, so watch-tracker links made before
    this reconciliation keep working without re-linking.

    :param db: DatabaseManager-like object.
    :param plex_account_id: The plex.tv account id being linked.
    :return: The id to store, or None when nothing may be stored: the caller
        already holds the owner's server id and the owner cannot be verified.
    """
    current_user_id = _current_user_id()
    owner_account_id = get_plex_owner_account_id()
    if owner_account_id is None and any(
        profile["user_id"] == current_user_id
        and str(profile.get("external_user_id")) == PLEX_OWNER_ID
        for profile in db.get_media_profiles_by_provider("plex")
    ):
        logger.warning(
            "Plex server owner unknown; keeping the existing Plex link of user id=%s",
            current_user_id,
        )
        return None

    resolved = canonical_plex_account_id(plex_account_id, owner_account_id)
    if resolved == str(plex_account_id):
        return resolved

    # Links saved earlier may already hold the server id. Sharing it would merge
    # two accounts' requests and watch history, so that is left to an admin.
    for profile in db.get_media_profiles_by_provider("plex"):
        held_by_someone_else = (
            str(profile.get("external_user_id")) == resolved
            and profile["user_id"] != current_user_id
        )
        if held_by_someone_else:
            logger.warning(
                "Plex account %s maps to server id %s, but user id=%s is already "
                "linked to it; storing the plex.tv id instead",
                plex_account_id, resolved, profile["user_id"],
            )
            return str(plex_account_id)

    logger.info(
        "Plex account %s is %s on this server; storing the server id",
        plex_account_id, resolved,
    )
    # The caller's existing profile moves in the same transaction as the
    # identity, so a failure later in the link cannot leave them apart.
    if not db.move_media_user_identity(
        "plex", plex_account_id, resolved, user_id=current_user_id,
    ):
        logger.warning(
            "Could not move Plex identity from %s to existing destination %s; "
            "keeping the Plex.tv id",
            plex_account_id, resolved,
        )
        return str(plex_account_id)
    return resolved


# ---------------------------------------------------------------------------
# Plex OAuth: poll
# ---------------------------------------------------------------------------

@users_bp.route('/me/link/plex/oauth-poll', methods=['POST'])
def plex_oauth_poll():
    """
    Poll plex.tv to check whether the user has authorised the PIN.

    When the PIN has been claimed (authToken is present), validates the token
    by fetching the Plex user profile and stores the link.

    Request JSON:
      pin_id  (int) — the PIN id returned by oauth-start

    Response (200): { "status": "pending" }               — not yet authorised
    Response (200): { "status": "linked", "external_username": <str> }
    Response (400): { "error": "pin_id is required" }
    Response (502): { "error": "Could not reach Plex.tv" }
    Response (503): { "error": "Could not verify the Plex server owner. Please try again." }
    """
    data = request.get_json(silent=True) or {}
    pin_id = data.get("pin_id")
    if not pin_id:
        return jsonify({"error": "pin_id is required"}), 400
    issued = _issued_plex_pins.get(str(pin_id))
    if (not issued or issued[0] != _current_user_id()
            or time.monotonic() - issued[1] > _PLEX_PIN_TTL_S):
        return jsonify({"error": "This Plex sign-in has expired. Please start linking again."}), 400

    try:
        resp = http_requests.get(
            f"https://plex.tv/api/v2/pins/{pin_id}",
            headers=_plex_headers(),
            timeout=10,
        )
        resp.raise_for_status()
        body = resp.json()
    except Exception as exc:
        logger.error("Failed to poll Plex PIN %s: %s", pin_id, exc)
        return jsonify({"error": "Could not reach Plex.tv"}), 502

    auth_token = body.get("authToken")
    if not auth_token:
        return jsonify({"status": "pending"}), 200

    # Token granted — fetch the user's Plex identity.
    try:
        user_resp = http_requests.get(
            "https://plex.tv/api/v2/user",
            headers={**_plex_headers(), "X-Plex-Token": auth_token},
            timeout=10,
        )
        user_resp.raise_for_status()
        user_body = user_resp.json()
    except Exception as exc:
        logger.error("Failed to fetch Plex user info: %s", exc)
        return jsonify({"error": "Could not retrieve Plex user info"}), 502

    plex_account_id = str(user_body.get("id", ""))
    external_username = user_body.get("username") or user_body.get("email") or "unknown"

    db = DatabaseManager()
    external_user_id = _reconcile_plex_account_id(db, plex_account_id)
    if external_user_id is None:
        return jsonify({"error": PLEX_OWNER_UNKNOWN_ERROR}), 503
    db.create_user_media_profile(
        _current_user_id(), "plex", external_user_id, external_username, access_token=auth_token,
        verified=True,
    )
    _issued_plex_pins.pop(str(pin_id), None)
    logger.info(
        "User id=%d linked Plex account: %r (plex_id=%s, stored_id=%s)",
        _current_user_id(), external_username, plex_account_id, external_user_id,
    )
    return jsonify({"status": "linked", "external_username": external_username}), 200
