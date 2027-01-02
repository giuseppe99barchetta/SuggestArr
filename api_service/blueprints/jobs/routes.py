""" API routes for managing jobs (discover and recommendation).
Provides CRUD operations and job execution endpoints.
"""
import threading
import traceback
from flask import Blueprint, jsonify, request, g

from api_service.auth.limiter import limiter
from api_service.auth.middleware import require_role, require_tab
from api_service.config.config import get_request_backend, load_env_vars
from api_service.config.logger_manager import LoggerManager
from api_service.db.job_repository import JobRepository
from api_service.utils import request_scope
from api_service.jobs.job_manager import JobManager
from api_service.jobs.list_import_automation import ListImportAutomation, execute_list_import_job, validate_list_job
from api_service.services.public_lists import PublicListError, build_list_client
from api_service.services.config_service import ConfigService
from api_service.services.filter_normalization import validate_country_codes
from api_service.services.llm.llm_service import MAX_JOB_CONTEXT_CHARS
from api_service.db.list_import_repository import ListImportRepository, public_import_state
from api_service.db.recap_repository import watch_provider
from api_service.jobs.one_time_list_import import start_import
from api_service.jobs.discover_automation import DiscoverAutomation, execute_discover_job
from api_service.jobs.recommendation_automation import RecommendationAutomation, execute_recommendation_job
from api_service.jobs.trakt_recommendations_automation import (
    TraktRecommendationsAutomation,
    execute_trakt_recommendations_job,
)
from api_service.utils.asyncio_loop import run_coroutine_sync
from api_service.utils.request_profiles import (
    validate_request_profiles,
    validate_request_profiles_with_arr,
    validate_request_profiles_with_seer,
)

logger = LoggerManager.get_logger("JobsRoute")
jobs_bp = Blueprint('jobs', __name__)
jobs_bp.strict_slashes = False

_run_all_lock = threading.Lock()
_run_all_running = False


def run_async(coro):
    """
    Run an async coroutine synchronously.
    Drains pending cleanup tasks before closing the per-invocation event loop.
    """
    return run_coroutine_sync(coro, logger)


def _localize_preview(items):
    """
    Show dry-run items in the reader's display language, like the request lists.

    Best effort: any failure keeps the default-language items, so a preview
    never fails because of localization.

    Args:
        items: Dry-run item dicts (tmdb_id, media_type, title, overview), changed in place.

    Returns:
        list: The same items.
    """
    if not items:
        return items
    try:
        from api_service.blueprints.automation.routes import _localize
        from api_service.db.database_manager import DatabaseManager
        _localize(DatabaseManager(), (items, [('tmdb_id', 'media_type', 'title', 'overview')]))
    except Exception as exc:
        logger.warning("Preview localization skipped: %s", exc)
    return items


def _validate_request_limits(data):
    """Normalise the optional per-user automation guardrails."""
    def whole(value):
        # int() alone would turn true into 1 and -0.5 into 0; only whole numbers or their strings pass.
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError
        return int(value)

    try:
        for field in ('max_requests_per_user', 'max_pending_approvals_per_user'):
            if field in data:
                data[field] = whole(data[field])
                if not 0 <= data[field] <= 1000:
                    raise ValueError
        if 'request_limit_window_hours' in data:
            data['request_limit_window_hours'] = whole(data['request_limit_window_hours'])
            if not 1 <= data['request_limit_window_hours'] <= 24 * 365:
                raise ValueError
    except (TypeError, ValueError):
        raise ValueError(
            'max_requests_per_user and max_pending_approvals_per_user must be between 0 and 1000 and '
            'request_limit_window_hours must be between 1 and 8760'
        )


def _validate_llm_context(data):
    """Check the optional AI taste description stored in a job's filters.

    The prompt builder truncates it anyway; this keeps what the API stores in line
    with the 2,000-character cap the job form enforces.

    :param data: Request payload of a job create or update.
    :raises ValueError: When ``filters.llm_context`` is not a string or is too long.
    """
    filters = data.get('filters')
    if not isinstance(filters, dict) or filters.get('llm_context') is None:
        return
    context = filters['llm_context']
    if not isinstance(context, str) or len(context) > MAX_JOB_CONTEXT_CHARS:
        raise ValueError(f'filters.llm_context must be text of at most {MAX_JOB_CONTEXT_CHARS:,} characters')


_SCANNING_JOB_TYPES = ('recommendation', 'trakt_recommendations')

# Actions of the Jobs page; reads and suggestion decisions (Requests page) stay open.
_JOBS_PAGE_ENDPOINTS = {
    'jobs.create_job', 'jobs.update_job', 'jobs.delete_job', 'jobs.toggle_job',
    'jobs.run_job_now', 'jobs.dry_run_job', 'jobs.verify_public_list',
    'jobs.preview_public_list', 'jobs.resume_public_list_import',
}


@jobs_bp.before_request
def require_jobs_page():
    """Refuse Jobs-page actions to users the admin did not give that page."""
    is_import_start = request.endpoint == 'jobs.import_public_list_once' and request.method == 'POST'
    if request.endpoint in _JOBS_PAGE_ENDPOINTS or is_import_start:
        return require_tab('jobs')
    return None


def _foreign_user_ids_error(job_type, user_ids, current_user, require_link=False):
    """
    Keep a regular user's job on their own linked media accounts.

    Args:
        job_type: Effective job type after the create/update.
        user_ids: Effective media-user ids the job will scan.
        current_user: The caller (``g.current_user``).
        require_link: True on creation, where a job without a linked account
            could never scan anything.

    Returns:
        (message, status) when the job is not allowed, otherwise None.
    """
    if job_type not in _SCANNING_JOB_TYPES or not current_user or current_user.get('role') == 'admin':
        return None
    from api_service.db.database_manager import DatabaseManager
    own = request_scope.linked_media_user_ids(DatabaseManager(), current_user)
    if require_link and not own:
        return 'Link your media server account in your profile before creating this job.', 400
    if any(str(uid) not in own for uid in (user_ids or [])):
        return 'Jobs can only use your own linked media account.', 403
    return None


def _history_limit(default: int) -> int:
    """
    Read the ``limit`` query parameter for history lists, clamped to 1..500.

    A negative LIMIT means "no limit" on SQLite and is an error on PostgreSQL/MySQL.

    Args:
        default: Value used when the parameter is missing or not a number.

    Returns:
        int: The clamped limit.
    """
    return min(max(request.args.get('limit', default, type=int), 1), 500)


def _schedule_error(schedule_type, schedule_value):
    """
    Check that a schedule can be turned into a trigger before it is saved.

    An invalid schedule must be refused here: ``JobManager.schedule_job`` removes
    the old trigger before it parses the new one, so saving it would silently stop the job.

    Args:
        schedule_type: 'preset' or 'cron'.
        schedule_value: Preset name or cron expression.

    Returns:
        str | None: An error message, or None when the schedule is valid.
    """
    if schedule_type not in ('preset', 'cron'):
        return 'schedule_type must be "preset" or "cron"'
    if not isinstance(schedule_value, str) or not schedule_value.strip():
        return 'schedule_value must be a non-empty string'
    if JobManager.get_instance()._create_trigger(schedule_type, schedule_value) is None:
        return 'Invalid schedule'
    return None


def get_job_manager() -> JobManager:
    """
    Get the JobManager instance and ensure it's configured.

    Returns:
        Configured JobManager instance.
    """
    manager = JobManager.get_instance()
    # Ensure both executors are registered
    if 'discover' not in manager._job_executors:
        manager.set_job_executor(execute_discover_job, job_type='discover')
    if 'recommendation' not in manager._job_executors:
        manager.set_job_executor(execute_recommendation_job, job_type='recommendation')
    if 'trakt_recommendations' not in manager._job_executors:
        manager.set_job_executor(execute_trakt_recommendations_job, job_type='trakt_recommendations')
    if 'list_import' not in manager._job_executors:
        manager.set_job_executor(execute_list_import_job, job_type='list_import')
    return manager


def _validate_job_profiles(profiles):
    """Check job request profiles against the backend that will use them.

    Seer-shape profiles (with serverId) are checked against Seer, Radarr/Sonarr-shape ones against
    Radarr/Sonarr with direct delivery. The other shape is ignored by the active backend, so it is
    neither checked (that service may not be configured) nor altered.
    """
    env = ConfigService.get_runtime_config()
    if get_request_backend(env) == 'arr':
        validate_request_profiles_with_arr(profiles, env)
    else:
        validate_request_profiles_with_seer(profiles)



@jobs_bp.route('/lists/verify', methods=['POST'])
@limiter.limit('10 per minute')
def verify_public_list():
    if not getattr(g, 'current_user', None):
        return jsonify({'status': 'error', 'message': 'Authentication required.'}), 401
    data = request.get_json(silent=True) or {}
    try:
        async def verify():
            client = build_list_client(data, ConfigService.get_runtime_config())
            async with client:
                return await client.public_list_info(data.get('list_url'))
        info = run_async(verify())
        return jsonify({'status': 'success', 'data': info}), 200
    except PublicListError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 400
    except Exception:
        logger.error('Public list verification failed.')
        return jsonify({'status': 'error', 'message': 'Could not verify the public list.'}), 502


COUNTRY_FILTER_KEYS = ('with_origin_country', 'without_origin_country')


def _validate_country_filters(filters):
    """Check a job's filters object and normalise its country-of-origin lists in place.

    :param filters: The ``filters`` value sent by the client.
    :return: A fixed error message, or ``None`` when the filters are valid.
    """
    if not isinstance(filters, dict):
        return 'filters must be an object'
    for key in COUNTRY_FILTER_KEYS:
        if key in filters:
            try:
                filters[key] = validate_country_codes(filters[key], key)
            except ValueError:
                return f'{key} must be a list of two-letter country codes'
    return None


def _list_import_config(data):
    if not isinstance(data, dict):
        raise PublicListError('List settings must be an object.')
    config = {key: data[key] for key in ('filters', 'media_type', 'delivery_mode', 'seer_identity_mode', 'request_profiles') if key in data}
    config.setdefault('media_type', 'both')
    config.setdefault('delivery_mode', 'inherit')
    config.setdefault('seer_identity_mode', 'technical_user')
    validate_list_job(config)
    country_error = _validate_country_filters(config['filters'])
    if country_error:
        raise PublicListError(country_error)
    if config['media_type'] not in ('movie', 'tv', 'both'):
        raise PublicListError('Select movies, TV shows or both.')
    if config['delivery_mode'] not in ('inherit', 'automatic', 'manual'):
        raise PublicListError('Invalid delivery mode.')
    if config['seer_identity_mode'] not in ('matching_user', 'technical_user', 'admin_user'):
        raise PublicListError('Invalid Seer identity.')
    if config['seer_identity_mode'] == 'admin_user' and g.current_user.get('role') != 'admin':
        raise PublicListError('Admin Seer identity requires an administrator.')
    try:
        config['request_profiles'] = validate_request_profiles(config.get('request_profiles'))
        _validate_job_profiles(config['request_profiles'])
    except ValueError as exc:
        raise PublicListError(str(exc)) from None
    return config


@jobs_bp.route('/lists/preview', methods=['POST'])
@limiter.limit('10 per minute')
def preview_public_list():
    if not getattr(g, 'current_user', None):
        return jsonify({'status': 'error', 'message': 'Authentication required.'}), 401
    automation = None
    try:
        data = request.get_json(silent=True)
        config = _list_import_config(data)
        offset = data.get('offset', 0)
        if type(offset) is not int or not 0 <= offset <= 10000000:
            raise PublicListError('Invalid list offset.')
        owner_id = int(g.current_user['id'])
        async def preview():
            nonlocal automation
            automation = await ListImportAutomation.from_config(config, owner_id, dry_run=True)
            automation.SCAN_LIMIT = 100
            return await automation.run(dry_run=True, start_offset=offset)
        result = run_async(preview())
        if not result.success:
            return jsonify({'status': 'error', 'message': result.error_message}), 502
        return jsonify({'status': 'success', 'items': _localize_preview(result.dry_run_items or []),
                        'scanned_count': result.results_count, 'next_offset': automation.next_offset,
                        'has_more': not automation.scan_complete}), 200
    except PublicListError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 400
    except Exception:
        logger.error('Public list preview failed.')
        return jsonify({'status': 'error', 'message': 'Could not preview the list.'}), 502


@jobs_bp.route('/lists/import', methods=['GET', 'POST'])
@limiter.limit('10 per minute', methods=['POST'])
def import_public_list_once():
    user = getattr(g, 'current_user', None)
    if not user:
        return jsonify({'status': 'error', 'message': 'Authentication required.'}), 401
    owner_id = int(user['id'])
    repository = ListImportRepository()
    if request.method == 'GET':
        return jsonify({'status': 'success', 'data': public_import_state(repository.get(owner_id))}), 200
    try:
        config = _list_import_config(request.get_json(silent=True))
        # Fail before reserving an import when the shared provider credentials are missing.
        build_list_client(config['filters'], ConfigService.get_runtime_config())
        run_id = repository.reserve(owner_id, config)
        if not run_id:
            return jsonify({'status': 'error', 'message': 'You already have an import in progress.'}), 409
        state = public_import_state(repository.get(owner_id, run_id))
        start_import(owner_id, run_id)
        return jsonify({'status': 'success', 'data': state}), 202
    except PublicListError as exc:
        return jsonify({'status': 'error', 'message': str(exc)}), 400


@jobs_bp.route('/lists/import/<run_id>/resume', methods=['POST'])
@limiter.limit('5 per minute')
def resume_public_list_import(run_id):
    user = getattr(g, 'current_user', None)
    if not user:
        return jsonify({'status': 'error', 'message': 'Authentication required.'}), 401
    owner_id = int(user['id'])
    run = ListImportRepository().get(owner_id, run_id)
    if not run:
        return jsonify({'status': 'error', 'message': 'Import not found.'}), 404
    if public_import_state(run)['status'] not in ('failed', 'interrupted'):
        return jsonify({'status': 'error', 'message': 'This import cannot be resumed.'}), 409
    start_import(owner_id, run_id)
    return jsonify({'status': 'success'}), 202


@jobs_bp.route('', methods=['GET'])
def get_jobs():
    """
    Get all discover jobs.
    
    Admin users see all jobs.
    Normal users only see jobs they own (where owner_id matches their user ID).

    Returns:
        JSON list of all jobs.
    """
    try:
        repository = JobRepository()
        jobs = repository.get_all_jobs()
        
        # Apply RBAC: non-admin users only see their own jobs
        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            jobs = [job for job in jobs if job.get('owner_id') == user_id]

        # Add next run time from scheduler
        manager = get_job_manager()
        scheduled = {j['id']: j['next_run'] for j in manager.get_scheduled_jobs()}

        for job in jobs:
            scheduler_id = f"discover_job_{job['id']}"
            job['next_run'] = scheduled.get(scheduler_id)

        env_vars = load_env_vars()
        # Hit rate needs a media server that reports plays; without one "watched" is unknown.
        watch_tracking = watch_provider(env_vars) is not None
        from api_service.db.database_manager import DatabaseManager
        watch_stats = DatabaseManager().get_job_watch_stats() if watch_tracking else {}
        for job in jobs:
            job['stats'] = watch_stats.get(job['id'], {'requested': 0, 'watched': 0}) if watch_tracking else None

        return jsonify({
            'status': 'success',
            'jobs': jobs,
            'request_approval_default': env_vars.get('REQUIRE_REQUEST_APPROVAL', False),
            'request_backend': get_request_backend(env_vars),
            'approval_pause_default': env_vars.get('PAUSE_JOBS_WITH_PENDING_APPROVALS', False) is True,
        }), 200
    except Exception as e:
        logger.error(f"Error retrieving jobs: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/suggestions', methods=['GET'])
def get_suggestions():
    status = request.args.get('status', 'awaiting_approval')
    if status not in ('awaiting_approval', 'queued', 'submitting', 'submitted', 'rejected', 'failed'):
        return jsonify({'status': 'error', 'message': 'Invalid status'}), 400
    try:
        page = max(1, int(request.args.get('page', 1)))
        per_page = min(100, max(1, int(request.args.get('per_page', 24))))
    except ValueError:
        return jsonify({'status': 'error', 'message': 'Invalid pagination'}), 400
    db = JobRepository().db
    scope = request_scope.suggestion_scope(db, g.current_user, load_env_vars())
    items, total = db.list_suggestions(
        scope.owner_id, status, request.args.get('search', '').strip()[:100], page, per_page, 'all',
        scope.media_user_ids, include_unassigned=scope.include_unassigned)
    return jsonify({'status': 'success', 'items': items, 'total': total,
                    'page': page, 'pages': max(1, (total + per_page - 1) // per_page)}), 200


@jobs_bp.route('/suggestions/approve', methods=['POST'])
@limiter.limit("20 per minute")
def approve_suggestions():
    return _decide_suggestions(True)


@jobs_bp.route('/suggestions/blacklist', methods=['POST'])
@limiter.limit("20 per minute")
def blacklist_suggestions():
    return _decide_suggestions(False, blacklist=True)


@jobs_bp.route('/suggestions/reject', methods=['POST'])
@limiter.limit("20 per minute")
def reject_suggestions():
    return _decide_suggestions(False)


@jobs_bp.route('/suggestions/retry', methods=['POST'])
@limiter.limit("20 per minute")
def retry_suggestions():
    data = request.get_json(silent=True) or {}
    ids = data.get('ids')
    if not isinstance(ids, list) or not ids or len(ids) > 100 or any(not isinstance(item, int) for item in ids):
        return jsonify({'status': 'error', 'message': 'ids must contain 1 to 100 integers'}), 400
    db = JobRepository().db
    scope = request_scope.suggestion_scope(db, g.current_user, load_env_vars())
    changed = db.retry_suggestions(ids, scope.owner_id, scope.include_unassigned)
    return jsonify({'status': 'success', 'updated': changed}), 200


@jobs_bp.route('/suggestions/blacklist', methods=['GET'])
@require_role('admin')
def get_suggestion_blacklist():
    return jsonify({'status': 'success', 'items': JobRepository().db.list_blacklist()}), 200


@jobs_bp.route('/suggestions/blacklist/<media_type>/<tmdb_id>', methods=['DELETE'])
@require_role('admin')
def restore_blacklisted_suggestion(media_type, tmdb_id):
    if media_type not in ('movie', 'tv'):
        return jsonify({'status': 'error', 'message': 'Invalid media type'}), 400
    removed = JobRepository().db.remove_blacklist(tmdb_id, media_type)
    return jsonify({'status': 'success', 'removed': removed}), 200


def _decide_suggestions(approve, blacklist=False):
    data = request.get_json(silent=True) or {}
    ids = data.get('ids')
    if not isinstance(ids, list) or not ids or len(ids) > 100 or any(not isinstance(item, int) for item in ids):
        return jsonify({'status': 'error', 'message': 'ids must contain 1 to 100 integers'}), 400
    db = JobRepository().db
    scope = request_scope.suggestion_scope(db, g.current_user, load_env_vars())
    changed = db.decide_suggestions(ids, scope.owner_id, int(g.current_user['id']), approve, blacklist,
                                    include_unassigned=scope.include_unassigned,
                                    is_admin=g.current_user.get('role') == 'admin')
    return jsonify({'status': 'success', 'updated': changed}), 200


@jobs_bp.route('/<int:job_id>', methods=['GET'])
def get_job(job_id: int):
    """
    Get a single discover job by ID.
    
    Admin users can view any job.
    Normal users can only view jobs they own.

    Args:
        job_id: ID of the job to retrieve.

    Returns:
        JSON job object or 404 if not found (or not owned by current user).
    """
    try:
        repository = JobRepository()
        job = repository.get_job(job_id)

        if not job:
            return jsonify({'status': 'error', 'message': 'Job not found'}), 404
        
        # Apply RBAC: non-admin users can only see their own jobs
        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            if job.get('owner_id') != user_id:
                # Return 404 to avoid leaking existence of jobs
                return jsonify({'status': 'error', 'message': 'Job not found'}), 404

        # Add next run time from scheduler
        manager = get_job_manager()
        scheduled = manager.get_scheduled_jobs()
        scheduler_id = f"discover_job_{job_id}"

        for s in scheduled:
            if s['id'] == scheduler_id:
                job['next_run'] = s['next_run']
                break

        return jsonify({'status': 'success', 'job': job}), 200
    except Exception as e:
        logger.error(f"Error retrieving job {job_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('', methods=['POST'])
def create_job():
    """
    Create a new job (discover or recommendation) for the authenticated user.

    Ownership model:
        - owner_id is always set from g.current_user['id'].
        - Clients cannot choose or override owner_id.
        - Admin users can still manage any job after creation.

    Request body:
        - name: Job name (required)
        - job_type: 'discover' or 'recommendation' (optional, default 'discover')
        - media_type: 'movie', 'tv', or 'both' (required)
        - filters: Dictionary of filters (required)
        - schedule_type: 'preset' or 'cron' (required)
        - schedule_value: Schedule value (required)
        - max_results: Maximum results (optional, default 20)
        - user_ids: List of user IDs for recommendation jobs (optional)
        - enabled: Whether job is enabled (optional, default true)

    Returns:
        JSON with created job ID.
    """
    try:
        data = request.get_json()

        # Validate required fields
        required = ['name', 'media_type', 'filters', 'schedule_type', 'schedule_value']
        missing = [f for f in required if f not in data]
        if missing:
            return jsonify({
                'status': 'error',
                'message': f'Missing required fields: {", ".join(missing)}'
            }), 400
        country_error = _validate_country_filters(data['filters'])
        if country_error:
            return jsonify({'status': 'error', 'message': country_error}), 400

        # Set default job_type
        job_type = data.get('job_type', 'discover')
        if job_type not in ['discover', 'recommendation', 'trakt_recommendations', 'list_import']:
            return jsonify({
                'status': 'error',
                'message': 'job_type must be one of: discover, recommendation, trakt_recommendations, list_import'
            }), 400
        data['job_type'] = job_type
        if job_type == 'list_import':
            try:
                validate_list_job(data)
            except PublicListError as exc:
                return jsonify({'status': 'error', 'message': str(exc)}), 400
        delivery_mode = data.get('delivery_mode', 'inherit')
        if delivery_mode not in ('inherit', 'automatic', 'manual'):
            return jsonify({'status': 'error', 'message': 'delivery_mode must be inherit, automatic or manual'}), 400
        data['delivery_mode'] = delivery_mode
        approval_pause_mode = data.get('approval_pause_mode', 'inherit')
        if approval_pause_mode not in ('inherit', 'always', 'never'):
            return jsonify({'status': 'error', 'message': 'approval_pause_mode must be inherit, always or never'}), 400
        data['approval_pause_mode'] = approval_pause_mode
        try:
            data['request_profiles'] = validate_request_profiles(data.get('request_profiles'))
            _validate_job_profiles(data['request_profiles'])
        except ValueError as exc:
            return jsonify({'status': 'error', 'message': str(exc)}), 400
        identity_mode = data.get('seer_identity_mode', 'technical_user')
        if identity_mode not in ('matching_user', 'technical_user', 'admin_user'):
            return jsonify({'status': 'error', 'message': 'Invalid seer_identity_mode'}), 400
        if identity_mode == 'admin_user' and getattr(g, 'current_user', {}).get('role') != 'admin':
            return jsonify({'status': 'error', 'message': 'admin_user identity requires an admin job owner'}), 403
        try:
            data['unwatched_suggestion_days'] = int(data.get('unwatched_suggestion_days', 7))
            if data['unwatched_suggestion_days'] < 1:
                raise ValueError
        except (TypeError, ValueError):
            return jsonify({'status': 'error', 'message': 'unwatched_suggestion_days must be a positive integer'}), 400
        try:
            _validate_request_limits(data)
            _validate_llm_context(data)
        except ValueError as exc:
            return jsonify({'status': 'error', 'message': str(exc)}), 400
        
        # Set owner_id from current user - never allow client to override
        current_user = getattr(g, 'current_user', None)
        if current_user:
            data['owner_id'] = int(current_user['id'])
        else:
            # Fallback: should not happen on protected routes
            data['owner_id'] = None
        data.pop('is_system', None)  # only the application itself creates system jobs

        # Validate media_type
        valid_media_types = ['movie', 'tv'] if job_type == 'discover' else ['movie', 'tv', 'both']
        if data['media_type'] not in valid_media_types:
            return jsonify({
                'status': 'error',
                'message': f'media_type must be one of: {", ".join(valid_media_types)}'
            }), 400

        if job_type == 'trakt_recommendations' and len(data.get('user_ids') or []) != 1:
            return jsonify({
                'status': 'error',
                'message': 'Trakt recommendations jobs require exactly one linked media user'
            }), 400

        scope_error = _foreign_user_ids_error(job_type, data.get('user_ids'), current_user, require_link=True)
        if scope_error:
            return jsonify({'status': 'error', 'message': scope_error[0]}), scope_error[1]

        schedule_error = _schedule_error(data['schedule_type'], data['schedule_value'])
        if schedule_error:
            return jsonify({'status': 'error', 'message': schedule_error}), 400

        # Create job
        repository = JobRepository()
        job_id = repository.create_job(data)

        # Schedule job if enabled
        if data.get('enabled', True):
            job = repository.get_job(job_id)
            manager = get_job_manager()
            manager.start()
            manager.schedule_job(job)

        logger.info(f"Created {job_type} job: {data['name']} (ID: {job_id})")
        return jsonify({'status': 'success', 'job_id': job_id}), 201

    except Exception as e:
        logger.error(f"Error creating job: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/<int:job_id>', methods=['PUT'])
def update_job(job_id: int):
    """
    Update an existing discover job.
    
    Admin users can update any job.
    Normal users can only update jobs they own.

    Args:
        job_id: ID of the job to update.

    Request body:
        Any job fields to update.

    Returns:
        JSON success status.
    """
    try:
        data = request.get_json()
        repository = JobRepository()

        # Check job exists
        existing = repository.get_job(job_id)
        if not existing:
            return jsonify({'status': 'error', 'message': 'Job not found'}), 404
        
        # Apply RBAC: non-admin users can only update their own jobs
        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            if existing.get('owner_id') != user_id:
                return jsonify({'status': 'error', 'message': 'Insufficient permissions'}), 403

        if 'filters' in data:
            country_error = _validate_country_filters(data['filters'])
            if country_error:
                return jsonify({'status': 'error', 'message': country_error}), 400

        # Validate job_type if provided
        job_type = data.get('job_type', existing.get('job_type', 'discover'))
        if 'request_profiles' in data:
            try:
                data['request_profiles'] = validate_request_profiles(data['request_profiles'])
                _validate_job_profiles(data['request_profiles'])
            except ValueError as exc:
                return jsonify({'status': 'error', 'message': str(exc)}), 400
        if 'delivery_mode' in data and data['delivery_mode'] not in ('inherit', 'automatic', 'manual'):
            return jsonify({'status': 'error', 'message': 'delivery_mode must be inherit, automatic or manual'}), 400
        if 'approval_pause_mode' in data and data['approval_pause_mode'] not in ('inherit', 'always', 'never'):
            return jsonify({'status': 'error', 'message': 'approval_pause_mode must be inherit, always or never'}), 400
        if 'seer_identity_mode' in data:
            if data['seer_identity_mode'] not in ('matching_user', 'technical_user', 'admin_user'):
                return jsonify({'status': 'error', 'message': 'Invalid seer_identity_mode'}), 400
            if data['seer_identity_mode'] == 'admin_user' and current_user.get('role') != 'admin':
                return jsonify({'status': 'error', 'message': 'admin_user identity requires an admin job owner'}), 403
        if 'unwatched_suggestion_days' in data:
            try:
                data['unwatched_suggestion_days'] = int(data['unwatched_suggestion_days'])
                if data['unwatched_suggestion_days'] < 1:
                    raise ValueError
            except (TypeError, ValueError):
                return jsonify({'status': 'error', 'message': 'unwatched_suggestion_days must be a positive integer'}), 400
        try:
            _validate_request_limits(data)
            _validate_llm_context(data)
        except ValueError as exc:
            return jsonify({'status': 'error', 'message': str(exc)}), 400
        if 'job_type' in data and job_type not in ['discover', 'recommendation', 'trakt_recommendations', 'list_import']:
            return jsonify({
                'status': 'error',
                'message': 'job_type must be one of: discover, recommendation, trakt_recommendations, list_import'
            }), 400

        if job_type == 'list_import':
            merged = {**existing, **data}
            try:
                validate_list_job(merged)
            except PublicListError as exc:
                return jsonify({'status': 'error', 'message': str(exc)}), 400
            data.update({key: merged[key] for key in ('max_results', 'user_ids', 'prevent_suggestions_if_unwatched')})

        # Validate media_type if provided
        valid_media_types = ['movie', 'tv'] if job_type == 'discover' else ['movie', 'tv', 'both']
        if 'media_type' in data and data['media_type'] not in valid_media_types:
            return jsonify({
                'status': 'error',
                'message': f'media_type must be one of: {", ".join(valid_media_types)}'
            }), 400

        if job_type == 'trakt_recommendations':
            user_ids = data.get('user_ids', existing.get('user_ids') or [])
            if len(user_ids) != 1:
                return jsonify({
                    'status': 'error',
                    'message': 'Trakt recommendations jobs require exactly one linked media user'
                }), 400

        scope_error = _foreign_user_ids_error(
            job_type, data.get('user_ids', existing.get('user_ids')), current_user,
        )
        if scope_error:
            return jsonify({'status': 'error', 'message': scope_error[0]}), scope_error[1]

        if 'schedule_type' in data or 'schedule_value' in data:
            schedule_error = _schedule_error(
                data.get('schedule_type', existing.get('schedule_type')),
                data.get('schedule_value', existing.get('schedule_value')),
            )
            if schedule_error:
                return jsonify({'status': 'error', 'message': schedule_error}), 400

        # Update job
        updated = repository.update_job(job_id, data)

        if updated:
            # Reschedule job
            job = repository.get_job(job_id)
            manager = get_job_manager()
            manager.start()

            if job['enabled']:
                manager.schedule_job(job)
            else:
                manager.unschedule_job(job_id)

            logger.info(f"Updated job: {job_id}")
            return jsonify({'status': 'success', 'message': 'Job updated'}), 200
        else:
            return jsonify({'status': 'error', 'message': 'Update failed'}), 500

    except Exception as e:
        logger.error(f"Error updating job {job_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/<int:job_id>', methods=['DELETE'])
def delete_job(job_id: int):
    """
    Delete a discover job.
    
    Admin users can delete any job.
    Normal users can only delete jobs they own.

    Args:
        job_id: ID of the job to delete.

    Returns:
        JSON success status.
    """
    try:
        repository = JobRepository()

        # Check job exists
        existing = repository.get_job(job_id)
        if not existing:
            return jsonify({'status': 'error', 'message': 'Job not found'}), 404
        
        # Apply RBAC: non-admin users can only delete their own jobs
        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            if existing.get('owner_id') != user_id:
                return jsonify({'status': 'error', 'message': 'Insufficient permissions'}), 403

        # Unschedule first
        manager = get_job_manager()
        manager.unschedule_job(job_id)

        # Delete job (history is deleted via CASCADE)
        deleted = repository.delete_job(job_id)

        if deleted:
            logger.info(f"Deleted discover job: {job_id}")
            return jsonify({'status': 'success', 'message': 'Job deleted'}), 200
        else:
            return jsonify({'status': 'error', 'message': 'Delete failed'}), 500

    except Exception as e:
        logger.error(f"Error deleting job {job_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/<int:job_id>/toggle', methods=['POST'])
def toggle_job(job_id: int):
    """
    Toggle a discover job's enabled status.
    
    Admin users can toggle any job.
    Normal users can only toggle jobs they own.

    Args:
        job_id: ID of the job to toggle.

    Returns:
        JSON with new enabled status.
    """
    try:
        repository = JobRepository()

        # Check job exists
        job = repository.get_job(job_id)
        if not job:
            return jsonify({'status': 'error', 'message': 'Job not found'}), 404
        
        # Apply RBAC: non-admin users can only toggle their own jobs
        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            if job.get('owner_id') != user_id:
                return jsonify({'status': 'error', 'message': 'Insufficient permissions'}), 403

        # Toggle enabled status
        new_enabled = not job['enabled']
        repository.toggle_job(job_id, new_enabled)

        # Update scheduler
        manager = get_job_manager()
        manager.start()

        if new_enabled:
            job['enabled'] = True
            manager.schedule_job(job)
        else:
            manager.unschedule_job(job_id)

        logger.info(f"Toggled job {job_id} to enabled={new_enabled}")
        return jsonify({
            'status': 'success',
            'enabled': new_enabled,
            'message': f'Job {"enabled" if new_enabled else "disabled"}'
        }), 200

    except Exception as e:
        logger.error(f"Error toggling job {job_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


def _wants_force() -> bool:
    """True when the caller asked to skip the pauses (``?force=true`` or ``{"force": true}``)."""
    if request.args.get('force', '').lower() in ('1', 'true', 'yes'):
        return True
    body = request.get_json(silent=True)
    return isinstance(body, dict) and body.get('force') is True


@jobs_bp.route('/<int:job_id>/run', methods=['POST'])
@limiter.limit("5 per minute")
def run_job_now(job_id: int):
    """
    Execute a job immediately, with the same rules as a scheduled run.

    The pauses (approvals waiting, Seer/Radarr/Sonarr queue, unwatched suggestions) apply, and so does
    the one-run-at-a-time rule. ``force`` ("Run anyway") skips the pauses only.

    Admin users can run any job.
    Normal users can only run jobs they own.

    Args:
        job_id: ID of the job to run.

    Returns:
        JSON with execution result, ``paused`` (with the reason) when a pause applies and force was not
        given, or 409 when the job is already running.
    """
    try:
        repository = JobRepository()

        # Check job exists
        job = repository.get_job(job_id)
        if not job:
            return jsonify({'status': 'error', 'message': 'Job not found'}), 404

        # Apply RBAC: non-admin users can only run their own jobs
        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            if job.get('owner_id') != user_id:
                return jsonify({'status': 'error', 'message': 'Insufficient permissions'}), 403

        job_type = job.get('job_type', 'discover')
        force = _wants_force()
        logger.info(f"Running {job_type} job {job_id} immediately (force={force})")

        manager = get_job_manager()
        if not manager.try_reserve(job_id):
            return jsonify({'status': 'busy', 'message': 'This job is already running.'}), 409
        # The reservation is released by _execute_job, whatever the outcome.
        try:
            exec_id = repository.log_execution_start(job_id)
        except Exception:
            manager.release(job_id)
            raise
        report = manager._execute_job(job_id, execution_id=exec_id, force=force, reserved=True)

        if report['status'] == 'skipped':
            reason = report.get('reason') or 'a pause applies'
            return jsonify({
                'status': 'paused',
                'reason': reason,
                'message': f'Job paused: {reason}.',
                'results_count': 0,
                'requested_count': 0,
                'run_id': exec_id,
            }), 200
        if report['status'] == 'completed' and report.get('success'):
            return jsonify({
                'status': 'success',
                'message': 'Job executed successfully',
                'results_count': report['results_count'],
                'requested_count': report['requested_count'],
                'run_id': exec_id,
            }), 200
        return jsonify({
            'status': 'error',
            'message': report.get('error_message') or report.get('reason') or 'Job execution failed'
        }), 500

    except Exception as e:
        logger.error(f"Error running job {job_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/<int:job_id>/dry-run', methods=['POST'])
@limiter.limit("10 per minute")
def dry_run_job(job_id: int):
    """
    Simulate job execution without making actual requests to download clients.

    Runs the full pipeline — provider checks, TMDb discovery/recommendations,
    all configured filters — but skips enqueueing to Seer. No history entry
    is written.
    
    Admin users can dry-run any job.
    Normal users can only dry-run jobs they own.

    Args:
        job_id: ID of the job to preview.

    Returns:
        JSON with the list of media items that would have been requested.
    """
    try:
        repository = JobRepository()

        job = repository.get_job(job_id)
        if not job:
            return jsonify({'status': 'error', 'message': 'Job not found'}), 404
        
        # Apply RBAC: non-admin users can only dry-run their own jobs
        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            if job.get('owner_id') != user_id:
                return jsonify({'status': 'error', 'message': 'Insufficient permissions'}), 403

        job_type = job.get('job_type', 'discover')
        logger.info(f"Dry-run for {job_type} job {job_id} ({job.get('name', '')})")

        async def _run():
            if job_type == 'recommendation':
                automation = await RecommendationAutomation.create(job_id, dry_run=True)
            elif job_type == 'trakt_recommendations':
                automation = await TraktRecommendationsAutomation.create(job_id, dry_run=True)
            elif job_type == 'list_import':
                automation = await ListImportAutomation.create(job_id, dry_run=True)
            else:
                automation = await DiscoverAutomation.create(job_id)
            return await automation.run(dry_run=True)

        result = run_async(_run())

        if result.success:
            return jsonify({
                'status': 'success',
                'dry_run': True,
                'items_count': result.results_count,
                'items': _localize_preview(result.dry_run_items or []),
            }), 200
        else:
            return jsonify({
                'status': 'error',
                'message': result.error_message or 'Dry run failed',
            }), 500

    except Exception as e:
        logger.error(f"Error during dry-run for job {job_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


def _run_all_jobs_in_background(force: bool = False):
    """
    Run all enabled jobs sequentially in a background thread, with the same rules as a scheduled run.
    Each job is executed with its own event loop to avoid conflicts; a job already running is skipped.

    Args:
        force: Skip the pauses ("Run anyway") for every job.
    """
    global _run_all_running
    try:
        repository = JobRepository()
        manager = get_job_manager()
        jobs = [j for j in repository.get_all_jobs() if j.get('enabled', True)]
        logger.info(f"Force run all: executing {len(jobs)} job(s)")

        for job in jobs:
            job_id = job['id']
            try:
                logger.info(f"Force run all: starting {job.get('job_type', 'discover')} job {job_id} ({job.get('name', '')})")
                report = manager._execute_job(job_id, force=force)
                logger.info(f"Force run all: job {job_id} {report.get('status')}")
            except Exception as e:
                logger.error(f"Force run all: error in job {job_id}: {e}", exc_info=True)

        logger.info("Force run all: finished")
    finally:
        with _run_all_lock:
            _run_all_running = False


@jobs_bp.route('/run-all', methods=['POST'])
@require_role('admin')
@limiter.limit("5 per minute")
def run_all_jobs():
    """
    Execute all enabled jobs immediately in a background thread.
    Returns immediately (202) while jobs run asynchronously.

    Returns:
        JSON with status and number of jobs started, or 409 if already running,
        or 404 if no enabled jobs exist.
    """
    global _run_all_running
    with _run_all_lock:
        if _run_all_running:
            return jsonify({'status': 'busy', 'message': 'A force run is already in progress.'}), 409
        _run_all_running = True

    started = False
    try:
        jobs = [j for j in JobRepository().get_all_jobs() if j.get('enabled', True)]
        if not jobs:
            return jsonify({'status': 'error', 'message': 'No enabled jobs found.'}), 404

        manager = get_job_manager()
        # Snapshot at request time of the jobs already running; each job is still reserved when its turn comes,
        # so one that finishes meanwhile may run and one that starts meanwhile is skipped.
        busy_jobs = [j['id'] for j in jobs if manager.is_running(j['id'])]
        threading.Thread(target=_run_all_jobs_in_background, kwargs={'force': _wants_force()}, daemon=True).start()
        started = True
    finally:
        if not started:  # the thread resets the flag once it runs
            with _run_all_lock:
                _run_all_running = False

    return jsonify({
        'status': 'success',
        'message': f'Running {len(jobs) - len(busy_jobs)} job(s) in the background.',
        'jobs_count': len(jobs),
        'busy_jobs': busy_jobs,
    }), 202


@jobs_bp.route('/<int:job_id>/history', methods=['GET'])
def get_job_history(job_id: int):
    """
    Get execution history for a specific job.

    Args:
        job_id: ID of the job.

    Query params:
        - limit: Maximum records to return (default 50).

    Returns:
        JSON list of execution history records.
    """
    try:
        repository = JobRepository()

        # Check job exists
        job = repository.get_job(job_id)
        if not job:
            return jsonify({'status': 'error', 'message': 'Job not found'}), 404

        current_user = getattr(g, 'current_user', None)
        if current_user and current_user.get('role') != 'admin':
            user_id = int(current_user['id'])
            if job.get('owner_id') != user_id:
                return jsonify({'status': 'error', 'message': 'Job not found'}), 404

        limit = _history_limit(50)
        history = repository.get_job_history(job_id, limit)

        return jsonify({
            'status': 'success',
            'job_name': job['name'],
            'history': history
        }), 200

    except Exception as e:
        logger.error(f"Error retrieving history for job {job_id}: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/history', methods=['GET'])
def get_all_history():
    """
    Get recent execution history across all jobs.

    Query params:
        - limit: Maximum records to return (default 100).

    Returns:
        JSON list of execution history records.
    """
    try:
        repository = JobRepository()
        limit = _history_limit(100)
        current_user = getattr(g, 'current_user', None)
        owner_id = None
        if current_user and current_user.get('role') != 'admin':
            owner_id = int(current_user['id'])
        history = repository.get_recent_history(limit, owner_id=owner_id)

        return jsonify({'status': 'success', 'history': history}), 200

    except Exception as e:
        logger.error(f"Error retrieving history: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/genres/<media_type>', methods=['GET'])
def get_genres(media_type: str):
    """
    Get available genres for a media type.

    Args:
        media_type: 'movie', 'tv', or 'both'.

    Returns:
        JSON list of genres.
    """
    try:
        if media_type not in ['movie', 'tv', 'both']:
            return jsonify({
                'status': 'error',
                'message': 'media_type must be "movie", "tv", or "both"'
            }), 400

        from api_service.config.config import load_env_vars
        from api_service.services.tmdb.tmdb_discover import TMDbDiscover

        env_vars = load_env_vars()

        async def fetch_genres():
            async with TMDbDiscover(env_vars['TMDB_API_KEY']) as tmdb:
                if media_type == 'both':
                    # Combine movie and TV genres, removing duplicates
                    movie_genres = await tmdb.get_genres('movie')
                    tv_genres = await tmdb.get_genres('tv')
                    # Merge by id, keeping unique genres
                    genres_dict = {g['id']: g for g in movie_genres}
                    for g in tv_genres:
                        if g['id'] not in genres_dict:
                            genres_dict[g['id']] = g
                    return sorted(genres_dict.values(), key=lambda x: x['name'])
                else:
                    return await tmdb.get_genres(media_type)

        genres = run_async(fetch_genres())

        return jsonify({'status': 'success', 'genres': genres}), 200

    except Exception as e:
        logger.error(f"Error retrieving genres: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/languages', methods=['GET'])
def get_languages():
    """
    Get available languages from TMDb.

    Returns:
        JSON list of languages.
    """
    try:
        from api_service.config.config import load_env_vars
        from api_service.services.tmdb.tmdb_discover import TMDbDiscover

        env_vars = load_env_vars()

        async def fetch_languages():
            async with TMDbDiscover(env_vars['TMDB_API_KEY']) as tmdb:
                return await tmdb.get_languages()

        languages = run_async(fetch_languages())

        return jsonify({'status': 'success', 'languages': languages}), 200

    except Exception as e:
        logger.error(f"Error retrieving languages: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/keywords', methods=['GET'])
def search_keywords():
    """Search TMDb keywords for job filters."""
    query = request.args.get('query', '').strip()
    if len(query) < 2 or len(query) > 100:
        return jsonify({'status': 'error', 'message': 'query must be 2 to 100 characters'}), 400

    try:
        from api_service.config.config import load_env_vars
        from api_service.services.tmdb.tmdb_discover import TMDbDiscover

        async def fetch_keywords():
            async with TMDbDiscover(load_env_vars()['TMDB_API_KEY']) as tmdb:
                return await tmdb.search_keywords(query)

        return jsonify({'status': 'success', 'keywords': run_async(fetch_keywords())}), 200
    except Exception as exc:
        logger.error("Error searching TMDb keywords: %s", exc, exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/countries', methods=['GET'])
def get_countries():
    """
    Get every country TMDb knows, for the country-of-origin job filters.

    Returns:
        JSON list of countries with iso_3166_1 and english_name, sorted by name.
    """
    try:
        from api_service.services.tmdb.tmdb_discover import TMDbDiscover

        api_key = load_env_vars().get('TMDB_API_KEY', '')

        async def fetch_countries():
            async with TMDbDiscover(api_key) as tmdb:
                return await tmdb.get_countries()

        return jsonify({'status': 'success', 'countries': run_async(fetch_countries())}), 200
    except Exception as exc:
        logger.error("Error retrieving countries: %s", type(exc).__name__)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/watch-regions', methods=['GET'])
def get_watch_regions():
    """
    Get available watch provider regions from TMDb.

    Returns:
        JSON list of regions with iso_3166_1 and english_name.
    """
    try:
        from api_service.config.config import load_env_vars
        from api_service.services.tmdb.tmdb_discover import TMDbDiscover

        env_vars = load_env_vars()

        async def fetch_regions():
            async with TMDbDiscover(env_vars['TMDB_API_KEY']) as tmdb:
                return await tmdb.get_watch_regions()

        regions = run_async(fetch_regions())

        return jsonify({'status': 'success', 'regions': regions}), 200

    except Exception as e:
        logger.error(f"Error retrieving watch regions: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/watch-providers', methods=['GET'])
def get_watch_providers():
    """
    Get available streaming providers for a region from TMDb.

    Query params:
        region: ISO 3166-1 region code (e.g. 'IT').

    Returns:
        JSON list of providers with provider_id and provider_name.
    """
    try:
        region = request.args.get('region', '').upper()
        if not region:
            return jsonify({'status': 'error', 'message': 'region query parameter is required'}), 400

        from api_service.config.config import load_env_vars
        from api_service.services.tmdb.tmdb_discover import TMDbDiscover

        env_vars = load_env_vars()

        async def fetch_providers():
            async with TMDbDiscover(env_vars['TMDB_API_KEY']) as tmdb:
                return await tmdb.get_streaming_providers(region)

        providers = run_async(fetch_providers())

        return jsonify({'status': 'success', 'providers': providers}), 200

    except Exception as e:
        logger.error(f"Error retrieving watch providers: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/defaults', methods=['GET'])
def get_job_defaults():
    """
    Return default filter values for new jobs, derived from the global content-filter config.

    The frontend uses these to pre-populate new job forms so that they match
    the thresholds configured in the wizard instead of starting from zero.

    Returns:
        JSON with default filter values:
            - vote_average_gte: global FILTER_TMDB_THRESHOLD / 10, or 6.0 if not set
            - vote_count_gte: global FILTER_TMDB_MIN_VOTES, or None
    """
    try:
        config = load_env_vars()

        tmdb_threshold = config.get('FILTER_TMDB_THRESHOLD')
        if tmdb_threshold is not None:
            try:
                vote_average_gte = float(tmdb_threshold) / 10
            except (ValueError, TypeError):
                vote_average_gte = 6.0
        else:
            vote_average_gte = 6.0

        tmdb_min_votes = config.get('FILTER_TMDB_MIN_VOTES')
        vote_count_gte = int(tmdb_min_votes) if tmdb_min_votes is not None else None
        request_first_season_only = config.get('REQUEST_FIRST_SEASON_ONLY', False)
        if not isinstance(request_first_season_only, bool):
            request_first_season_only = (
                str(request_first_season_only).strip().lower() in {'1', 'true', 'yes', 'on'}
            )

        return jsonify({
            'status': 'success',
            'defaults': {
                'vote_average_gte': vote_average_gte,
                'vote_count_gte': vote_count_gte,
                'request_first_season_only': request_first_season_only,
            }
        }), 200
    except Exception as e:
        logger.error(f"Error fetching job defaults: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/queue-status', methods=['GET'])
def get_queue_status():
    """
    Return the current Seer delivery queue status.

    Counts rows in pending_requests by status so the frontend can show a
    persistent banner while items are waiting to be sent to Seer.

    Returns:
        JSON with:
          - queued:     items waiting to be picked up by the worker
          - submitting: items currently being submitted
          - submitted:  items successfully delivered this session
          - failed:     items that exhausted retries
          - total_pending: queued + submitting (items not yet delivered)
          - unavailable_since: when a delivery backend was first found unreachable, or null
    """
    try:
        from api_service.db.database_manager import DatabaseManager
        db = DatabaseManager()
        with db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT status, COUNT(*) FROM pending_requests GROUP BY status"
            )
            rows = cursor.fetchall()

        counts = {row[0]: row[1] for row in rows}
        with db.get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT MIN(unavailable_since) FROM pending_requests "
                           "WHERE status = 'queued' AND unavailable_since IS NOT NULL")
            unavailable_since = cursor.fetchone()[0]
        queued = counts.get('queued', 0)
        submitting = counts.get('submitting', 0)
        submitted = counts.get('submitted', 0)
        failed = counts.get('failed', 0)

        return jsonify({
            'status': 'success',
            'queued': queued,
            'submitting': submitting,
            'submitted': submitted,
            'failed': failed,
            'total_pending': queued + submitting,
            # Oldest time a queued row found its backend unreachable; None while deliveries work.
            'unavailable_since': unavailable_since.isoformat() if hasattr(unavailable_since, 'isoformat') else unavailable_since,
        }), 200
    except Exception as e:
        logger.error(f"Error retrieving queue status: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/llm-status', methods=['GET'])
def get_llm_status():
    """
    Check if LLM is configured and available for AI-enhanced recommendations.

    Returns:
        JSON with configured status boolean.
    """
    try:
        from api_service.services.llm.llm_service import get_llm_client
        try:
            caller = int(g.current_user['id'])
        except (AttributeError, KeyError, TypeError, ValueError):
            caller = None  # no person behind the request: only the shared provider counts
        client = get_llm_client(caller)
        config = load_env_vars()
        advanced_enabled = config.get('ENABLE_ADVANCED_ALGORITHM', False) is True
        return jsonify({
            'status': 'success',
            'configured': client is not None,
            'advanced_algorithm_enabled': advanced_enabled
        }), 200
    except Exception as e:
        logger.error(f"Error checking LLM status: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/sync-ai-setting', methods=['POST'])
@require_role('admin')
def sync_ai_setting():
    """
    Sync the use_llm flag across all recommendation jobs based on ENABLE_ADVANCED_ALGORITHM config.

    When ENABLE_ADVANCED_ALGORITHM is True and LLM is configured, sets use_llm=True on all
    recommendation jobs. Otherwise sets use_llm=False.

    Returns:
        JSON with sync result and number of updated jobs.
    """
    try:
        from api_service.services.llm.llm_service import get_llm_client

        config = load_env_vars()
        advanced_enabled = config.get('ENABLE_ADVANCED_ALGORITHM', False) is True
        llm_configured = advanced_enabled and get_llm_client() is not None
        new_use_llm = advanced_enabled and llm_configured

        repository = JobRepository()
        jobs = repository.get_all_jobs()
        updated = 0

        for job in jobs:
            if job.get('job_type') == 'recommendation':
                filters = job.get('filters') or {}
                if filters.get('use_llm') != new_use_llm:
                    filters['use_llm'] = new_use_llm
                    repository.update_job(job['id'], {'filters': filters})
                    updated += 1

        logger.info(
            "Synced AI setting to recommendation jobs: use_llm=%s, updated=%d", new_use_llm, updated
        )
        return jsonify({
            'status': 'success',
            'use_llm': new_use_llm,
            'updated_jobs': updated
        }), 200
    except Exception as e:
        logger.error(f"Error syncing AI setting: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500


@jobs_bp.route('/llm-test', methods=['POST'])
@require_role('admin')
@limiter.limit("5 per minute")
def test_llm_connection():
    """
    Test the LLM connection by making a real API call with the provided configuration.

    Accepts OPENAI_API_KEY, OPENAI_BASE_URL and LLM_MODEL in the request body, plus the
    generation settings LLM_TEMPERATURE, LLM_REASONING_EFFORT and LLM_REASONING_EFFORT_ANY_PROVIDER,
    which are sent the way a recommendation job sends them, so a provider that rejects them fails here.
    Returns success or a descriptive error message.
    """
    try:
        import httpx2 as httpx
        from openai import OpenAI
        from api_service.services.llm.llm_service import _LLM_TIMEOUT_SECONDS, _resolve_generation_settings

        data = request.get_json() or {}
        api_key = (data.get('OPENAI_API_KEY') or '').strip()
        base_url = (data.get('OPENAI_BASE_URL') or '').strip() or None
        model = (data.get('LLM_MODEL') or 'gpt-4o-mini').strip()

        if not api_key:
            if base_url:
                # Local providers like Ollama don't need a real key
                api_key = 'ollama'
            else:
                return jsonify({'status': 'error', 'message': 'API Key is required for cloud providers.'}), 400

        # The request holds the only web worker, so keep it short; connect keeps the SDK's 5 s.
        client_kwargs = {'api_key': api_key, 'timeout': httpx.Timeout(_LLM_TIMEOUT_SECONDS, connect=5.0)}
        if base_url:
            client_kwargs['base_url'] = base_url

        client = OpenAI(**client_kwargs)
        settings = _resolve_generation_settings({
            'OPENAI_BASE_URL': base_url or '',
            'LLM_TEMPERATURE': data.get('LLM_TEMPERATURE', 'legacy'),
            'LLM_REASONING_EFFORT': data.get('LLM_REASONING_EFFORT') or '',
            'LLM_REASONING_EFFORT_ANY_PROVIDER': data.get('LLM_REASONING_EFFORT_ANY_PROVIDER') is True,
        }, model, legacy_temperature=0.7)
        generation = {key: value for key, value in settings.items() if value is not None}

        # Make a minimal completion to verify the connection and credentials.
        # max_completion_tokens is used instead of the deprecated max_tokens to
        # support current OpenAI models (o-series, gpt-4.1-*, gpt-5.x) which
        # reject max_tokens with a 400 error. Some OpenAI-compatible gateways
        # reject values below 16, so we keep a safe minimum of 16.
        client.chat.completions.create(
            model=model,
            messages=[{'role': 'user', 'content': 'Hi'}],
            max_completion_tokens=16,
            **generation,
        )

        return jsonify({'status': 'success', 'message': 'Connection successful!'}), 200

    except Exception as e:
        logger.error(f"LLM connection test failed: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'LLM connection test failed. Check logs for details.'}), 400


@jobs_bp.route('/import-config', methods=['POST'])
@require_role('admin')
def import_config():
    """
    One-time import of YAML config settings into the database.
    Only imports if no jobs exist yet and CRON_TIMES is configured.

    Returns:
        JSON with import result.
    """
    try:
        from api_service.jobs.system_job_sync import import_config_to_db

        result = import_config_to_db()

        if result['status'] == 'success':
            # Schedule the newly created job
            repository = JobRepository()
            job = repository.get_job(result['job_id'])
            if job and job['enabled']:
                manager = get_job_manager()
                manager.start()
                manager.schedule_job(job)

            return jsonify({
                'status': 'success',
                'job_id': result.get('job_id'),
                'message': 'Config imported to database'
            }), 200
        elif result['status'] == 'skipped':
            return jsonify({
                'status': 'success',
                'message': result.get('message', 'Import skipped')
            }), 200
        else:
            return jsonify({
                'status': 'error',
                'message': result.get('message', 'Import failed')
            }), 500

    except Exception as e:
        logger.error(f"Error importing config: {e}", exc_info=True)
        return jsonify({'status': 'error', 'message': 'An internal error occurred'}), 500
