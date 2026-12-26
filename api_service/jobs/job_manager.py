"""
Job Manager for automation jobs.
Singleton that manages APScheduler jobs for both discover and recommendation automation.
"""
import asyncio
import threading
import time
from copy import copy
from typing import Any, Callable, Dict, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from api_service.utils.cron import cron_trigger

from api_service.config.config import get_request_backend, get_timezone
from api_service.services.arr.arr_request_client import ArrRequestClient
from api_service.config.logger_manager import LoggerManager
from api_service.db.job_repository import JobRepository
from api_service.services.config_service import ConfigService
from api_service.services.seer.seer_client import SeerClient
from api_service.utils.asyncio_loop import close_event_loop
from api_service.observability.metrics import observe_job


class JobBusyError(RuntimeError):
    """A job was started while its previous run was still in progress."""


class JobManager:
    """
    Singleton class that manages APScheduler jobs for automation.
    Handles scheduling, unscheduling, and running jobs.
    Supports both 'discover' and 'recommendation' job types.
    """

    _instance: Optional['JobManager'] = None
    _lock = threading.Lock()
    _reservation_lock = threading.Lock()  # guards every instance's set of running job ids

    def __new__(cls):
        """Create or return the singleton instance."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        """Initialize the job manager."""
        if hasattr(self, '_initialized') and self._initialized:
            return

        self.logger = LoggerManager.get_logger(self.__class__.__name__)
        # APScheduler's default grace is one second: a run started late (all ten threads busy, host
        # suspended) would be dropped with no history row. Run it late, once.
        self.scheduler = BackgroundScheduler(
            timezone=get_timezone(), job_defaults={'misfire_grace_time': 3600, 'coalesce': True}
        )
        self.repository = JobRepository()
        # Executors for different job types
        self._job_executors: Dict[str, Callable] = {}
        self._initialized = True
        self.logger.info("JobManager initialized")

    @classmethod
    def get_instance(cls) -> 'JobManager':
        """
        Get the singleton instance of JobManager.

        Returns:
            The JobManager singleton instance.
        """
        return cls()

    def set_job_executor(self, executor: Callable, job_type: str = 'discover') -> None:
        """
        Set the function to be called when a job of the specified type is executed.

        Args:
            executor: Async function that takes job_id as argument.
            job_type: Type of job this executor handles ('discover' or 'recommendation').
        """
        self._job_executors[job_type] = executor
        self.logger.debug(f"Job executor set for type: {job_type}")

    def start(self) -> None:
        """Start the scheduler if not already running."""
        if not self.scheduler.running:
            self.scheduler.start()
            self.logger.info("Job scheduler started")

    def stop(self) -> None:
        """Stop the scheduler."""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            self.logger.info("Job scheduler stopped")

    @classmethod
    def refresh_timezone(cls) -> None:
        """Reschedule existing cron jobs in the saved zone without restarting interval workers."""
        with cls._lock:
            manager = cls._instance
            if manager is None or not manager._initialized:
                return
            scheduler = manager.scheduler
            zone = get_timezone()
            if scheduler.timezone == zone:
                return
            scheduler.timezone = zone
            for job in scheduler.get_jobs():
                if isinstance(job.trigger, CronTrigger):
                    # Keep the parsed fields of both built-in jobs and user schedules.
                    trigger = copy(job.trigger)
                    trigger.timezone = zone
                    if not job.pending and job.next_run_time is None:
                        scheduler.modify_job(job.id, trigger=trigger)  # Keep paused jobs paused.
                    else:
                        scheduler.reschedule_job(job.id, trigger=trigger)
            manager.logger.info("Updated cron schedules to %s", zone)

    def sync_jobs_from_db(self) -> None:
        """
        Synchronize jobs from the database to the scheduler.
        Removes orphan jobs and adds/updates jobs from DB.
        """
        self.logger.info("Synchronizing jobs from database")

        # Get all enabled jobs from database
        db_jobs = self.repository.get_enabled_jobs()
        db_job_ids = {f"discover_job_{job['id']}" for job in db_jobs}

        # Remove orphan jobs from scheduler
        with self._lock:
            for job in self.scheduler.get_jobs():
                if job.id.startswith('discover_job_') and job.id not in db_job_ids:
                    self.logger.info(f"Removing orphan job: {job.id}")
                    self.scheduler.remove_job(job.id)

        # Add/update jobs from database
        for job in db_jobs:
            self.schedule_job(job)

        self.logger.info(f"Synchronized {len(db_jobs)} jobs")

    def schedule_job(self, job: Dict[str, Any]) -> None:
        """
        Schedule or update a discover job.

        Args:
            job: Job dictionary from database.
        """
        with self._lock:
            self._schedule_job(job)

    def _schedule_job(self, job: Dict[str, Any]) -> None:
        """Replace a job while holding the lock shared with timezone changes."""
        job_id = f"discover_job_{job['id']}"
        self.logger.debug(f"Scheduling job: {job_id} ({job['name']})")

        # Remove existing job if present
        existing = self.scheduler.get_job(job_id)
        if existing:
            self.scheduler.remove_job(job_id)

        # Parse schedule
        trigger = self._create_trigger(job['schedule_type'], job['schedule_value'])
        if not trigger:
            self.logger.error(f"Invalid schedule for job {job_id}: {job['schedule_value']}")
            return

        # Add job to scheduler
        self.scheduler.add_job(
            self._execute_job,
            trigger=trigger,
            id=job_id,
            name=job['name'],
            args=[job['id']],
            replace_existing=True
        )

        self.logger.info(f"Scheduled job: {job['name']} with schedule: {job['schedule_value']}")

    def unschedule_job(self, job_id: int) -> None:
        """
        Remove a job from the scheduler.

        Args:
            job_id: Database ID of the job.
        """
        scheduler_job_id = f"discover_job_{job_id}"
        with self._lock:
            if self.scheduler.get_job(scheduler_job_id):
                self.scheduler.remove_job(scheduler_job_id)
                self.logger.info(f"Unscheduled job: {scheduler_job_id}")
            else:
                self.logger.debug(f"Job not found in scheduler: {scheduler_job_id}")

    def run_job_now(self, job_id: int) -> None:
        """
        Execute a job immediately (not via scheduler).

        Args:
            job_id: Database ID of the job to run.
        """
        self.logger.info(f"Running job {job_id} immediately")
        self._execute_job(job_id)

    def try_reserve(self, job_id: int) -> bool:
        """Reserve a job for one run; at most one run per job can hold the reservation.

        Every way of starting a job (schedule, Run now, Run all, public API, alternative generation) takes
        it BEFORE creating a history row or a thread, so a busy job never leaves an orphaned queued run.

        :param job_id: Database ID of the job.
        :return: True when the caller now owns the reservation and must call :meth:`release`.
        """
        with self._reservation_lock:
            running = self.__dict__.setdefault('_running', set())  # job ids holding a run reservation
            if job_id in running:
                return False
            running.add(job_id)
            return True

    def release(self, job_id: int) -> None:
        """Give back a reservation taken with :meth:`try_reserve`."""
        with self._reservation_lock:
            self.__dict__.setdefault('_running', set()).discard(job_id)

    def is_running(self, job_id: int) -> bool:
        """Return True while a run holds the job's reservation (a snapshot, for reporting only)."""
        with self._reservation_lock:
            return job_id in self.__dict__.get('_running', set())

    def enqueue_job_run(self, job_id: int, initiated_by_user_id=None, api_key_id=None) -> int:
        """Queue one public run and return its persistent history id immediately.

        :raises ValueError: When the job does not exist.
        :raises JobBusyError: When the job is already running; nothing is created in that case.
        """
        job = self.repository.get_job(job_id)
        if not job:
            raise ValueError('Job not found')
        if not self.try_reserve(job_id):
            raise JobBusyError(f'Job {job_id} is already running')
        try:
            execution_id = self.repository.create_queued_execution(job_id, 'api', initiated_by_user_id, api_key_id)
            threading.Thread(target=self._execute_job, args=(job_id, execution_id, False, True), daemon=True).start()
        except Exception:
            self.release(job_id)
            raise
        return execution_id

    def _execute_job(self, job_id: int, execution_id=None, force: bool = False, reserved: bool = False) -> Dict[str, Any]:
        """
        Run a job with every gate a scheduled run applies: one run per job at a time, the pauses
        (approvals, Seer/Radarr/Sonarr queue, unwatched suggestions), webhooks and metrics.

        Args:
            job_id: Database ID of the job.
            execution_id: History row to fill, when the caller already created one.
            force: Skip the pauses ("Run anyway"). It never skips the one-run-at-a-time rule.
            reserved: True when the caller already took the reservation (it is released here either way).

        Returns:
            Dict with ``status`` (``completed``, ``skipped``, ``failed``, ``busy`` or ``missing``), ``reason``
            (why it was skipped or failed), and for a completed run ``success``, ``results_count``,
            ``requested_count`` and ``error_message``.
        """
        if not reserved and not self.try_reserve(job_id):
            self.logger.info("Job %s is already running; this start was skipped.", job_id)
            return {'status': 'busy', 'reason': 'The job is already running.'}
        try:
            return self._execute_reserved_job(job_id, execution_id, force)
        finally:
            self.release(job_id)

    def _execute_reserved_job(self, job_id: int, execution_id, force: bool) -> Dict[str, Any]:
        """Body of :meth:`_execute_job`, run while holding the job's reservation."""
        job_data = self.repository.get_job(job_id)
        if not job_data:
            self.logger.error(f"Job not found: {job_id}")
            if execution_id is not None:
                self.repository.finish_execution_if_open(execution_id, 'failed', 'Job not found')
            return {'status': 'missing', 'reason': 'Job not found'}

        job_type = job_data.get('job_type', 'discover')
        started_at = time.monotonic()
        outcome = 'completed'
        report: Dict[str, Any] = {'status': 'completed', 'success': True, 'results_count': 0,
                                  'requested_count': 0, 'error_message': None}
        self.logger.info(f"Executing {job_type} job: {job_id} ({job_data['name']})")

        # Get the executor for this job type
        executor = self._job_executors.get(job_type)
        if executor is None:
            self.logger.error(f"No executor set for job type: {job_type}")
            if execution_id is not None:
                self.repository.finish_execution_if_open(execution_id, 'failed', f'No executor for job type {job_type}')
            return {'status': 'failed', 'reason': f'No executor for job type {job_type}'}

        def absorb(result):
            """Add one executor result to the report (a sliced run has several)."""
            if result is None:
                return
            report['success'] = report['success'] and bool(getattr(result, 'success', True))
            report['results_count'] += getattr(result, 'results_count', 0) or 0
            report['requested_count'] += getattr(result, 'requested_count', 0) or 0
            report['error_message'] = report['error_message'] or getattr(result, 'error_message', None)

        try:
            # Create new event loop for this thread
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)

            try:
                if execution_id is not None:
                    self.repository.mark_execution_running(execution_id)
                else:
                    # Written here, not by the executor, so a run that cannot even initialise is recorded.
                    execution_id = self.repository.log_execution_start(job_id)
                pause_reason = None
                if not force:
                    if self._should_pause_for_suggestarr_approvals(job_data):
                        pause_reason = 'suggestions are awaiting approval in SuggestArr'
                    elif loop.run_until_complete(self._should_pause_for_pending_requests(job_data)):
                        pause_reason = self._pending_reason()
                if pause_reason:
                    exec_id = execution_id
                    self.repository.log_execution_end(
                        exec_id=exec_id,
                        status='skipped',
                        results_count=0,
                        requested_count=0,
                        error_message=f'Paused: {pause_reason}.'
                    )
                    self.logger.info("Job %s paused: %s.", job_id, pause_reason)
                    self._queue_webhook("job.skipped", job_id, job_type, execution_id,
                                        "pending_requests_awaiting_approval")
                    outcome = 'skipped'
                    return {'status': 'skipped', 'reason': pause_reason, 'execution_id': exec_id}
                slices = None
                if (not force and job_data.get('prevent_suggestions_if_unwatched') and
                        job_data.get('job_type') not in ('discover', 'list_import')):
                    from api_service.jobs.unwatched_suggestion_gate import UnwatchedSuggestionGate
                    slices = loop.run_until_complete(UnwatchedSuggestionGate().allowed_slices(job_data))
                if slices == []:
                    exec_id = execution_id
                    reason = 'suggested content has remained unwatched past the configured limit'
                    self.repository.log_execution_end(
                        exec_id=exec_id,
                        status='skipped',
                        results_count=0,
                        requested_count=0,
                        error_message='Paused: suggested content has remained unwatched past the configured limit.'
                    )
                    self.logger.info("Job %s paused because its suggested content remains unwatched.", job_id)
                    self._queue_webhook("job.skipped", job_id, job_type, execution_id,
                                        "suggested_content_unwatched")
                    outcome = 'skipped'
                    return {'status': 'skipped', 'reason': reason, 'execution_id': exec_id}
                if slices is None:
                    absorb(loop.run_until_complete(executor(job_id, execution_id=execution_id) if execution_id is not None else executor(job_id)))
                else:
                    # One request cap for the whole run, shared first come, first served across
                    # slices, as BaseHandler shares it across users in a non-sliced run.
                    # An empty or zero max_results means no cap, as in BaseHandler.
                    cap = int(job_data.get('max_results') or 0)
                    for overrides in slices:
                        overrides = dict(overrides)
                        if cap > 0:
                            remaining = cap - report['requested_count']
                            if remaining <= 0:
                                break
                            overrides['max_results'] = remaining
                        if execution_id is not None:
                            overrides['_defer_history'] = True
                        absorb(loop.run_until_complete(executor(job_id, overrides, execution_id=execution_id) if execution_id is not None else executor(job_id, overrides)))
                    if execution_id is not None:
                        # Slices left the shared row running; close it once with the summed result.
                        self.repository.log_execution_end(
                            exec_id=execution_id,
                            status='completed' if report['success'] else 'failed',
                            results_count=report['results_count'],
                            requested_count=report['requested_count'],
                            error_message=None if report['success'] else (report['error_message'] or 'Job execution failed'),
                        )
            finally:
                close_event_loop(loop, self.logger)

            report['execution_id'] = execution_id
            if not report['success']:
                # Executors report their own errors as an unsuccessful result instead of raising.
                outcome = 'failed'
                message = report['error_message'] or 'Job execution failed'
                self.logger.error(f"Job {job_id} execution failed: {message}")
                if execution_id is not None:
                    self.repository.finish_execution_if_open(execution_id, 'failed', message)
                self._queue_webhook("run.failed", job_id, job_type, execution_id)
                report['status'] = 'failed'
                return report
            self.logger.info(f"Job {job_id} execution completed")
            self._queue_webhook("job.completed", job_id, job_type, execution_id)
            return report
        except Exception as e:
            outcome = 'failed'
            self.logger.error(f"Job {job_id} execution failed: {str(e)}")
            if execution_id is not None:
                self.repository.log_execution_end(execution_id, 'failed', error_message='Job execution failed')
            self._queue_webhook("run.failed", job_id, job_type, execution_id)
            return {'status': 'failed', 'reason': 'Job execution failed', 'error_message': 'Job execution failed'}
        finally:
            observe_job(job_type, outcome, time.monotonic() - started_at)

    async def execute_replacement(self, item):
        """Run one alternative within the originating job's current scope and gates."""
        job = self.repository.get_job(item['job_id'])
        if not job:
            return 'ignored', 'Originating job no longer exists'
        if not job.get('enabled'):
            return 'pending', 'Originating job is disabled'
        if job.get('owner_id') is not None and job['owner_id'] != item['owner_id']:
            return 'ignored', 'Job ownership changed'
        if job.get('media_type') not in ('both', item['media_type']):
            return 'ignored', 'Media type is no longer enabled in the job'
        job_type = job.get('job_type', 'discover')
        user_id = item['user_id']
        if job_type not in ('discover', 'list_import'):
            if user_id is None:
                return 'ignored', 'Original media user is unknown'
            selected = {str(user.get('id') if isinstance(user, dict) else user) for user in job.get('user_ids') or []}
            if selected and str(user_id) not in selected:
                return 'ignored', 'User is no longer selected in the job'
        overrides = {'media_type': item['media_type'], 'max_results': 1,
                     'owner_id': item['owner_id'], '_replacement_for': item['delivery_id']}
        if job_type not in ('discover', 'list_import'):
            overrides['user_ids'] = [str(user_id)]
        scoped_job = {**job, **overrides}
        executor = self._job_executors.get(job_type)
        if executor is None:
            return 'ignored', 'Job type is not supported'
        # Take the reservation first: a run that finishes meanwhile can create approvals, and the pauses
        # below must be judged while no other run of this job can change them.
        if not self.try_reserve(item['job_id']):
            return 'pending', 'Job is already running; will retry'
        try:
            if (self._should_pause_for_suggestarr_approvals(scoped_job) or
                    await self._should_pause_for_pending_requests(scoped_job)):
                return 'pending', 'Job is paused for pending approvals'
            if job_type not in ('discover', 'list_import') and scoped_job.get('prevent_suggestions_if_unwatched'):
                from api_service.jobs.unwatched_suggestion_gate import UnwatchedSuggestionGate
                if await UnwatchedSuggestionGate().allowed_slices(scoped_job) == []:
                    return 'pending', 'Job is paused for unwatched suggestions'
            result = await executor(item['job_id'], overrides=overrides)
        finally:
            self.release(item['job_id'])
        if not result.success:
            return 'pending', 'Alternative generation failed; will retry'
        if result.requested_count:
            return 'queued', 'Alternative queued'
        return 'exhausted', 'No alternative matched the current job filters'

    def _queue_webhook(self, event, job_id, job_type, execution_id, reason=None):
        payload = {"job_id": job_id, "job_type": job_type, "execution_id": execution_id}
        if reason:
            payload["reason"] = reason
        try:
            self.repository.db.enqueue_webhook_event(event, payload)
        except Exception as exc:
            self.logger.error("Unable to queue %s webhook: %s", event, exc)

    async def _should_pause_for_pending_requests(self, job_data: Dict[str, Any]) -> bool:
        """Return True when this job should skip because Seer has pending requests or, with direct
        delivery, Radarr/Sonarr still has downloads in its queue."""
        if not job_data.get('pause_if_pending_requests'):
            return False

        env_vars = ConfigService.get_runtime_config()
        if get_request_backend(env_vars) == 'arr':
            async with ArrRequestClient(env_vars) as arr_client:
                return await arr_client.has_pending_requests()
        seer_client = SeerClient(
            env_vars['SEER_API_URL'],
            env_vars['SEER_TOKEN'],
            env_vars.get('SEER_USER_NAME'),
            env_vars.get('SEER_USER_PSW'),
            env_vars.get('SEER_SESSION_TOKEN'),
        )

        async with seer_client:
            return await seer_client.has_pending_requests()

    @staticmethod
    def _pending_reason():
        """Why a job with pause_if_pending_requests was skipped, for the backend in use."""
        if get_request_backend(ConfigService.get_runtime_config()) == 'arr':
            return 'Radarr/Sonarr still has downloads in the queue'
        return 'Seer has pending requests awaiting approval or denial'

    def _should_pause_for_suggestarr_approvals(self, job_data: Dict[str, Any]) -> bool:
        mode = job_data.get('approval_pause_mode', 'inherit')
        enabled = mode == 'always'
        if mode == 'inherit':
            enabled = ConfigService.get_runtime_config().get('PAUSE_JOBS_WITH_PENDING_APPROVALS', False) is True
        return enabled and self.repository.db.has_pending_approvals(job_data['id'])

    def _create_trigger(self, schedule_type: str, schedule_value: str) -> Optional[CronTrigger]:
        """
        Create a CronTrigger from schedule configuration.

        Args:
            schedule_type: 'preset' or 'cron'.
            schedule_value: Preset name or cron expression.

        Returns:
            CronTrigger instance or None if invalid.
        """
        if schedule_type == 'preset':
            return self._preset_to_trigger(schedule_value)
        elif schedule_type == 'cron':
            return self._cron_to_trigger(schedule_value)
        else:
            self.logger.error(f"Unknown schedule type: {schedule_type}")
            return None

    def _preset_to_trigger(self, preset: str) -> Optional[CronTrigger]:
        """
        Convert a preset schedule to a CronTrigger.

        Args:
            preset: Preset name (daily, weekly, every_12h, every_6h).

        Returns:
            CronTrigger instance or None if invalid.
        """
        presets = {
            'daily': dict(hour=0, minute=0),
            'weekly': dict(day_of_week='mon', hour=0, minute=0),
            'every_12h': dict(hour='*/12', minute=0),
            'every_6h': dict(hour='*/6', minute=0),
            'every_hour': dict(minute=0),
        }

        fields = presets.get(preset.lower())
        if not fields:
            self.logger.error(f"Unknown preset: {preset}")
            return None
        return CronTrigger(**fields, timezone=self.scheduler.timezone)

    def _cron_to_trigger(self, cron_expr: str) -> Optional[CronTrigger]:
        """
        Convert a cron expression to a CronTrigger.

        Args:
            cron_expr: Standard cron expression (minute hour day month day_of_week).

        Returns:
            CronTrigger instance or None if invalid.
        """
        try:
            parts = cron_expr.strip().split()
            if len(parts) != 5:
                self.logger.error(f"Invalid cron expression (expected 5 parts): {cron_expr}")
                return None

            # Use from_crontab to correctly handle '*' wildcards.
            # Constructing CronTrigger manually with day_of_week='*' causes APScheduler
            # to apply OR logic between 'day' and 'day_of_week', so a schedule like
            # '0 0 1 * *' would fire every day instead of only on the 1st of the month.
            return cron_trigger(cron_expr, timezone=self.scheduler.timezone)
        except Exception as e:
            self.logger.error(f"Error parsing cron expression '{cron_expr}': {str(e)}")
            return None

    def get_scheduled_jobs(self) -> list:
        """
        Get list of currently scheduled jobs.

        Returns:
            List of job info dictionaries.
        """
        jobs = []
        for job in self.scheduler.get_jobs():
            if job.id.startswith('discover_job_'):
                jobs.append({
                    'id': job.id,
                    'name': job.name,
                    'next_run': job.next_run_time.isoformat() if job.next_run_time else None
                })
        return jobs
