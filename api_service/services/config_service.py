"""Service layer for configuration export and import.

Handles serialising the full application configuration (DB integrations +
YAML settings) into a portable snapshot and restoring it on import.  All DB
logic lives here; the route layer only calls these two static methods.
"""

import os
from typing import Optional

from api_service.config import config as config_module
from api_service.config.config import (
    INTEGRATION_TO_FLAT,
    get_config_values,
    get_default_values,
    get_timezone,
    invalidate_config_cache,
    load_env_vars,
    save_env_vars,
    validate_cron_times,
    validate_request_backend,
    validate_seer_expiry_settings,
    validate_season_followup_settings,
    validate_llm_settings,
)
from api_service.config.logger_manager import LoggerManager
from api_service.db.database_manager import DatabaseManager
from api_service.services.config_secrets import (
    EXPORT_SENSITIVE_DATA_WARNING,
    REDACTED,
    is_redacted,
    merge_integration_config,
    redact_settings,
    strip_integration_secrets,
)
from api_service.services.integration_sanitizer import sanitize_integration_config
from api_service.services.integration_security import bind_flat_credentials

logger = LoggerManager.get_logger(__name__)

# Schema version emitted in every export and validated on import.
CURRENT_VERSION = 2

# Config-YAML keys that are mirrored into the DB integrations table.
# They are exported under "integrations" (from DB) and must NOT appear in
# "settings" as well, to avoid ambiguity on re-import.
_DB_INTEGRATION_KEYS: frozenset = frozenset({
    'TMDB_API_KEY',
    'JELLYFIN_API_URL',
    'JELLYFIN_TOKEN',
    'SEER_API_URL',
    'SEER_TOKEN',
    'SEER_SESSION_TOKEN',
    'OMDB_API_KEY',
    'MDBLIST_API_KEY',
    'OPENAI_API_KEY',
    'OPENAI_BASE_URL',
    'LLM_MODEL',
    'TRAKT_CLIENT_ID',
    'TRAKT_CLIENT_SECRET',
    'SIMKL_CLIENT_ID',
})

_TRAKT_ACCOUNT_TOKEN_SETTING_KEYS: frozenset = frozenset({
    'TRAKT_ACCESS_TOKEN',
    'TRAKT_REFRESH_TOKEN',
    'TRAKT_EXPIRES_AT',
})

# All valid top-level setting keys (resolved once at module load).
_VALID_SETTING_KEYS: frozenset = (
    frozenset(get_default_values().keys())
    - _DB_INTEGRATION_KEYS
    - _TRAKT_ACCOUNT_TOKEN_SETTING_KEYS
)

_LOG_SECRET_KEY_FRAGMENTS: tuple = ("token", "api_key", "password", "secret")


def _sanitize_integration_config(service: str, config: dict) -> dict:
    """Return a copy of an integration config safe for global storage/export.

    Thin wrapper delegating to the canonical public helper
    :func:`api_service.services.integration_sanitizer.sanitize_integration_config`
    so the Trakt-allowlist logic lives in a single place.
    """
    return sanitize_integration_config(service, config)


def _export_media_users(db: DatabaseManager, *, include_secrets: bool = False) -> list:
    """Serialize media-user identities and per-user Trakt and Simkl data.

    Each provider is serialized independently, so a user linked to only one of
    them still round-trips that link.

    Account metadata and source settings are always included.  When OAuth tokens
    exist, ``oauth_tokens`` is always emitted; secret fields are redacted unless
    ``include_secrets`` is True.
    """
    media_users = []
    for identity in db.get_all_media_user_identities():
        entry = {
            "provider": identity["provider"],
            "external_user_id": identity["external_user_id"],
            "external_username": identity.get("external_username"),
        }
        simkl_entry = _export_simkl_link(db, identity["id"], include_secrets=include_secrets)
        if simkl_entry:
            entry["simkl"] = simkl_entry

        link = db.get_trakt_account_link(identity["id"])
        if not link:
            media_users.append(entry)
            continue

        trakt_entry = {
            "trakt_user_id": link.get("trakt_user_id"),
            "trakt_username": link.get("trakt_username"),
            "token_source": link.get("token_source"),
            "status": link.get("status"),
        }
        tokens = db.get_trakt_oauth_tokens(link["id"])
        if tokens:
            if include_secrets:
                trakt_entry["oauth_tokens"] = {
                    "access_token": tokens["access_token"],
                    "refresh_token": tokens["refresh_token"],
                    "expires_at": tokens.get("expires_at"),
                }
            else:
                trakt_entry["oauth_tokens"] = {
                    "access_token": REDACTED,
                    "refresh_token": REDACTED,
                    "expires_at": None,
                }
        trakt_entry["sources"] = [
            {
                "source_type": source["source_type"],
                "source_key": source["source_key"],
                "list_id": source.get("list_id"),
                "list_slug": source.get("list_slug"),
                "username": source.get("username"),
                "enabled": source.get("enabled", True),
                "use_as_seed": source.get("use_as_seed", True),
                "use_as_exclusion": source.get("use_as_exclusion", True),
            }
            for source in db.get_trakt_sources(identity["id"])
        ]
        entry["trakt"] = trakt_entry
        media_users.append(entry)
    return media_users


def _export_simkl_link(
    db: DatabaseManager, identity_id: int, *, include_secrets: bool = False
) -> Optional[dict]:
    """Serialize one media user's Simkl link, or None when they have none.

    AUTH V2 supplies an access/refresh pair; both are redacted unless a full
    secret-bearing backup was explicitly requested.
    """
    link = db.get_simkl_account_link(identity_id)
    if not link:
        return None

    entry = {
        "simkl_user_id": link.get("simkl_user_id"),
        "simkl_username": link.get("simkl_username"),
        "token_source": link.get("token_source"),
        "status": link.get("status"),
    }
    tokens = db.get_simkl_oauth_tokens(link["id"])
    if tokens:
        entry["oauth_tokens"] = (
            {
                "access_token": tokens["access_token"],
                "refresh_token": tokens.get("refresh_token"),
                "expires_at": tokens.get("expires_at"),
            }
            if include_secrets
            else {"access_token": REDACTED, "refresh_token": REDACTED, "expires_at": None}
        )
    entry["sources"] = [
        {
            "source_type": source["source_type"],
            "source_key": source["source_key"],
            "enabled": source.get("enabled", True),
            "use_as_seed": source.get("use_as_seed", True),
            "use_as_exclusion": source.get("use_as_exclusion", True),
        }
        for source in db.get_simkl_sources(identity_id)
    ]
    return entry


def _import_simkl_link(db: DatabaseManager, identity_id: int, simkl: dict) -> None:
    """Restore one media user's Simkl link from a snapshot.

    The cache is intentionally not exported or restored: it is derived data
    that the next sync rebuilds, and shipping a few hundred watch rows per user
    inside a config snapshot would bloat it for no gain.
    """
    existing = db.get_simkl_account_link(identity_id) or {}
    previous_account = str(existing.get("simkl_user_id") or "")
    new_account = str(simkl.get("simkl_user_id") or "")
    oauth = simkl.get("oauth_tokens")
    access_token = None
    refresh_token = None
    expires_at = None
    token_provided = False
    if isinstance(oauth, dict):
        candidate = oauth.get("access_token")
        if candidate and not is_redacted(candidate):
            access_token = candidate
            refresh_token = oauth.get("refresh_token")
            if is_redacted(refresh_token):
                refresh_token = None
            expires_at = oauth.get("expires_at")
            token_provided = True

    status = simkl.get("status") or "connected"
    if (not existing or previous_account != new_account) and not token_provided:
        status = "needs_reauth"

    persisted = db.persist_simkl_link(
        media_user_identity_id=identity_id,
        simkl_user_id=simkl.get("simkl_user_id"),
        simkl_username=simkl.get("simkl_username"),
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        status=status,
        token_provided=token_provided,
    )
    link_id = persisted["link_id"]
    for source in simkl.get("sources") or []:
        if not isinstance(source, dict):
            continue
        source_type = source.get("source_type")
        source_key = source.get("source_key")
        if not source_type or not source_key:
            continue
        db.upsert_simkl_source(
            media_user_identity_id=identity_id,
            source_type=source_type,
            source_key=source_key,
            enabled=bool(source.get("enabled", True)),
            use_as_seed=bool(source.get("use_as_seed", True)),
            use_as_exclusion=bool(source.get("use_as_exclusion", True)),
        )


def _import_media_users(db: DatabaseManager, media_users: list) -> None:
    """Restore media-user identities and per-user Trakt and Simkl data."""
    for entry in media_users:
        if not isinstance(entry, dict):
            continue
        provider = entry.get("provider")
        external_user_id = entry.get("external_user_id")
        if not provider or external_user_id is None:
            continue

        identity = db.upsert_media_user_identity(
            str(provider), str(external_user_id), entry.get("external_username"),
        )
        simkl = entry.get("simkl")
        if isinstance(simkl, dict):
            _import_simkl_link(db, identity["id"], simkl)

        trakt = entry.get("trakt")
        if not isinstance(trakt, dict):
            continue

        link_id = db.upsert_trakt_account_link(
            media_user_identity_id=identity["id"],
            trakt_user_id=trakt.get("trakt_user_id"),
            trakt_username=trakt.get("trakt_username"),
            token_source=trakt.get("token_source") or "manual_oauth",
            status=trakt.get("status") or "connected",
        )
        oauth = trakt.get("oauth_tokens")
        if isinstance(oauth, dict):
            access_token = oauth.get("access_token")
            refresh_token = oauth.get("refresh_token")
            if (
                access_token and refresh_token
                and not is_redacted(access_token)
                and not is_redacted(refresh_token)
            ):
                db.upsert_trakt_oauth_tokens(
                    link_id=link_id,
                    access_token=access_token,
                    refresh_token=refresh_token,
                    expires_at=oauth.get("expires_at"),
                )
        for source in trakt.get("sources") or []:
            if not isinstance(source, dict):
                continue
            source_type = source.get("source_type")
            source_key = source.get("source_key")
            if not source_type or not source_key:
                continue
            db.upsert_trakt_source(
                media_user_identity_id=identity["id"],
                source_type=source_type,
                source_key=source_key,
                enabled=bool(source.get("enabled", True)),
                use_as_seed=bool(source.get("use_as_seed", True)),
                use_as_exclusion=bool(source.get("use_as_exclusion", True)),
                list_id=source.get("list_id"),
                list_slug=source.get("list_slug"),
                username=source.get("username"),
            )


def _redact_for_log(config: dict) -> dict:
    """Return a copy with secret-like keys redacted for logging."""
    safe = {}
    for key, value in config.items():
        key_lower = str(key).lower()
        if any(fragment in key_lower for fragment in _LOG_SECRET_KEY_FRAGMENTS):
            safe[key] = "***"
        else:
            safe[key] = value
    return safe


class ConfigService:
    """Static service for exporting and importing the full application config.

    No instances needed – all methods are static/class-level.
    """

    @staticmethod
    def get_runtime_config() -> dict:
        """Return the full runtime configuration (YAML + DB integrations merged)."""
        return load_env_vars()

    @staticmethod
    def export_config(*, include_secrets: bool = False) -> dict:
        """Build a configuration snapshot.

        By default, secret values are redacted so the export is safer to share
        for troubleshooting.  Pass ``include_secrets=True`` for a fully
        restorable backup.

        The snapshot has three sections:
        - ``integrations``: per-service credentials from the DB integrations
          table.  Secret fields are redacted unless ``include_secrets`` is True.
        - ``settings``: configuration values from config.yaml, with known
          secret keys redacted by default.
        - ``media_users``: media-user identities with Trakt and Simkl account
          metadata and source settings.  Per-user tokens follow
          ``include_secrets``.

        Args:
            include_secrets: When True, include raw secret values and per-user
                Trakt and Simkl tokens.  Defaults to False.

        Returns:
            dict with keys ``version``, ``integrations``, ``settings``,
            ``media_users``, and optionally ``warnings``.
        """
        db = DatabaseManager()
        integrations = {
            service: _sanitize_integration_config(service, cfg)
            for service, cfg in db.get_all_integrations().items()
        }
        if not include_secrets:
            integrations = {
                service: strip_integration_secrets(cfg)
                for service, cfg in integrations.items()
            }
        logger.info(
            "Config export: collected %d integration(s): %s",
            len(integrations),
            list(integrations.keys()),
        )

        config = load_env_vars()
        settings = {
            k: v
            for k, v in config.items()
            if k in _VALID_SETTING_KEYS
        }
        if not include_secrets:
            settings = redact_settings(settings)

        snapshot = {
            "version": CURRENT_VERSION,
            "integrations": integrations,
            "settings": settings,
            "media_users": _export_media_users(db, include_secrets=include_secrets),
        }
        if include_secrets:
            snapshot["warnings"] = [EXPORT_SENSITIVE_DATA_WARNING]
        return snapshot

    @staticmethod
    def import_config(data: dict) -> None:
        """Restore a configuration snapshot produced by :meth:`export_config`.

        Steps performed:
        1. Validate the ``version`` field.
        2. Upsert each entry in ``integrations`` into the DB integrations table
           (existing rows are updated; new rows are inserted – no table wipe).
        3. Merge ``settings`` into the current config.yaml, restricting to
           known keys and excluding DB-managed integration keys.
        4. Refresh the DB manager so any changed DB connection params take
           effect without a process restart.

        Args:
            data: Parsed JSON body of the import request.

        Raises:
            ValueError: If the version field is missing or unsupported.
        """
        validate_seer_expiry_settings(data.get("settings") or {})
        validate_season_followup_settings(data.get("settings") or {})
        validate_llm_settings(data.get("settings") or {})
        version = data.get("version")
        if version != CURRENT_VERSION:
            raise ValueError(
                f"Unsupported config version: {version!r}. "
                f"Expected {CURRENT_VERSION}."
            )

        db = DatabaseManager()

        binding_config = load_env_vars()
        incoming_settings = dict(data.get('settings') or {})
        # --- 1. Upsert integrations -------------------------------------------
        integrations: dict = data.get("integrations") or {}
        prepared = {}
        for service, service_cfg in integrations.items():
            if not isinstance(service_cfg, dict):
                logger.warning(
                    "Skipping integration '%s': value is not a dict", service
                )
                continue
            service_cfg = _sanitize_integration_config(service, service_cfg)
            existing = db.get_integration(service) or {}
            service_cfg = merge_integration_config(service, service_cfg, existing)
            prepared[service] = service_cfg
            if service == 'seer':
                binding_config = {**binding_config,
                    'SEER_API_URL': existing.get('api_url') or binding_config.get('SEER_API_URL'),
                    'SEER_TOKEN': existing.get('api_key') or binding_config.get('SEER_TOKEN')}
                incoming_settings.update(SEER_API_URL=service_cfg.get('api_url'),
                                         SEER_TOKEN=service_cfg.get('api_key'))

        settings = bind_flat_credentials(incoming_settings, binding_config)

        # Validate the whole prospective configuration before any write.
        current_config = load_env_vars()
        prospective = dict(current_config)
        for key in _VALID_SETTING_KEYS:
            if key in settings and not is_redacted(settings[key]):
                prospective[key] = settings[key]
        for service, service_cfg in prepared.items():
            for field, flat_key in INTEGRATION_TO_FLAT.get(service, {}).items():
                if field in service_cfg:
                    prospective[flat_key] = service_cfg[field]
        if settings:
            validate_cron_times(prospective)
            get_timezone(prospective)
        validate_request_backend({**get_config_values(), **prospective}, current_config)

        # Snapshot what the writes below can change, to restore it if one fails.
        config_snapshot = None
        if os.path.exists(config_module.CONFIG_PATH):
            with open(config_module.CONFIG_PATH, 'r', encoding='utf-8') as config_file:
                config_snapshot = config_file.read()
        previous = {service: db.get_integration(service) for service in prepared}

        try:
            for service, service_cfg in prepared.items():
                # Log non-sensitive fields only.
                safe = _redact_for_log(service_cfg)
                logger.info("Importing integration '%s' %s", service, safe)
                db.set_integration(service, service_cfg)

            # --- 2. Restore settings ------------------------------------------
            if settings:
                with config_module.CONFIG_WRITE_LOCK:
                    current_config = load_env_vars()
                    updated_keys = []
                    for key in _VALID_SETTING_KEYS:
                        if key in settings and not is_redacted(settings[key]):
                            current_config[key] = settings[key]
                            updated_keys.append(key)
                    logger.info("Restoring %d setting key(s) from import", len(updated_keys))
                    save_env_vars(current_config)

            # --- 3. Restore media users (optional) ----------------------------
            media_users = data.get("media_users") or []
            if media_users:
                _import_media_users(db, media_users)
        except Exception:
            # shortcut: media-user rows written by a failed import are not rolled back.
            logger.error("Config import failed; restoring the previous configuration", exc_info=True)
            for service, old_cfg in previous.items():
                if old_cfg is None:
                    db.delete_integration(service)
                else:
                    db.set_integration(service, old_cfg)
            if config_snapshot is not None:
                config_module.replace_config_file(lambda config_file: config_file.write(config_snapshot))
            invalidate_config_cache()
            raise

        # --- 4. Refresh DB config in case DB connection settings changed ------
        db.refresh_config()
        logger.info("Config import completed successfully")
