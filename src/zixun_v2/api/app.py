from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

from croniter import croniter
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, func, select, text
from sqlalchemy.orm import Session

from zixun_v2.adapters import AdapterRegistry
from zixun_v2.api.schemas import (
    ArticleDetailResponse,
    ArticlesFacetsResponse,
    ArticlesResponse,
    CommodityResponse,
    ErrorResponse,
    ForecastResultResponse,
    HealthResponse,
    JobEventResponse,
    JobResponse,
    JobsResponse,
    OverviewResponse,
    ScheduleResponse,
    SourceResponse,
)
from zixun_v2.calibration import load_calibration_config
from zixun_v2.catalog import Catalog, list_commodities, list_sources
from zixun_v2.config import load_config
from zixun_v2.config_sync import sync_config
from zixun_v2.db import create_schema, get_session_factory
from zixun_v2.forecast import (
    ForecastJobConflictError,
    ForecastJobNotFoundError,
    ForecastJobService,
    ForecastSelectionError,
    artifact_paths,
    load_forecast_display,
)
from zixun_v2.jobs import JobConflictError, JobNotFoundError, JobService
from zixun_v2.models import Article, Job, JobEvent, Schedule, ScheduleRun, Source
from zixun_v2.settings import Settings, get_settings


class ApiError(Exception):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status = status


class StrictRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SourcePatch(StrictRequest):
    enabled: bool


class CrawlRunRequest(StrictRequest):
    source_id: str | None = None
    mode: Literal["latest", "backfill"] = "latest"
    pages: int | None = Field(default=None, ge=1, le=20)


class ForecastRunRequest(StrictRequest):
    contract: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z][A-Za-z0-9._-]*$")
    commodity_code: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    target_start_date: date
    forecast_provider: Literal["kronos", "timesfm"] | None = None
    calibrate: bool = True
    lookback_days: int | None = Field(default=None, ge=1, le=30)
    max_articles: int | None = Field(default=None, ge=1, le=50)
    model: str | None = Field(default=None, min_length=1, max_length=200)
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)


class ScheduleCreate(StrictRequest):
    name: str = Field(min_length=1, max_length=200)
    source_id: str | None = None
    cron_expression: str = Field(min_length=1, max_length=100)
    timezone: str = "Asia/Shanghai"
    mode: Literal["latest", "backfill"] = "latest"
    pages: int = Field(default=1, ge=1, le=20)
    enabled: bool = False


class SchedulePatch(StrictRequest):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    source_id: str | None = None
    cron_expression: str | None = Field(default=None, min_length=1, max_length=100)
    timezone: str | None = None
    mode: Literal["latest", "backfill"] | None = None
    pages: int | None = Field(default=None, ge=1, le=20)
    enabled: bool | None = None


def _error_payload(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details or {}}}


def _serialize_commodity(item, news_count: int) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    return {
        "code": item.code,
        "name": item.name,
        "aliases": item.aliases,
        "sector": item.sector,
        "futures_prefix": item.futures_prefix,
        "news_count": news_count,
    }


def _serialize_source(item: Source) -> dict[str, Any]:
    return {
        "id": item.id,
        "name": str(item.config_json.get("name") or item.id),
        "adapter": item.adapter,
        "profile": item.profile,
        "config": item.config_json,
        "config_hash": item.config_hash,
        "configured": item.configured,
        "enabled": item.enabled,
        "checkpoint": item.checkpoint,
        "last_success_at": item.last_success_at,
        "consecutive_failures": item.consecutive_failures,
        "health_status": item.health_status,
        "last_error_code": item.last_error_code,
        "last_error_message": item.last_error_message,
    }


def _serialize_article(item: Article, *, detail: bool = False) -> dict[str, Any]:
    payload = {
        "id": item.id,
        "source_id": item.source_id,
        "identity_key": item.identity_key,
        "canonical_url": item.canonical_url,
        "title": item.title,
        "summary": item.summary,
        "published_at": item.published_at,
        "first_seen_at": item.first_seen_at,
        "available_at": item.available_at,
        "ingest_mode": item.ingest_mode,
        "content_type": item.content_type,
        "event_type": item.event_type,
        "price_echo": item.price_echo,
        "source_sections": item.source_sections,
        "duplicate_of_id": item.duplicate_of_id,
        "commodities": [
            {
                "code": tag.commodity_code,
                "name": tag.commodity.name if tag.commodity else tag.commodity_code,
                "classification_basis": tag.classification_basis,
            }
            for tag in item.commodities
        ],
    }
    if detail:
        payload["body_text"] = item.body_text
        payload["content_hash"] = item.content_hash
        payload["parser_version"] = item.parser_version
        payload["raw_snapshots"] = [
            {
                "id": snapshot.id,
                "request_url": snapshot.request_url,
                "content_sha256": snapshot.content_sha256,
                "snapshot_kind": snapshot.snapshot_kind,
                "storage_path": snapshot.storage_path,
                "http_status": snapshot.http_status,
                "parse_status": snapshot.parse_status,
                "error_code": snapshot.error_code,
                "first_seen_at": snapshot.first_seen_at,
                "last_seen_at": snapshot.last_seen_at,
            }
            for snapshot in item.snapshots
        ]
    return payload


def _serialize_job(item: Job) -> dict[str, Any]:
    payload = {
        "id": item.id,
        "kind": item.kind,
        "source_id": item.source_id,
        "mode": item.mode,
        "pages": item.pages,
        "status": item.status,
        "attempt": item.attempt,
        "max_attempts": item.max_attempts,
        "requested_by": item.requested_by,
        "stats": item.stats,
        "error_code": item.error_code,
        "error_message": item.error_message,
        "created_at": item.created_at,
        "started_at": item.started_at,
        "heartbeat_at": item.heartbeat_at,
        "finished_at": item.finished_at,
    }
    if item.kind == "forecast":
        payload["contract"] = item.payload.get("contract")
        payload["forecast_provider"] = item.payload.get("forecast_provider")
        payload["calibrate"] = bool(item.payload.get("calibrate", True))
        target_days = item.payload.get("target_days")
        payload["target_days"] = target_days if isinstance(target_days, list) else None
    return payload


def _serialize_event(item: JobEvent) -> dict[str, Any]:
    return {
        "id": item.id,
        "job_id": item.job_id,
        "level": item.level,
        "code": item.code,
        "message": item.message,
        "details": item.details,
        "created_at": item.created_at,
    }


def _serialize_schedule(session: Session, item: Schedule) -> dict[str, Any]:
    now = datetime.now(UTC)
    try:
        next_run_at = croniter(item.cron_expression, now.astimezone(ZoneInfo(item.timezone))).get_next(datetime)
        next_run_at = next_run_at.astimezone(UTC)
    except (ValueError, TypeError):
        # Existing rows are validated on write, but a bad historical row should
        # not make the whole schedules page unavailable.
        next_run_at = None
    recent_run = session.scalar(
        select(ScheduleRun)
        .where(ScheduleRun.schedule_id == item.id)
        .order_by(ScheduleRun.due_at.desc(), ScheduleRun.id.desc())
        .limit(1)
    )
    recent_summary: dict[str, Any] | None = None
    if recent_run is not None:
        recent_job = session.get(Job, recent_run.job_id) if recent_run.job_id else None
        recent_summary = {
            "id": recent_run.id,
            "due_at": recent_run.due_at,
            "job_id": recent_run.job_id,
            "job_status": recent_job.status if recent_job else None,
            "job_finished_at": recent_job.finished_at if recent_job else None,
            "error_code": recent_job.error_code if recent_job else None,
            "created_at": recent_run.created_at,
        }
    return {
        "id": item.id,
        "name": item.name,
        "source_id": item.source_id,
        "cron_expression": item.cron_expression,
        "timezone": item.timezone,
        "mode": item.mode,
        "pages": item.pages,
        "enabled": item.enabled,
        "next_run_at": next_run_at,
        "recent_run": recent_summary,
        "created_at": item.created_at,
        "updated_at": item.updated_at,
    }


def _validate_schedule_values(
    session: Session,
    *,
    source_id: str | None,
    cron_expression: str,
    timezone: str,
) -> None:
    if source_id is not None:
        source = session.get(Source, source_id)
        if source is None or not source.configured:
            raise ApiError("source_not_found", f"unknown source: {source_id}", status=404)
    if not croniter.is_valid(cron_expression):
        raise ApiError("invalid_cron", "cron_expression is invalid")
    try:
        ZoneInfo(timezone)
    except Exception as exc:
        raise ApiError("invalid_timezone", f"unknown timezone: {timezone}") from exc


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        create_schema(settings)
        adapters = AdapterRegistry(settings)
        session = get_session_factory(settings.resolved_database_url())()
        try:
            bundle = load_config(settings, known_adapters=adapters.names)
            load_calibration_config(settings)
            sync_config(session, bundle)
            session.commit()
            app.state.bundle = bundle
        finally:
            session.close()
            adapters.close()
        yield

    app = FastAPI(
        title="zixun_v2 API",
        version="0.1.0",
        lifespan=lifespan,
        responses={
            400: {"model": ErrorResponse},
            404: {"model": ErrorResponse},
            409: {"model": ErrorResponse},
            422: {"model": ErrorResponse},
            503: {"model": ErrorResponse},
        },
    )
    app.state.settings = settings
    app.state.bundle = None

    @app.exception_handler(ApiError)
    async def api_error_handler(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(status_code=exc.status, content=_error_payload(exc.code, exc.message, exc.details))

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=_error_payload("validation_error", "request validation failed", {"errors": exc.errors()}),
        )

    def get_session() -> Session:
        session = get_session_factory(settings.resolved_database_url())()
        try:
            yield session
        finally:
            session.close()

    session_dependency = Depends(get_session)

    @app.get("/api/v1/health", response_model=HealthResponse)
    def health(session: Session = session_dependency) -> dict[str, Any]:
        session.execute(text("SELECT 1"))
        return {"status": "ok"}

    @app.get("/api/v1/overview", response_model=OverviewResponse)
    def overview(session: Session = session_dependency) -> dict[str, Any]:
        payload = Catalog(session).overview()
        payload["source_health"] = [_serialize_source(source) for source in payload["source_health"]]
        payload["recent_failures"] = [_serialize_job(job) for job in payload["recent_failures"]]
        return payload

    @app.get("/api/v1/commodities", response_model=list[CommodityResponse])
    def commodities(session: Session = session_dependency) -> list[dict[str, Any]]:
        return [_serialize_commodity(item, news_count) for item, news_count in list_commodities(session)]

    @app.get("/api/v1/sources", response_model=list[SourceResponse])
    def sources(session: Session = session_dependency) -> list[dict[str, Any]]:
        return [_serialize_source(item) for item in list_sources(session)]

    @app.patch("/api/v1/sources/{source_id}", response_model=SourceResponse)
    def patch_source(
        source_id: str,
        payload: SourcePatch,
        session: Session = session_dependency,
    ) -> dict[str, Any]:
        source = session.get(Source, source_id)
        if source is None:
            raise ApiError("source_not_found", f"unknown source: {source_id}", status=404)
        source.enabled = payload.enabled
        session.commit()
        return _serialize_source(source)

    @app.post("/api/v1/crawl-runs", status_code=202, response_model=JobResponse)
    def create_crawl_run(
        payload: CrawlRunRequest,
        session: Session = session_dependency,
    ) -> dict[str, Any]:
        pages = payload.pages if payload.pages is not None else 5 if payload.mode == "backfill" else 1
        try:
            job = JobService(session).enqueue(
                source_id=payload.source_id,
                mode=payload.mode,
                pages=pages,
            )
        except JobConflictError as exc:
            raise ApiError(
                "job_conflict",
                "a crawl is already queued or running for this source",
                {"existing_job_id": exc.existing_job_id},
                status=409,
            ) from exc
        except KeyError as exc:
            raise ApiError("source_not_found", str(exc), status=404) from exc
        session.commit()
        return _serialize_job(job)

    @app.post("/api/v1/forecast-runs", status_code=202, response_model=JobResponse)
    def create_forecast_run(
        payload: ForecastRunRequest,
        session: Session = session_dependency,
    ) -> dict[str, Any]:
        options = {
            "lookback_days": payload.lookback_days,
            "max_articles": payload.max_articles,
            "model": payload.model,
            "temperature": payload.temperature,
        }
        try:
            job = ForecastJobService(session, settings).enqueue(
                contract=payload.contract,
                calibrate=payload.calibrate,
                calibration_options={key: value for key, value in options.items() if value is not None},
                commodity_code=payload.commodity_code,
                forecast_provider=payload.forecast_provider,
                target_start_date=payload.target_start_date,
            )
        except ForecastJobConflictError as exc:
            raise ApiError(
                "forecast_conflict",
                "a forecast is already queued or running for this contract and target period",
                {"existing_job_id": exc.existing_job_id},
                status=409,
            ) from exc
        except KeyError as exc:
            raise ApiError("commodity_not_found", f"unknown forecast commodity: {exc.args[0]}", status=404) from exc
        except ForecastSelectionError as exc:
            raise ApiError("invalid_forecast_selection", str(exc), status=422) from exc
        session.commit()
        return _serialize_job(job)

    @app.get("/api/v1/forecast-runs", response_model=JobsResponse)
    def forecast_runs(
        session: Session = session_dependency,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        items, total = ForecastJobService(session, settings).list(page=page, page_size=page_size)
        return {
            "items": [_serialize_job(item) for item in items],
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    @app.get("/api/v1/forecast-runs/{run_id}", response_model=JobResponse)
    def forecast_run(run_id: str, session: Session = session_dependency) -> dict[str, Any]:
        try:
            return _serialize_job(ForecastJobService(session, settings).get(run_id))
        except ForecastJobNotFoundError as exc:
            raise ApiError("forecast_run_not_found", f"unknown forecast run: {run_id}", status=404) from exc

    @app.get("/api/v1/forecast-runs/{run_id}/result", response_model=ForecastResultResponse)
    def forecast_result(run_id: str, session: Session = session_dependency) -> dict[str, Any]:
        try:
            job = ForecastJobService(session, settings).get(run_id)
        except ForecastJobNotFoundError as exc:
            raise ApiError("forecast_run_not_found", f"unknown forecast run: {run_id}", status=404) from exc
        display = load_forecast_display(settings, job)
        if display is None:
            raise ApiError(
                "forecast_not_ready",
                "forecast result is not available yet",
                {"status": job.status},
                status=409,
            )
        return {"run": _serialize_job(job), **display}

    @app.get("/api/v1/forecast-runs/{run_id}/plot")
    def forecast_plot(run_id: str, session: Session = session_dependency) -> FileResponse:
        try:
            job = ForecastJobService(session, settings).get(run_id)
        except ForecastJobNotFoundError as exc:
            raise ApiError("forecast_run_not_found", f"unknown forecast run: {run_id}", status=404) from exc
        path = artifact_paths(settings, job)["plot"]
        if not path.is_file():
            raise ApiError("forecast_plot_not_ready", "forecast plot is not available yet", status=409)
        return FileResponse(path, media_type="image/png", filename=f"{job.payload.get('contract')}-forecast.png")

    @app.get("/api/v1/jobs", response_model=JobsResponse)
    def jobs(
        session: Session = session_dependency,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        kind: str | None = None,
        status: str | None = None,
        source_id: str | None = None,
    ) -> dict[str, Any]:
        statement = select(Job)
        if kind:
            statement = statement.where(Job.kind == kind)
        if status:
            statement = statement.where(Job.status == status)
        if source_id:
            statement = statement.where(Job.source_id == source_id)
        total = session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        items = session.scalars(
            statement.order_by(Job.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
        ).all()
        return {
            "items": [_serialize_job(item) for item in items],
            "page": page,
            "page_size": page_size,
            "total": total,
        }

    @app.get("/api/v1/jobs/{job_id}", response_model=JobResponse)
    def job(job_id: str, session: Session = session_dependency) -> dict[str, Any]:
        try:
            return _serialize_job(JobService(session).get(job_id))
        except JobNotFoundError as exc:
            raise ApiError("job_not_found", f"unknown job: {job_id}", status=404) from exc

    @app.get("/api/v1/jobs/{job_id}/events", response_model=list[JobEventResponse])
    def job_events(
        job_id: str,
        session: Session = session_dependency,
    ) -> list[dict[str, Any]]:
        try:
            JobService(session).get(job_id)
        except JobNotFoundError as exc:
            raise ApiError("job_not_found", f"unknown job: {job_id}", status=404) from exc
        items = session.scalars(
            select(JobEvent).where(JobEvent.job_id == job_id).order_by(JobEvent.created_at, JobEvent.id)
        ).all()
        return [_serialize_event(item) for item in items]

    @app.get("/api/v1/articles", response_model=ArticlesResponse)
    def articles(
        session: Session = session_dependency,
        commodity: str | None = None,
        source_id: str | None = None,
        content_type: str | None = None,
        event_type: str | None = None,
        price_echo: bool | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        keyword: str | None = None,
        include_duplicates: bool = False,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ) -> dict[str, Any]:
        result = Catalog(session).list_articles(
            commodity=commodity,
            source_id=source_id,
            content_type=content_type,
            event_type=event_type,
            price_echo=price_echo,
            date_from=date_from,
            date_to=date_to,
            keyword=keyword,
            include_duplicates=include_duplicates,
            page=page,
            page_size=page_size,
        )
        return {
            "items": [_serialize_article(item) for item in result.items],
            "page": result.page,
            "page_size": result.page_size,
            "total": result.total,
        }

    @app.get("/api/v1/articles/facets", response_model=ArticlesFacetsResponse)
    def article_facets(session: Session = session_dependency) -> dict[str, list[str]]:
        return Catalog(session).article_facets()

    @app.get("/api/v1/articles/{article_id}", response_model=ArticleDetailResponse)
    def article(article_id: int, session: Session = session_dependency) -> dict[str, Any]:
        item = Catalog(session).get_article(article_id)
        if item is None:
            raise ApiError("article_not_found", f"unknown article: {article_id}", status=404)
        return _serialize_article(item, detail=True)

    @app.get("/api/v1/schedules", response_model=list[ScheduleResponse])
    def schedules(session: Session = session_dependency) -> list[dict[str, Any]]:
        return [
            _serialize_schedule(session, item)
            for item in session.scalars(select(Schedule).order_by(Schedule.name)).all()
        ]

    @app.post("/api/v1/schedules", status_code=201, response_model=ScheduleResponse)
    def create_schedule(
        payload: ScheduleCreate,
        session: Session = session_dependency,
    ) -> dict[str, Any]:
        _validate_schedule_values(
            session,
            source_id=payload.source_id,
            cron_expression=payload.cron_expression,
            timezone=payload.timezone,
        )
        item = Schedule(id=str(uuid.uuid4()), **payload.model_dump())
        session.add(item)
        session.commit()
        return _serialize_schedule(session, item)

    @app.patch("/api/v1/schedules/{schedule_id}", response_model=ScheduleResponse)
    def patch_schedule(
        schedule_id: str,
        payload: SchedulePatch,
        session: Session = session_dependency,
    ) -> dict[str, Any]:
        item = session.get(Schedule, schedule_id)
        if item is None:
            raise ApiError("schedule_not_found", f"unknown schedule: {schedule_id}", status=404)
        updates = payload.model_dump(exclude_unset=True)
        candidate = {
            "source_id": updates.get("source_id", item.source_id),
            "cron_expression": updates.get("cron_expression", item.cron_expression),
            "timezone": updates.get("timezone", item.timezone),
        }
        _validate_schedule_values(session, **candidate)
        for key, value in updates.items():
            setattr(item, key, value)
        session.commit()
        return _serialize_schedule(session, item)

    @app.delete("/api/v1/schedules/{schedule_id}", status_code=204)
    def delete_schedule(
        schedule_id: str,
        session: Session = session_dependency,
    ) -> Response:
        item = session.get(Schedule, schedule_id)
        if item is None:
            raise ApiError("schedule_not_found", f"unknown schedule: {schedule_id}", status=404)
        session.execute(delete(ScheduleRun).where(ScheduleRun.schedule_id == schedule_id))
        session.delete(item)
        session.commit()
        return Response(status_code=204)

    def serve_frontend(path: str) -> Response:
        """Serve built assets and fall back to index.html for client routes."""

        if path == "" or path == "/":
            relative_path = Path("index.html")
        else:
            relative_path = Path(path)
        if relative_path.is_absolute() or ".." in relative_path.parts:
            return JSONResponse(status_code=404, content=_error_payload("not_found", "resource not found"))
        if path == "api" or path.startswith("api/"):
            return JSONResponse(status_code=404, content=_error_payload("not_found", "API route not found"))

        dist_dir = settings.resolved_frontend_dist_dir()
        if not dist_dir.is_dir():
            if path in {"", "/"}:
                return JSONResponse(
                    status_code=503,
                    content=_error_payload(
                        "frontend_not_built",
                        "frontend build is unavailable; run npm run build in frontend",
                    ),
                )
            return Response(status_code=404)

        candidate = (dist_dir / relative_path).resolve()
        try:
            candidate.relative_to(dist_dir.resolve())
        except ValueError:
            return JSONResponse(status_code=404, content=_error_payload("not_found", "resource not found"))
        if candidate.is_file():
            headers = {"Cache-Control": "public, max-age=31536000, immutable"} if "assets" in relative_path.parts else {
                "Cache-Control": "no-cache"
            }
            return FileResponse(candidate, headers=headers)

        index = dist_dir / "index.html"
        if not index.is_file():
            if path in {"", "/"}:
                return JSONResponse(
                    status_code=503,
                    content=_error_payload(
                        "frontend_not_built",
                        "frontend build is unavailable; run npm run build in frontend",
                    ),
                )
            return Response(status_code=404)
        return FileResponse(index, headers={"Cache-Control": "no-cache"})

    @app.get("/", include_in_schema=False)
    def frontend_root() -> Response:
        return serve_frontend("")

    @app.get("/{frontend_path:path}", include_in_schema=False)
    def frontend_path(frontend_path: str) -> Response:
        return serve_frontend(frontend_path)

    return app


app = create_app()
