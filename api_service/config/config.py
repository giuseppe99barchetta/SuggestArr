import errno
import io
import os
import shutil
import tempfile
import yaml
import json
import uuid
import copy
import threading
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from croniter import croniter
from api_service.config.logger_manager import LoggerManager

logger = LoggerManager.get_logger("Config")

# Constants for environment variables
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
CONFIG_PATH = os.path.join(BASE_DIR, 'config', 'config_files', 'config.yaml')

INTEGRATION_TO_FLAT: dict = {
    'tmdb':     {'api_key': 'TMDB_API_KEY'},
    'jellyfin': {'api_url': 'JELLYFIN_API_URL', 'api_key': 'JELLYFIN_TOKEN'},
    'seer':     {'api_url': 'SEER_API_URL', 'api_key': 'SEER_TOKEN',
                 'session_token': 'SEER_SESSION_TOKEN'},
    'omdb':     {'api_key': 'OMDB_API_KEY'},
    'mdblist':  {'api_key': 'MDBLIST_API_KEY'},
    'openai':   {'api_key': 'OPENAI_API_KEY', 'base_url': 'OPENAI_BASE_URL', 'model': 'LLM_MODEL'},
    'trakt':    {'client_id': 'TRAKT_CLIENT_ID', 'client_secret': 'TRAKT_CLIENT_SECRET'},
    # Simkl's PIN flow authenticates with the client id alone; there is no
    # client secret to store.
    'simkl':    {'client_id': 'SIMKL_CLIENT_ID'},
}

_CONFIG_CACHE_LOCK = threading.Lock()
_CONFIG_CACHE: dict | None = None
_CONFIG_GENERATION = 0  # bumped by every invalidation, so a slow load cannot cache what it read before a save
# Held across every read-modify-write of config.yaml: requests run concurrently.
CONFIG_WRITE_LOCK = threading.RLock()


def invalidate_config_cache():
    """Clear in-memory runtime config cache."""
    global _CONFIG_CACHE, _CONFIG_GENERATION
    with _CONFIG_CACHE_LOCK:
        _CONFIG_CACHE = None
        _CONFIG_GENERATION += 1


def _cache_config(config: dict, generation: int):
    """Cache a loaded config, unless the configuration was invalidated while it was being read.

    Args:
        config: The resolved configuration.
        generation: ``_CONFIG_GENERATION`` when the load started.
    """
    global _CONFIG_CACHE
    with _CONFIG_CACHE_LOCK:
        if generation == _CONFIG_GENERATION:
            _CONFIG_CACHE = copy.deepcopy(config)
            LoggerManager.time_zone = get_timezone(config)


def replace_config_file(write):
    """Replace config.yaml in one step: readers see the old or the new file, never half of one.

    Where that is impossible (config.yaml mounted on its own, a folder we cannot write to, or a file whose
    owner we cannot keep) the file is written in place.

    Args:
        write: Callable that writes the new content to the text stream it is given.
    """
    content = io.StringIO()
    write(content)
    target = os.path.realpath(CONFIG_PATH)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    temporary = None
    try:
        fd, temporary = tempfile.mkstemp(dir=os.path.dirname(target), prefix='.config-', suffix='.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as stream:
            stream.write(content.getvalue())
            stream.flush()
            os.fsync(stream.fileno())
        if os.path.exists(target):
            previous = os.stat(target)
            if hasattr(os, 'chown'):  # not on Windows
                os.chown(temporary, previous.st_uid, previous.st_gid)
            shutil.copymode(target, temporary)
        else:
            os.chmod(temporary, 0o644)
        os.replace(temporary, target)
    except OSError as exc:
        in_place = exc.errno in (errno.EBUSY, errno.EACCES, errno.EPERM, errno.EROFS)
        if not in_place or not os.path.exists(target):
            raise
        with open(target, 'w', encoding='utf-8') as stream:
            stream.write(content.getvalue())
    finally:
        if temporary and os.path.exists(temporary):
            os.remove(temporary)


def merge_db_integrations_into_flat(flat: dict, integrations: dict | None = None) -> dict:
    """
    Inject non-empty DB integration values into a flat config dict.

    Args:
        flat: Flat config dictionary (mutated in place).
        integrations: Optional preloaded integrations payload.

    Returns:
        The same ``flat`` dict, for convenience.
    """
    if integrations is None:
        from api_service.db.database_manager import DatabaseManager
        db_instance = getattr(DatabaseManager, '_instance', None)
        if db_instance is not None and not getattr(db_instance, '_initialized', False):
            return flat
        try:
            integrations = DatabaseManager().get_all_integrations()
        except Exception as exc:
            logger.debug("Skipping DB integration merge in load_env_vars: %s", exc)
            return flat

    for service, field_map in INTEGRATION_TO_FLAT.items():
        svc_cfg = integrations.get(service) or {}
        for db_field, flat_key in field_map.items():
            val = svc_cfg.get(db_field)
            if val:
                flat[flat_key] = val
    return flat

def _parse_json_fields(config_data):
    """
    Parse JSON string fields into proper Python objects.
    Some fields might be stored as JSON strings and need to be parsed.

    Args:
        config_data (dict): Configuration dictionary

    Returns:
        dict: Configuration with parsed JSON fields
    """
    # Fields that should be lists/dicts but might be stored as JSON strings
    json_fields = [
        'SELECTED_USERS',
        'JELLYFIN_LIBRARIES',
        'PLEX_LIBRARIES',
        'FILTER_LANGUAGE',
        'FILTER_GENRES_EXCLUDE',
        'FILTER_STREAMING_SERVICES',
        'SEER_ANIME_PROFILE_CONFIG',
        'ARR_PROFILE_CONFIG'
    ]

    for field in json_fields:
        if field in config_data and isinstance(config_data[field], str):
            try:
                # Try to parse as JSON
                parsed_value = json.loads(config_data[field])
                config_data[field] = parsed_value
                logger.debug(f"Parsed {field} from JSON string to {type(parsed_value).__name__}")
            except (json.JSONDecodeError, TypeError):
                # If parsing fails, check if it should be an empty list based on defaults
                default_value = get_default_values().get(field, lambda: None)()
                if isinstance(default_value, list):
                    config_data[field] = []
                    logger.warning(f"Failed to parse {field}, setting to empty list")

    return config_data

def load_env_vars(force_reload: bool = False):
    """
    Load variables from config.yaml merged with DB integration secrets.

    The merged result is cached in memory and invalidated by config/DB writes.
    """
    with _CONFIG_CACHE_LOCK:
        if not force_reload and _CONFIG_CACHE is not None:
            return copy.deepcopy(_CONFIG_CACHE)
        generation = _CONFIG_GENERATION

    if not os.path.exists(CONFIG_PATH):
        # We only try to create the default config if the directory exists,
        # otherwise we just return the defaults to avoid a crash.
        defaults = get_config_values()
        try:
            config_dir = os.path.dirname(CONFIG_PATH)
            if not os.path.exists(config_dir):
                os.makedirs(config_dir, exist_ok=True)
            
            # Simple check to avoid write-spam if multiple threads hit this simultaneously
            if not os.path.exists(CONFIG_PATH):
                logger.warning(f"{CONFIG_PATH} not found. Creating a new one with default values.")
                stored = {k: v for k, v in defaults.items() if v not in [None, '']}
                replace_config_file(lambda f: yaml.safe_dump(stored, f))
        except Exception as e:
            logger.error(f"Failed to create default config file: {e}")
        resolved_config = merge_db_integrations_into_flat(defaults)
        _cache_config(resolved_config, generation)
        return resolved_config

    with open(CONFIG_PATH, 'r', encoding='utf-8') as file:
        config_data = yaml.safe_load(file) or {}
        logger.debug("Correctly loaded stored config.yaml")
        resolved_config = {key: config_data.get(key, default_value()) for key, default_value in get_default_values().items()}
        # Parse JSON string fields
        resolved_config = _parse_json_fields(resolved_config)
        try:
            get_timezone(resolved_config)
        except ValueError:
            logger.warning("Invalid TIMEZONE in config.yaml. Using UTC.")
            resolved_config['TIMEZONE'] = 'UTC'
        resolved_config = _normalize_llm_settings(resolved_config)
        resolved_config = merge_db_integrations_into_flat(resolved_config)
        # Configs created before the setup flag existed are complete when their required values are.
        if 'SETUP_COMPLETED' not in config_data:
            resolved_config['SETUP_COMPLETED'] = is_setup_complete(resolved_config)
        _cache_config(resolved_config, generation)
        return resolved_config


def get_default_values():
    """
    Returns a dictionary of default values for the environment variables.
    """
    logger.debug("Getting default values for environment variables")
    return {
        'TMDB_API_KEY': lambda: '',
        'JELLYFIN_API_URL': lambda: '',
        'JELLYFIN_TOKEN': lambda: '',
        # Browser-facing addresses for links, when the API URL is internal (e.g. a Docker name)
        'JELLYFIN_EXTERNAL_URL': lambda: '',
        'SEER_API_URL': lambda: '',
        'SEER_EXTERNAL_URL': lambda: '',
        'SEER_TOKEN': lambda: '',
        'SEER_USER_NAME': lambda: None,
        'SEER_USER_PSW': lambda: None,
        'SEER_SESSION_TOKEN': lambda: None,
        'MAX_SIMILAR_MOVIE': lambda: '5',
        'MAX_SIMILAR_TV': lambda: '2',
        'CRON_TIMES': lambda: '0 0 * * *',
        'MAX_CONTENT_CHECKS': lambda: '10',
        'SEARCH_SIZE': lambda: '20',
        'JELLYFIN_LIBRARIES': lambda: [],
        'PLEX_TOKEN': lambda: '',
        'PLEX_API_URL': lambda: '',
        'PLEX_CLIENT_ID': lambda: str(uuid.uuid4()),
        'PLEX_LIBRARIES': lambda: [],
        'SELECTED_SERVICE': lambda: '',
        'FILTER_TMDB_THRESHOLD': lambda: None,
        'FILTER_TMDB_MIN_VOTES': lambda: None,
        'FILTER_GENRES_EXCLUDE': lambda: [],
        'HONOR_JELLYSEER_DISCOVERY': lambda: False,
        'FILTER_RELEASE_YEAR': lambda: None,
        'FILTER_INCLUDE_NO_RATING': lambda: True,
        'FILTER_LANGUAGE': lambda: None,
        'FILTER_NUM_SEASONS': lambda: None,
        'REQUEST_FIRST_SEASON_ONLY': lambda: False,
        'SELECTED_USERS': lambda: [],
        'FILTER_STREAMING_SERVICES': lambda: [],
        'FILTER_REGION_PROVIDER': lambda: None,
        'FILTER_MIN_RUNTIME': lambda: None,
        # Include pay-per-view availability (rent/buy) in streaming checks
        # Default: false (only subscription-based flatrate providers are considered)
        'FILTER_INCLUDE_TVOD': lambda: False,
        'SUBPATH': lambda: None,
        'DB_TYPE': lambda: 'sqlite',
        'DB_HOST': lambda: None,
        'DB_PORT': lambda: None,
        'DB_USER': lambda: None,
        'DB_PASSWORD': lambda: None,
        'DB_NAME': lambda: None,
        'EXCLUDE_DOWNLOADED': lambda: True,
        'EXCLUDE_REQUESTED': lambda: True,
        'SETUP_COMPLETED': lambda: False,
        'LOG_LEVEL': lambda: 'INFO',
        'TIMEZONE': lambda: 'UTC',
        'ENABLE_ADVANCED_ALGORITHM': lambda: False,
        'ENABLE_SOCIAL_FEATURES': lambda: False,
        'ENABLE_DEBUG_MODE': lambda: False,
        'ENABLE_PERFORMANCE_MONITORING': lambda: False,
        'ENABLE_VISUAL_EFFECTS': lambda: True,
        'ENABLE_STATIC_BACKGROUND': lambda: False,
        'STATIC_BACKGROUND_COLOR': lambda: '#2E3440',
        'OMDB_API_KEY': lambda: '',
        'MDBLIST_API_KEY': lambda: '',
        'RADARR_API_URL': lambda: '',
        'RADARR_TOKEN': lambda: '',
        'SONARR_API_URL': lambda: '',
        'SONARR_TOKEN': lambda: '',
        'REQUEST_BACKEND': lambda: 'seer',
        'ARR_PROFILE_CONFIG': lambda: {},
        'ARR_TAG_BY_USER': lambda: False,
        'FILTER_RATING_SOURCE': lambda: 'tmdb',
        'FILTER_IMDB_THRESHOLD': lambda: None,
        'FILTER_IMDB_MIN_VOTES': lambda: None,
        'OPENAI_API_KEY': lambda: '',
        'OPENAI_BASE_URL': lambda: '',
        'LLM_MODEL': lambda: 'gpt-4o-mini',
        # Preserve per-flow historic values unless the user explicitly overrides or unsets them.
        'LLM_TEMPERATURE': lambda: 'legacy',
        'LLM_REASONING_EFFORT': lambda: '',
        # Send LLM_REASONING_EFFORT to any OpenAI-compatible provider, not only known OpenAI models.
        'LLM_REASONING_EFFORT_ANY_PROVIDER': lambda: False,
        # Per-request timeout, in seconds, of the LLM calls made by recommendation jobs.
        'LLM_TIMEOUT_SECONDS': lambda: 120,
        'SEARXNG_BASE_URL': lambda: '',
        'TRAKT_CLIENT_ID': lambda: '',
        'TRAKT_CLIENT_SECRET': lambda: '',
        'TRAKT_ACCESS_TOKEN': lambda: '',
        'TRAKT_REFRESH_TOKEN': lambda: '',
        'TRAKT_EXPIRES_AT': lambda: None,
        'TRAKT_SYNC_SEEN_FEEDBACK': lambda: False,
        'SIMKL_CLIENT_ID': lambda: '',
        'FLOPPY_URL': lambda: '',
        'CACHE_TTL': lambda: 24,
        'MAX_CACHE_SIZE': lambda: 100,
        'API_TIMEOUT': lambda: 30,
        'API_RETRIES': lambda: 3,
        'ENABLE_API_CACHING': lambda: True,
        'REQUIRE_REQUEST_APPROVAL': lambda: False,
        'REQUEST_VISIBILITY': lambda: 'all',
        'TMDB_LANGUAGE': lambda: 'en',
        'PAUSE_JOBS_WITH_PENDING_APPROVALS': lambda: False,
        'AUTO_REJECT_APPROVAL_DAYS': lambda: 0,
        'SEER_AUTO_DECLINE_DAYS': lambda: 0,
        'SEER_AUTO_DECLINE_DRY_RUN': lambda: True,
        'REPLACE_REJECTED_REQUESTS': lambda: False,
        'SEASON_FOLLOWUP_ENABLED': lambda: False,
        'SEASON_FOLLOWUP_EPISODES_BEFORE_END': lambda: 2,
        'SEASON_FOLLOWUP_WINDOW_DAYS': lambda: 180,
        'SEASON_FOLLOWUP_ONLY_SUGGESTARR': lambda: False,
        'SEASON_FOLLOWUP_EXCLUDE_TAG': lambda: '',
        # Database connection pool settings
        'DB_MIN_CONNECTIONS': lambda: '2',
        'DB_MAX_CONNECTIONS': lambda: '10',
        'DB_MAX_IDLE_TIME': lambda: '300',
        'DB_MAX_LIFETIME': lambda: '3600',
        'DB_CONNECTION_TIMEOUT': lambda: '30',
        'DB_RETRY_ATTEMPTS': lambda: '3',
        'DB_RETRY_DELAY': lambda: '1.0',
        'SEER_ANIME_PROFILE_CONFIG': lambda: {},
        'SEER_REQUEST_DELAY': lambda: 2,
        'ALLOW_REGISTRATION': lambda: False,
        'REGISTRATION_DEFAULT_TABS': lambda: 'requests,jobs,profile',
        'AUTH_MODE': lambda: 'enabled',
        'AUTH_TRUSTED_CIDRS': lambda: '127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128,fc00::/7',
        'AUTH_TRUSTED_PROXY_CIDRS': lambda: '',
        'AUTH_BYPASS_USERNAME': lambda: 'local_admin',
        'AUTH_TRUSTED_HEADER': lambda: 'X-Forwarded-User',
        'AUTH_TRUSTED_HEADER_AUTO_CREATE': lambda: True,
    }

def get_config_values():
    """
    Executes the lambdas and returns the actual values for JSON serialization.
    """
    logger.debug("Resolving default values for configuration")
    default_values = get_default_values()
    resolved_values = {key: value() if callable(value) else value for key, value in default_values.items()}
    logger.debug(f"Resolved configuration values: {resolved_values}")
    return resolved_values

def validate_seer_expiry_settings(config_data):
    days = config_data.get('SEER_AUTO_DECLINE_DAYS', 0)
    if type(days) is not int or not 0 <= days <= 365:
        raise ValueError('SEER_AUTO_DECLINE_DAYS must be an integer between 0 and 365')
    if not isinstance(config_data.get('SEER_AUTO_DECLINE_DRY_RUN', True), bool):
        raise ValueError('SEER_AUTO_DECLINE_DRY_RUN must be a boolean')
    if not isinstance(config_data.get('REPLACE_REJECTED_REQUESTS', False), bool):
        raise ValueError('REPLACE_REJECTED_REQUESTS must be a boolean')



def validate_season_followup_settings(config_data):
    """Reject invalid next-season follow-up settings.

    :raises ValueError: With a user-facing message when a value is out of range.
    """
    for key in ('SEASON_FOLLOWUP_ENABLED', 'SEASON_FOLLOWUP_ONLY_SUGGESTARR'):
        if not isinstance(config_data.get(key, False), bool):
            raise ValueError(f'{key} must be a boolean')
    episodes = config_data.get('SEASON_FOLLOWUP_EPISODES_BEFORE_END', 2)
    if type(episodes) is not int or not 0 <= episodes <= 100:
        raise ValueError('SEASON_FOLLOWUP_EPISODES_BEFORE_END must be an integer between 0 and 100')
    days = config_data.get('SEASON_FOLLOWUP_WINDOW_DAYS', 180)
    if type(days) is not int or not 1 <= days <= 3650:
        raise ValueError('SEASON_FOLLOWUP_WINDOW_DAYS must be an integer between 1 and 3650')
    season_followup_exclude_label(config_data.get('SEASON_FOLLOWUP_EXCLUDE_TAG', ''))


LLM_TIMEOUT_RANGE = (30, 600)


def _llm_timeout_valid(value):
    """Return whether ``value`` is an allowed ``LLM_TIMEOUT_SECONDS`` (an int, bools excluded)."""
    return type(value) is int and LLM_TIMEOUT_RANGE[0] <= value <= LLM_TIMEOUT_RANGE[1]


def validate_llm_settings(config_data):
    """Reject invalid LLM reasoning-effort switch and job timeout values.

    :param config_data: Settings being saved or imported; missing keys are not checked.
    :raises ValueError: With a user-facing message when a value is invalid.
    """
    if not isinstance(config_data.get('LLM_REASONING_EFFORT_ANY_PROVIDER', False), bool):
        raise ValueError('LLM_REASONING_EFFORT_ANY_PROVIDER must be a boolean')
    if not _llm_timeout_valid(config_data.get('LLM_TIMEOUT_SECONDS', 120)):
        low, high = LLM_TIMEOUT_RANGE
        raise ValueError(f'LLM_TIMEOUT_SECONDS must be an integer between {low} and {high}')


def _normalize_llm_settings(config_data):
    """Replace hand-edited invalid LLM settings in config.yaml by their defaults.

    The save path validates the merged config, so without this a bad value typed into config.yaml
    would block every later save, including unrelated sections and imports that omit the key.

    :param config_data: Loaded configuration, changed in place.
    :return: The same dict.
    """
    if not isinstance(config_data.get('LLM_REASONING_EFFORT_ANY_PROVIDER'), bool):
        logger.warning('Invalid LLM_REASONING_EFFORT_ANY_PROVIDER=%r in config.yaml; using false.',
                       config_data.get('LLM_REASONING_EFFORT_ANY_PROVIDER'))
        config_data['LLM_REASONING_EFFORT_ANY_PROVIDER'] = False
    if not _llm_timeout_valid(config_data.get('LLM_TIMEOUT_SECONDS')):
        logger.warning('Invalid LLM_TIMEOUT_SECONDS=%r in config.yaml; using 120.',
                       config_data.get('LLM_TIMEOUT_SECONDS'))
        config_data['LLM_TIMEOUT_SECONDS'] = 120
    return config_data


def season_followup_exclude_label(value):
    """Return the Sonarr tag label the season follow-up skips, or '' when the setting is off.

    Shared by settings validation and the job, since config.yaml can also be edited by hand.

    :param value: Raw ``SEASON_FOLLOWUP_EXCLUDE_TAG`` value; None or '' means off.
    :return: The normalized tag label (``No_Prefetch`` -> ``no-prefetch``).
    :raises ValueError: When the value is not a string, is too long, or has no letter or digit.
    """
    from api_service.services.arr.arr_client import arr_tag_label  # avoid an import cycle

    if value is None or value == '':
        return ''
    if not isinstance(value, str) or len(value) > 64:
        raise ValueError('SEASON_FOLLOWUP_EXCLUDE_TAG must be text of at most 64 characters')
    label = arr_tag_label(value)
    if not label:
        raise ValueError('SEASON_FOLLOWUP_EXCLUDE_TAG must contain a letter or a digit')
    return label

REQUEST_BACKENDS = ('seer', 'arr', 'both')
# Keys whose change can invalidate the active request backend's prerequisites.
_SEER_PREREQ_KEYS = ('SEER_API_URL', 'SEER_TOKEN')
_ARR_PREREQ_KEYS = ('RADARR_API_URL', 'RADARR_TOKEN', 'SONARR_API_URL', 'SONARR_TOKEN', 'ARR_PROFILE_CONFIG')
_BACKEND_PREREQ_KEYS = {'seer': _SEER_PREREQ_KEYS, 'arr': _ARR_PREREQ_KEYS, 'both': _SEER_PREREQ_KEYS + _ARR_PREREQ_KEYS}
# service -> (URL key, token key, media type it serves)
ARR_INSTANCES = {'radarr': ('RADARR_API_URL', 'RADARR_TOKEN', 'movie'),
                 'sonarr': ('SONARR_API_URL', 'SONARR_TOKEN', 'tv')}


def get_request_backend(config_data):
    """Return the configured request backend; a missing or empty value means 'seer'."""
    return (config_data or {}).get('REQUEST_BACKEND') or 'seer'


def arr_default_profile(config_data, media_type):
    """Return the default ``{profileId, rootFolder, ...}`` for a media type, or None when incomplete."""
    profiles = (config_data or {}).get('ARR_PROFILE_CONFIG')
    profile = profiles.get(f'default_{media_type}') if isinstance(profiles, dict) else None
    if isinstance(profile, dict) and profile.get('profileId') and profile.get('rootFolder'):
        return profile
    return None


def validate_request_backend(new_config, current_config=None):
    """Reject a request-backend configuration that could not deliver requests.

    An invalid backend value is always rejected. Prerequisites are checked only
    when the backend itself changes, or when a key that feeds the active backend
    changes after setup is complete. "Changed" is decided by comparing values
    with ``current_config``, not by key presence, so a full settings form that
    resubmits unchanged fields never triggers validation (an existing install
    without Seer keeps saving unrelated settings).

    :param new_config: Prospective effective configuration.
    :param current_config: Configuration currently in force (None means empty).
    :raises ValueError: With a user-facing message when the configuration is invalid.
    """
    def norm(value):
        return value or None

    current_config = current_config or {}
    backend = get_request_backend(new_config)
    if backend not in REQUEST_BACKENDS:
        raise ValueError(f"REQUEST_BACKEND must be one of: {', '.join(REQUEST_BACKENDS)}")
    explicit = backend != get_request_backend(current_config)
    prereq_changed = new_config.get('SETUP_COMPLETED') is True and any(
        norm(new_config.get(key)) != norm(current_config.get(key)) for key in _BACKEND_PREREQ_KEYS[backend])
    if not (explicit or prereq_changed):
        return

    if backend in ('seer', 'both') and not (new_config.get('SEER_API_URL') and new_config.get('SEER_TOKEN')):
        raise ValueError('Seer URL and API key are required for this request backend.')
    if backend == 'seer':
        return
    instances = [(service, media_type) for service, (url_key, token_key, media_type) in ARR_INSTANCES.items()
                 if new_config.get(url_key) and new_config.get(token_key)]
    if not instances:
        raise ValueError('Configure at least one Radarr or Sonarr instance (URL and API key).')
    if backend == 'arr':
        for service, media_type in instances:
            if not arr_default_profile(new_config, media_type):
                raise ValueError(f'Choose a default quality profile and root folder for {service.capitalize()}.')


def get_timezone(config_data=None) -> ZoneInfo:
    """Resolve the installation's IANA timezone, validating a supplied config before saving."""
    config = load_env_vars() if config_data is None else config_data
    name = config.get('TIMEZONE', 'UTC')
    try:
        if not isinstance(name, str) or name in ('localtime', 'posixrules') or name.startswith(('posix/', 'right/')):
            raise ValueError
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError, OSError):
        raise ValueError("Choose a valid IANA timezone such as UTC or America/Los_Angeles.") from None


def validate_cron_times(config_data):
    """Raise ValueError when ``CRON_TIMES`` is neither a known preset nor a valid cron expression."""
    cron_times = config_data.get('CRON_TIMES', '0 0 * * *')
    valid_presets = {'daily', 'weekly', 'every_12h', 'every_6h', 'every_hour'}
    if cron_times not in valid_presets and not croniter.is_valid(cron_times):
        logger.error("Invalid cron time provided.")
        raise ValueError("Invalid cron time provided.")


def save_env_vars(config_data):
    """
    Save environment variables from the web interface to the config.yaml file.
    Also validates cron times and updates them if needed.
    """
    validate_seer_expiry_settings(config_data)
    validate_season_followup_settings(config_data)
    validate_llm_settings(config_data)
    # Keys missing from the payload are stored as their defaults, so validate that effective view.
    validate_request_backend({**get_config_values(), **config_data}, load_env_vars())
    from api_service.utils.ssrf_guard import normalize_base_url
    config_data = dict(config_data)
    for key in ('PLEX_API_URL', 'JELLYFIN_API_URL', 'SEER_API_URL', 'JELLYFIN_EXTERNAL_URL', 'SEER_EXTERNAL_URL',
                'RADARR_API_URL', 'SONARR_API_URL', 'FLOPPY_URL'):
        if config_data.get(key):
            config_data[key] = normalize_base_url(config_data[key])
    logger.debug("Saving environment variables to config.yaml")
    validate_cron_times(config_data)
    get_timezone(config_data)

    try:
        # Prepare environment variables to be saved
        env_vars = {
            key: value for key, value in {
                key: config_data.get(key, default_value()) for key, default_value in get_default_values().items()
            }.items() if value not in [None, ''] or key in ('AUTH_TRUSTED_CIDRS', 'AUTH_TRUSTED_PROXY_CIDRS')
        }

        with CONFIG_WRITE_LOCK:
            replace_config_file(lambda f: yaml.safe_dump(env_vars, f))
            invalidate_config_cache()
        logger.debug(f"Environment variables saved; total keys: {len(env_vars)}")

    except Exception as e:
        logger.error(f"Error saving environment variables: {e}")
        raise


def clear_env_vars():
    """
    Remove environment variables from memory and delete the config.yaml file if it exists.
    """
    logger.debug("Clearing environment variables and deleting config.yaml if it exists")
    # Delete the config.yaml file if it exists
    if os.path.exists(CONFIG_PATH):
        try:
            os.remove(CONFIG_PATH)
            logger.info("Configuration cleared successfully.")
            invalidate_config_cache()
        except OSError as e:
            logger.error(f"Error deleting {CONFIG_PATH}: {e}")

def save_session_token(token):
    """Save session token of Seer client."""
    logger.debug("Saving session token")
    with CONFIG_WRITE_LOCK:
        with open(CONFIG_PATH, 'r', encoding='utf-8') as file:
            config_data = yaml.safe_load(file) or {}
        config_data['SEER_SESSION_TOKEN'] = token
        replace_config_file(lambda f: yaml.safe_dump(config_data, f))
        invalidate_config_cache()
    logger.debug("Session token saved successfully")

def get_config_sections():
    """
    Returns a dictionary of configuration sections and their associated keys.
    """
    return {
        'services': ['TMDB_API_KEY', 'OMDB_API_KEY', 'MDBLIST_API_KEY', 'SELECTED_SERVICE', 'PLEX_TOKEN', 'PLEX_API_URL', 'PLEX_CLIENT_ID',
                    'PLEX_LIBRARIES', 'JELLYFIN_API_URL', 'JELLYFIN_EXTERNAL_URL', 'JELLYFIN_TOKEN', 'JELLYFIN_LIBRARIES',
                    'SEER_API_URL', 'SEER_EXTERNAL_URL', 'SEER_TOKEN', 'SEER_USER_NAME', 'SEER_USER_PSW',
                    'SEER_SESSION_TOKEN', 'SEER_ANIME_PROFILE_CONFIG', 'SEER_REQUEST_DELAY',
                    'TRAKT_CLIENT_ID', 'TRAKT_CLIENT_SECRET', 'TRAKT_ACCESS_TOKEN',
                    'TRAKT_REFRESH_TOKEN', 'TRAKT_EXPIRES_AT', 'TRAKT_SYNC_SEEN_FEEDBACK',
                    'SIMKL_CLIENT_ID', 'FLOPPY_URL', 'RADARR_API_URL', 'RADARR_TOKEN', 'SONARR_API_URL', 'SONARR_TOKEN',
                    'REQUEST_BACKEND', 'ARR_PROFILE_CONFIG', 'ARR_TAG_BY_USER',
                    'SELECTED_USERS'],
        'database': ['DB_TYPE', 'DB_HOST', 'DB_PORT', 'DB_USER', 'DB_PASSWORD', 'DB_NAME',
                    'DB_MIN_CONNECTIONS', 'DB_MAX_CONNECTIONS', 'DB_MAX_IDLE_TIME', 
                    'DB_MAX_LIFETIME', 'DB_CONNECTION_TIMEOUT', 'DB_RETRY_ATTEMPTS', 'DB_RETRY_DELAY'],
        'content_filters': ['FILTER_RATING_SOURCE', 'FILTER_TMDB_THRESHOLD', 'FILTER_TMDB_MIN_VOTES',
                           'FILTER_IMDB_THRESHOLD', 'FILTER_IMDB_MIN_VOTES', 'FILTER_GENRES_EXCLUDE',
                           'HONOR_JELLYSEER_DISCOVERY', 'FILTER_RELEASE_YEAR', 'FILTER_INCLUDE_NO_RATING',
                           'FILTER_LANGUAGE', 'FILTER_NUM_SEASONS', 'FILTER_STREAMING_SERVICES',
                           'FILTER_REGION_PROVIDER', 'EXCLUDE_DOWNLOADED', 'EXCLUDE_REQUESTED',
                           'FILTER_MIN_RUNTIME', 'FILTER_INCLUDE_TVOD', 'REQUEST_FIRST_SEASON_ONLY'],
        'advanced': ['SELECTED_USERS', 'LOG_LEVEL', 'TIMEZONE',
                     'ENABLE_ADVANCED_ALGORITHM', 'ENABLE_SOCIAL_FEATURES',
                     'ENABLE_DEBUG_MODE', 'ENABLE_PERFORMANCE_MONITORING', 'ENABLE_VISUAL_EFFECTS',
                     'ENABLE_STATIC_BACKGROUND', 'STATIC_BACKGROUND_COLOR',
                     'CACHE_TTL', 'MAX_CACHE_SIZE', 'API_TIMEOUT', 'API_RETRIES',
                     'ENABLE_API_CACHING', 'REQUIRE_REQUEST_APPROVAL', 'REQUEST_VISIBILITY', 'TMDB_LANGUAGE',
                     'PAUSE_JOBS_WITH_PENDING_APPROVALS', 'AUTO_REJECT_APPROVAL_DAYS',
                     'SEER_AUTO_DECLINE_DAYS', 'SEER_AUTO_DECLINE_DRY_RUN',
                     'REPLACE_REJECTED_REQUESTS',
                     'SEASON_FOLLOWUP_ENABLED', 'SEASON_FOLLOWUP_EPISODES_BEFORE_END',
                     'SEASON_FOLLOWUP_WINDOW_DAYS', 'SEASON_FOLLOWUP_ONLY_SUGGESTARR',
                     'SEASON_FOLLOWUP_EXCLUDE_TAG',
                     'OPENAI_API_KEY', 'OPENAI_BASE_URL',
                     'LLM_MODEL', 'LLM_TEMPERATURE', 'LLM_REASONING_EFFORT', 'LLM_REASONING_EFFORT_ANY_PROVIDER',
                     'LLM_TIMEOUT_SECONDS', 'SEARXNG_BASE_URL',
                     'SUBPATH', 'ALLOW_REGISTRATION', 'REGISTRATION_DEFAULT_TABS',
                     'AUTH_MODE', 'AUTH_TRUSTED_CIDRS', 'AUTH_TRUSTED_PROXY_CIDRS', 'AUTH_BYPASS_USERNAME',
                     'AUTH_TRUSTED_HEADER', 'AUTH_TRUSTED_HEADER_AUTO_CREATE']
    }

def get_config_section(section_name):
    """
    Retrieve a specific configuration section.

    Args:
        section_name (str): Name of the section to retrieve

    Returns:
        dict: Configuration values for the requested section
    """
    sections = get_config_sections()
    if section_name not in sections:
        raise ValueError(f"Unknown configuration section: {section_name}")

    config = load_env_vars()
    section_keys = sections[section_name]

    return {key: config.get(key) for key in section_keys}

def save_config_section(section_name, section_data):
    """
    Save a specific configuration section.

    Args:
        section_name (str): Name of the section to save
        section_data (dict): Configuration values for the section
    """
    sections = get_config_sections()
    if section_name not in sections:
        raise ValueError(f"Unknown configuration section: {section_name}")

    with CONFIG_WRITE_LOCK:
        # Load current configuration
        current_config = load_env_vars()

        # Update only the section-specific keys
        section_keys = sections[section_name]
        for key in section_keys:
            if key in section_data:
                current_config[key] = section_data[key]

        # Special handling for setup completion
        if section_name in ['services', 'database']:
            # Check if essential setup is completed
            if is_setup_complete(current_config):
                current_config['SETUP_COMPLETED'] = True

        # Save the updated configuration
        save_env_vars(current_config)

_DB_TYPE_ALIASES = {'mariadb': 'mysql', 'postgresql': 'postgres', 'pg': 'postgres'}


def normalize_db_type(value) -> str:
    """Return the canonical database type: lower case, with MariaDB and PostgreSQL spellings folded.

    Every query branch tests for ``sqlite``, ``postgres`` or ``mysql`` only, so a differently spelled
    ``DB_TYPE`` (``MySQL``, ``mariadb``, ``postgresql``) must be folded once, here.

    :param value: Raw ``DB_TYPE`` setting (may be empty or None).
    :return: ``sqlite``, ``postgres`` or ``mysql`` (an unknown value is returned lower-cased and rejected later).
    """
    text = str(value or 'sqlite').strip().lower()
    return _DB_TYPE_ALIASES.get(text, text)


def is_setup_complete(config_data=None):
    """
    Check if essential setup configuration is complete.

    Args:
        config_data (dict, optional): Configuration data to check. If None, loads from file.

    Returns:
        bool: True if essential setup is complete
    """
    if config_data is None:
        config_data = load_env_vars()

    # Check essential configurations
    essential_checks = [
        config_data.get('TMDB_API_KEY'),  # TMDB API key is required
        config_data.get('SELECTED_SERVICE'),  # Media service selection
    ]

    # Service-specific checks
    service = config_data.get('SELECTED_SERVICE')
    if service == 'plex':
        essential_checks.extend([
            config_data.get('PLEX_TOKEN'),
            config_data.get('PLEX_API_URL'),
        ])
    elif service in ('jellyfin', 'emby'):
        essential_checks.extend([
            config_data.get('JELLYFIN_API_URL'),
            config_data.get('JELLYFIN_TOKEN'),
        ])

    # Database check (always required)
    db_type = normalize_db_type(config_data.get('DB_TYPE'))
    if db_type != 'sqlite':
        essential_checks.extend([
            config_data.get('DB_HOST'),
            config_data.get('DB_PORT'),
            config_data.get('DB_USER'),
            config_data.get('DB_PASSWORD'),
            config_data.get('DB_NAME')
        ])

    # Consider setup complete if all essential fields are filled
    return all(essential_checks)
