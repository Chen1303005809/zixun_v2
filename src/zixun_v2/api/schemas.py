from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class ResponseModel(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="forbid")


class ErrorBody(ResponseModel):
    code: str
    message: str
    details: dict[str, Any] = Field(default_factory=dict)


class ErrorResponse(ResponseModel):
    error: ErrorBody


class HealthResponse(ResponseModel):
    status: str


class CommodityResponse(ResponseModel):
    code: str
    name: str
    aliases: list[str]
    sector: str
    futures_prefix: str
    news_count: int = Field(ge=0)


class SourceResponse(ResponseModel):
    id: str
    name: str
    adapter: str
    profile: str
    config: dict[str, Any]
    config_hash: str
    configured: bool
    enabled: bool
    checkpoint: dict[str, Any] | None
    last_success_at: datetime | None
    consecutive_failures: int
    health_status: str
    last_error_code: str | None
    last_error_message: str | None


class CommodityTagResponse(ResponseModel):
    code: str
    name: str
    classification_basis: str


class RawSnapshotResponse(ResponseModel):
    id: int
    request_url: str
    content_sha256: str
    snapshot_kind: str
    storage_path: str | None
    http_status: int | None
    parse_status: str
    error_code: str | None
    first_seen_at: datetime
    last_seen_at: datetime


class ArticleResponse(ResponseModel):
    id: int
    source_id: str
    identity_key: str
    canonical_url: str
    title: str
    summary: str | None
    published_at: datetime | None
    first_seen_at: datetime
    available_at: datetime
    ingest_mode: str
    content_type: str
    event_type: str | None
    price_echo: bool
    source_sections: list[str]
    duplicate_of_id: int | None
    commodities: list[CommodityTagResponse]


class ArticleDetailResponse(ArticleResponse):
    body_text: str
    content_hash: str
    parser_version: str
    raw_snapshots: list[RawSnapshotResponse]


class JobResponse(ResponseModel):
    id: str
    kind: str
    source_id: str | None
    mode: str
    pages: int
    status: str
    attempt: int
    max_attempts: int
    requested_by: str
    stats: dict[str, Any]
    error_code: str | None
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    heartbeat_at: datetime | None
    finished_at: datetime | None
    contract: str | None = None
    forecast_provider: str | None = None
    calibrate: bool | None = None
    target_days: list[str] | None = None


class JobEventResponse(ResponseModel):
    id: int
    job_id: str
    level: str
    code: str
    message: str
    details: dict[str, Any] | None
    created_at: datetime


class ScheduleRunSummaryResponse(ResponseModel):
    id: int
    due_at: datetime
    job_id: str | None
    job_status: str | None
    job_finished_at: datetime | None
    error_code: str | None
    created_at: datetime


class ScheduleResponse(ResponseModel):
    id: str
    name: str
    source_id: str | None
    cron_expression: str
    timezone: str
    mode: str
    pages: int
    enabled: bool
    next_run_at: datetime | None
    recent_run: ScheduleRunSummaryResponse | None
    created_at: datetime
    updated_at: datetime


class OverviewResponse(ResponseModel):
    article_count: int
    today_new: int
    configured_source_count: int
    enabled_source_count: int
    active_job_count: int
    task_status_counts: dict[str, int]
    enabled_schedule_count: int
    commodity_counts: dict[str, int]
    source_health: list[SourceResponse]
    recent_failures: list[JobResponse]


class ArticlesResponse(ResponseModel):
    items: list[ArticleResponse]
    page: int
    page_size: int
    total: int


class JobsResponse(ResponseModel):
    items: list[JobResponse]
    page: int
    page_size: int
    total: int


class ForecastDayResponse(ResponseModel):
    day: int
    up_probability: float
    predicted_return: float


class ForecastSummaryResponse(ResponseModel):
    instrument: str
    provider_id: str
    model_version: str
    origin_timestamp: str
    origin_close: float
    target_days: list[str]
    target_close_at: list[str]
    days: list[ForecastDayResponse]


class CalibrationMetricResponse(ResponseModel):
    up_probability: float
    predicted_return: float


class CalibrationShiftResponse(ResponseModel):
    prob: float
    return_: float = Field(alias="return")

    model_config = ConfigDict(from_attributes=True, extra="forbid", populate_by_name=True)


class CalibrationDayResponse(ResponseModel):
    day: int
    target_close_at: str
    original: CalibrationMetricResponse
    calibrated: CalibrationMetricResponse
    applied_shift: CalibrationShiftResponse
    agreement: str
    direction_flipped: bool


class CalibrationSourceResponse(ResponseModel):
    id: int
    publish_time: str
    publish_time_at: str
    available_at: str
    effective_age_hours: float
    eligible_endpoint_indices: list[int]
    eligible_target_close_at: list[str]
    event_type: str
    price_echo: bool
    event_key: str | None
    abstain_recommended: bool
    title: str
    report_type: str | None
    canonical_url: str


class CalibrationMetaResponse(ResponseModel):
    calibration_version: str | None = None
    generated_at: str | None = None
    timezone: str | None = None
    config: dict[str, Any] | None = None
    commodity_fallback: bool | None = None
    commodity_queried: list[str] | None = None
    skipped_reason: str | None = None
    llm_error: str | None = None
    llm_model: str | None = None
    llm_tokens: dict[str, int] | None = None
    llm_attempts: int | None = None


class CalibrationForecastResponse(ResponseModel):
    instrument: str
    provider_id: str | None = None
    model_version: str | None = None
    commodity_code: str
    commodity_label: str
    origin_timestamp: str
    forecast_origin: str
    origin_trading_day: str
    origin_close: float
    target_days: list[str]
    target_close_at: list[str]


class CalibrationResponse(ResponseModel):
    meta: CalibrationMetaResponse
    forecast: CalibrationForecastResponse
    view: str
    confidence: float
    commentary: str
    days: list[CalibrationDayResponse]
    sources: list[CalibrationSourceResponse]


class ForecastResultResponse(ResponseModel):
    run: JobResponse
    forecast: ForecastSummaryResponse
    calibration: CalibrationResponse | None
    has_plot: bool


class ArticlesFacetsResponse(ResponseModel):
    content_types: list[str]
    event_types: list[str]


class SchedulePageResponse(ResponseModel):
    items: list[ScheduleResponse]
