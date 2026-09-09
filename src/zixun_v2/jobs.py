from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import Counter
from datetime import timedelta
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from zixun_v2.adapters import AdapterRegistry
from zixun_v2.config import ConfigBundle, SourceConfig, load_config
from zixun_v2.config_sync import sync_config
from zixun_v2.db import get_session_factory
from zixun_v2.ingestion import IngestionEngine, IngestionError
from zixun_v2.models import Job, JobEvent, Schedule, ScheduleRun, Source
from zixun_v2.settings import Settings, get_settings, utcnow

LOGGER = logging.getLogger(__name__)
ACTIVE_JOB_STATUSES = ("queued", "running")


def _unique_urls(urls: list[str] | tuple[str, ...]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(url for url in urls if url))


def _failure_message(message: str, urls: tuple[str, ...]) -> str:
    if not urls:
        return message
    return f"{message}; failed_pages: {', '.join(urls)}"


def _url_details(urls: tuple[str, ...]) -> dict[str, list[str]] | None:
    return {"urls": list(urls)} if urls else None


class JobConflictError(RuntimeError):
    def __init__(self, existing_job_id: str) -> None:
        super().__init__(f"a job is already active for this source: {existing_job_id}")
        self.existing_job_id = existing_job_id


class JobNotFoundError(KeyError):
    pass


class JobService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def enqueue(
        self,
        *,
        source_id: str | None,
        mode: str,
        pages: int,
        requested_by: str = "api",
        payload: dict | None = None,
    ) -> Job:
        if mode not in {"latest", "backfill"}:
            raise ValueError("mode must be latest or backfill")
        if not 1 <= pages <= 20:
            raise ValueError("pages must be between 1 and 20")
        if source_id is not None:
            source = self.session.get(Source, source_id)
            if source is None or not source.configured:
                raise KeyError(f"unknown source: {source_id}")
            active = self.session.scalar(
                select(Job)
                .where(
                    Job.kind == "crawl",
                    Job.status.in_(ACTIVE_JOB_STATUSES),
                    or_(Job.source_id == source_id, Job.source_id.is_(None)),
                )
                .order_by(Job.created_at)
            )
            if active is not None:
                raise JobConflictError(active.id)
        else:
            active = self.session.scalar(
                select(Job)
                .where(Job.kind == "crawl", Job.status.in_(ACTIVE_JOB_STATUSES))
                .order_by(Job.created_at)
            )
            if active is not None:
                raise JobConflictError(active.id)
        job = Job(
            id=str(uuid.uuid4()),
            kind="crawl",
            source_id=source_id,
            mode=mode,
            pages=pages,
            status="queued",
            requested_by=requested_by,
            payload=payload or {},
            stats={},
        )
        self.session.add(job)
        self.add_event(job, "info", "queued", "job queued")
        self.session.flush()
        return job

    def get(self, job_id: str) -> Job:
        job = self.session.get(Job, job_id)
        if job is None:
            raise JobNotFoundError(job_id)
        return job

    def add_event(
        self,
        job: Job,
        level: str,
        code: str,
        message: str,
        details: dict | None = None,
    ) -> JobEvent:
        event = JobEvent(
            job_id=job.id,
            level=level,
            code=code,
            message=message,
            details=details,
        )
        self.session.add(event)
        return event

    def claim_next(self) -> Job | None:
        job = self.session.scalar(select(Job).where(Job.status == "queued").order_by(Job.created_at).limit(1))
        if job is None:
            return None
        now = utcnow()
        job.status = "running"
        job.attempt += 1
        job.started_at = job.started_at or now
        job.heartbeat_at = now
        self.add_event(job, "info", "started", "worker claimed job", {"attempt": job.attempt})
        self.session.flush()
        return job

    def heartbeat(self, job_id: str) -> None:
        job = self.session.get(Job, job_id)
        if job is not None and job.status == "running":
            job.heartbeat_at = utcnow()
            self.session.commit()

    def finish(
        self,
        job: Job,
        *,
        status: str,
        stats: dict,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> None:
        if status not in {"succeeded", "partial", "failed"}:
            raise ValueError(f"invalid terminal status: {status}")
        job.status = status
        job.stats = stats
        job.error_code = error_code
        job.error_message = error_message
        job.heartbeat_at = utcnow()
        job.finished_at = utcnow()
        level = "info" if status == "succeeded" else "warning" if status == "partial" else "error"
        self.add_event(job, level, status, f"job {status}", stats)

    def recover_stale(self, *, now=None, stale_after_seconds: int = 90) -> dict[str, int]:
        now = now or utcnow()
        cutoff = now - timedelta(seconds=stale_after_seconds)
        stale_jobs = self.session.scalars(select(Job).where(Job.status == "running", Job.heartbeat_at < cutoff)).all()
        counts = {"requeued": 0, "failed": 0}
        for job in stale_jobs:
            if not job.recovered_once:
                job.status = "queued"
                job.recovered_once = True
                job.heartbeat_at = None
                self.add_event(job, "warning", "worker_recovered", "stale job requeued once")
                counts["requeued"] += 1
            else:
                job.status = "failed"
                job.error_code = "worker_lost"
                job.error_message = "worker heartbeat was lost after recovery"
                job.finished_at = now
                self.add_event(job, "error", "worker_lost", "stale job failed after second interruption")
                counts["failed"] += 1
        return counts


class _Heartbeater:
    def __init__(self, settings: Settings, job_id: str, interval_seconds: int = 10) -> None:
        self.settings = settings
        self.job_id = job_id
        self.interval_seconds = interval_seconds
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True, name=f"heartbeat-{job_id[:8]}")

    def __enter__(self) -> _Heartbeater:
        self.thread.start()
        return self

    def __exit__(self, *_args) -> None:  # type: ignore[no-untyped-def]
        self.stop_event.set()
        self.thread.join(timeout=1)

    def _run(self) -> None:
        while not self.stop_event.wait(self.interval_seconds):
            session = get_session_factory(self.settings.resolved_database_url())()
            try:
                JobService(session).heartbeat(self.job_id)
            except Exception:
                session.rollback()
                LOGGER.exception("job heartbeat failed", extra={"job_id": self.job_id})
            finally:
                session.close()


class Scheduler:
    """Persistent cron scheduler. It only enqueues; the worker does the work."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def tick(self, *, now=None) -> int:
        now = now or utcnow()
        enqueued = 0
        schedules = self.session.scalars(select(Schedule).where(Schedule.enabled.is_(True))).all()
        service = JobService(self.session)
        for schedule in schedules:
            zone = ZoneInfo(schedule.timezone)
            local_now = now.astimezone(zone)
            due_local = croniter(schedule.cron_expression, local_now).get_prev(type(local_now))
            if local_now - due_local > timedelta(seconds=90):
                continue
            due_at = due_local.astimezone(now.tzinfo)
            inserted = self.session.execute(
                ScheduleRun.__table__.insert()
                .prefix_with("OR IGNORE")
                .values(
                    schedule_id=schedule.id,
                    due_at=due_at,
                )
            )
            if not inserted.rowcount:
                continue
            schedule_run = self.session.scalar(
                select(ScheduleRun).where(
                    ScheduleRun.schedule_id == schedule.id,
                    ScheduleRun.due_at == due_at,
                )
            )
            try:
                job = service.enqueue(
                    source_id=schedule.source_id,
                    mode=schedule.mode,
                    pages=schedule.pages,
                    requested_by=f"schedule:{schedule.id}",
                )
            except JobConflictError as exc:
                if schedule_run is not None:
                    schedule_run.job_id = exc.existing_job_id
                continue
            if schedule_run is not None:
                schedule_run.job_id = job.id
            enqueued += 1
        return enqueued


class Worker:
    """Single-concurrency worker backed entirely by SQLite state."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self._last_schedule_check = 0.0

    def run_once(self) -> bool:
        session = get_session_factory(self.settings.resolved_database_url())()
        adapters = AdapterRegistry(self.settings)
        try:
            bundle = load_config(self.settings, known_adapters=adapters.names)
            sync_config(session, bundle)
            JobService(session).recover_stale()
            if time.monotonic() - self._last_schedule_check >= 30:
                Scheduler(session).tick()
                self._last_schedule_check = time.monotonic()
            session.commit()

            job = JobService(session).claim_next()
            if job is None:
                session.commit()
                return False
            session.commit()
            if job.kind == "forecast":
                self._execute_forecast(session, job.id)
            else:
                self._execute_job(session, bundle, adapters, job.id)
            return True
        finally:
            adapters.close()
            session.close()

    def run_forever(self, poll_interval_seconds: float = 1.0) -> None:
        while True:
            did_work = self.run_once()
            if not did_work:
                time.sleep(poll_interval_seconds)

    def _execute_job(
        self,
        session: Session,
        bundle: ConfigBundle,
        adapters: AdapterRegistry,
        job_id: str,
    ) -> None:
        job = JobService(session).get(job_id)
        source_configs = self._target_sources(session, bundle, job)
        aggregate: Counter[str] = Counter()
        failures: list[tuple[str, str, str, tuple[str, ...]]] = []
        successes = 0
        with _Heartbeater(self.settings, job.id):
            for source in source_configs:
                source_row = session.get(Source, source.id)
                if source_row is None:
                    continue
                try:
                    outcome = IngestionEngine(session, bundle, adapters).ingest(
                        source_row,
                        source,
                        mode=job.mode,
                        pages=min(job.pages, source.max_pages),
                        first_seen_at=utcnow(),
                        options=job.payload,
                    )
                    source_row.last_success_at = utcnow()
                    source_row.consecutive_failures = 0
                    source_row.health_status = "healthy"
                    source_row.last_error_code = None
                    source_row.last_error_message = None
                    aggregate.update(outcome.stats)
                    JobService(session).add_event(
                        job,
                        "info",
                        "source_succeeded",
                        f"source {source.id} succeeded",
                        outcome.stats,
                    )
                    for warning in outcome.warnings:
                        warning_urls = _unique_urls([url for url in outcome.failed_urls if url in warning])
                        JobService(session).add_event(
                            job,
                            "warning",
                            "source_warning",
                            warning,
                            _url_details(warning_urls),
                        )
                    successes += 1
                    session.commit()
                except IngestionError as exc:
                    # The engine writes raw metadata before it raises parse_empty
                    # or restricted, so retain that evidence for diagnostics.
                    session.commit()
                    job = JobService(session).get(job_id)
                    source_row = session.get(Source, source.id)
                    assert source_row is not None
                    self._record_source_failure(
                        source_row,
                        exc.code,
                        _failure_message(f"source {source.id}: {exc}", tuple(exc.failed_urls)),
                        source.health_failure_threshold,
                    )
                    failed_urls = _unique_urls(list(exc.failed_urls))
                    message = _failure_message(f"source {source.id}: {exc}", failed_urls)
                    failures.append((source.id, exc.code, message, failed_urls))
                    JobService(session).add_event(job, "error", exc.code, message, _url_details(failed_urls))
                    session.commit()
                except Exception as exc:  # Unexpected errors still leave other sources runnable.
                    session.rollback()
                    job = JobService(session).get(job_id)
                    source_row = session.get(Source, source.id)
                    assert source_row is not None
                    self._record_source_failure(
                        source_row,
                        "source_error",
                        str(exc),
                        source.health_failure_threshold,
                    )
                    message = f"source {source.id}: {exc}"
                    failures.append((source.id, "source_error", message, ()))
                    JobService(session).add_event(job, "error", "source_error", message)
                    session.commit()

        job = JobService(session).get(job_id)
        aggregate["sources_succeeded"] = successes
        aggregate["sources_failed"] = len(failures)
        transient_codes = {"network_error", "source_error"}
        can_retry = (
            not successes
            and failures
            and all(code in transient_codes for _, code, _, _ in failures)
            and job.attempt < job.max_attempts
        )
        if can_retry:
            job.status = "queued"
            job.error_code = None
            job.error_message = None
            job.heartbeat_at = utcnow()
            JobService(session).add_event(
                job,
                "warning",
                "task_retry",
                "all sources had a transient failure; job requeued once",
                {"next_attempt": job.attempt + 1},
            )
            session.commit()
            return
        if successes and not failures:
            status, code, message = "succeeded", None, None
        elif successes:
            failed_urls = _unique_urls([url for *_, urls in failures for url in urls])
            status, code, message = (
                "partial",
                "partial_failure",
                _failure_message(f"{len(failures)} source(s) failed", failed_urls),
            )
        else:
            status, code, message = (
                "failed",
                (failures[0][1] if failures else "no_sources"),
                (failures[0][2] if failures else "no enabled/configured sources"),
            )
        JobService(session).finish(
            job,
            status=status,
            stats=dict(aggregate),
            error_code=code,
            error_message=message,
        )
        session.commit()

    def _execute_forecast(self, session: Session, job_id: str) -> None:
        """Run prediction then optional v2-news calibration in one queue item."""

        from zixun_v2.calibration import CalibrationError, calibrate_forecast
        from zixun_v2.forecast import (
            ForecastExecutionError,
            ForecastSelectionError,
            artifact_paths,
            fetch_kline_by_count,
            forecast_kline_request_window,
            render_calibrated_plot,
            resolve_forecast_provider,
            run_prediction,
        )
        from zixun_v2.forecast_providers import provider_label

        service = JobService(session)
        job = service.get(job_id)
        if job.kind != "forecast":
            raise ValueError(f"job {job_id} is not a forecast job")
        contract = str(job.payload.get("contract") or "unknown")
        stats: dict[str, object] = {"contract": contract}
        with _Heartbeater(self.settings, job.id):
            target_days = job.payload.get("target_days")
            provider_id: str | None = None
            try:
                if not isinstance(target_days, list) or not all(isinstance(value, str) for value in target_days):
                    raise ForecastSelectionError("forecast job has no valid target request window")
                provider_id = resolve_forecast_provider(job.payload.get("forecast_provider"))
                stats["forecast_provider"] = provider_id
                context_bars = max(
                    self.settings.kline_history_bars,
                    self.settings.timesfm_context_bars if provider_id == "timesfm" else 0,
                )
                requested_bars, end_date, end_time = forecast_kline_request_window(
                    target_days,
                    context_bars=context_bars,
                )
            except ForecastSelectionError as exc:
                job = service.get(job_id)
                service.add_event(job, "error", "forecast_target_invalid", str(exc))
                service.finish(
                    job,
                    status="failed",
                    stats=stats,
                    error_code="forecast_target_invalid",
                    error_message=str(exc),
                )
                session.commit()
                return
            service.add_event(
                job,
                "info",
                "kline_fetch_started",
                f"fetching bounded K-line history for {contract}",
                {
                    "contract": contract,
                    "context_bars": context_bars,
                    "requested_bars": requested_bars,
                    "end_date": end_date,
                    "end_time": end_time,
                    "target_days": target_days,
                },
            )
            session.commit()
            try:
                fetched = fetch_kline_by_count(
                    self.settings,
                    contract=contract,
                    query_bars=requested_bars,
                    end_date=end_date,
                    end_time=end_time,
                )
            except ForecastExecutionError as exc:
                job = service.get(job_id)
                service.add_event(job, "error", exc.code, str(exc))
                service.finish(
                    job,
                    status="failed",
                    stats=stats,
                    error_code=exc.code,
                    error_message=str(exc),
                )
                session.commit()
                return
            job = service.get(job_id)
            stats.update(fetched.stats())
            service.add_event(
                job,
                "info",
                "kline_fetch_succeeded",
                f"using {fetched.source} K-line history ({fetched.bars} bars) for {contract}",
                fetched.stats(),
            )
            session.commit()
            assert provider_id is not None
            service.add_event(
                job,
                "info",
                "prediction_started",
                f"{provider_label(provider_id)} prediction started for {contract}",
                {"forecast_provider": provider_id},
            )
            session.commit()
            try:
                prediction = run_prediction(self.settings, job, fetched.payload)
            except ForecastExecutionError as exc:
                job = service.get(job_id)
                stats.update({"prediction_log_tail": exc.log_tail})
                service.add_event(job, "error", exc.code, str(exc), {"log_tail": exc.log_tail})
                service.finish(
                    job,
                    status="failed",
                    stats=stats,
                    error_code=exc.code,
                    error_message=str(exc),
                )
                session.commit()
                return

            job = service.get(job_id)
            stats.update(prediction.stats())
            service.add_event(
                job,
                "info",
                "prediction_succeeded",
                f"{provider_label(prediction.provider_id)} prediction completed for {contract}",
                {
                    "forecast_result": prediction.forecast_path.name,
                    "forecast_provider": prediction.provider_id,
                },
            )
            if not bool(job.payload.get("calibrate", True)):
                service.finish(job, status="succeeded", stats=stats)
                session.commit()
                return

            service.add_event(job, "info", "calibration_started", "v2 news calibration started")
            session.commit()
            options = job.payload.get("calibration_options")
            overrides = options if isinstance(options, dict) else None
            paths = artifact_paths(self.settings, job)
            try:
                calibration = calibrate_forecast(
                    session,
                    self.settings,
                    prediction.forecast_path,
                    paths["calibration"],
                    overrides=overrides,
                )
            except CalibrationError as exc:
                job = service.get(job_id)
                stats.update({"calibration_status": "failed"})
                service.add_event(job, "error", exc.code, str(exc))
                service.finish(
                    job,
                    status="partial",
                    stats=stats,
                    error_code=exc.code,
                    error_message=str(exc),
                )
                session.commit()
                return

            job = service.get(job_id)
            stats.update(
                {
                    "calibration_status": calibration.status,
                    "calibration": calibration.output_path.name,
                    "calibration_articles": calibration.used_articles,
                    "calibration_skipped_reason": calibration.skipped_reason,
                }
            )
            if calibration.status == "succeeded":
                plot_error = render_calibrated_plot(self.settings, job)
                if plot_error:
                    stats["calibrated_plot_error"] = plot_error
                    service.add_event(job, "warning", "calibrated_plot_failed", plot_error)
                service.add_event(
                    job,
                    "info",
                    "calibration_succeeded",
                    f"v2 news calibration completed with {calibration.used_articles} article(s)",
                )
                service.finish(job, status="succeeded", stats=stats)
            elif calibration.status == "skipped":
                service.add_event(
                    job,
                    "warning",
                    "calibration_skipped",
                    f"calibration skipped: {calibration.skipped_reason}",
                )
                # No eligible articles is a valid, auditable outcome rather
                # than a failed prediction.
                service.finish(job, status="succeeded", stats=stats)
            else:
                service.add_event(
                    job,
                    "error",
                    calibration.error_code or "calibration_degraded",
                    calibration.error_message or "LLM calibration did not complete",
                )
                service.finish(
                    job,
                    status="partial",
                    stats=stats,
                    error_code=calibration.error_code or "calibration_degraded",
                    error_message=calibration.error_message,
                )
            session.commit()

    @staticmethod
    def _target_sources(session: Session, bundle: ConfigBundle, job: Job) -> list[SourceConfig]:
        if job.source_id:
            try:
                source = bundle.source_by_id(job.source_id)
            except KeyError:
                return []
            row = session.get(Source, job.source_id)
            return [source] if row is not None and row.enabled and row.configured else []
        rows = {row.id: row for row in session.scalars(select(Source)).all()}
        return [
            source
            for source in bundle.sources
            if source.id in rows and rows[source.id].enabled and rows[source.id].configured
        ]

    @staticmethod
    def _record_source_failure(
        source: Source,
        code: str,
        message: str,
        health_failure_threshold: int,
    ) -> None:
        source.consecutive_failures += 1
        source.last_error_code = code
        source.last_error_message = message
        source.health_status = "unhealthy" if source.consecutive_failures >= health_failure_threshold else "degraded"
