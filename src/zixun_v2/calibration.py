"""Forecast-origin-safe news calibration backed by the v2 article catalogue.

The numerical forecast artifact is produced by the selected v2 forecast
provider. This module deliberately owns the other half of the contract: it
maps an instrument to v2's commodity catalogue, admits only information
available at the forecast origin, asks an OpenAI-compatible LLM for bounded
shifts, and writes an auditable ``calibration.json`` alongside the forecast
artifact.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from zixun_v2.models import Article, ArticleCommodity, Commodity, Source
from zixun_v2.settings import Settings

LOGGER = logging.getLogger(__name__)
SHANGHAI = ZoneInfo("Asia/Shanghai")
DEFAULT_BAR_DURATION = timedelta(hours=1)
CLOSE_FEATURE_INDEX = 3


class ForecastLoadError(ValueError):
    """A forecast artifact does not satisfy the three-checkpoint contract."""


class CalibrationError(RuntimeError):
    """A calibration cannot be run against the supplied artifact or catalogue."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class LLMConfigError(CalibrationError):
    def __init__(self, message: str) -> None:
        super().__init__("llm_config_error", message)


class LLMCallError(CalibrationError):
    def __init__(self, message: str) -> None:
        super().__init__("llm_call_failed", message)


class CalibrationParseError(CalibrationError):
    def __init__(self, message: str) -> None:
        super().__init__("llm_invalid_schema", message)


def parse_shanghai_datetime(value: Any, *, required: bool = False) -> datetime | None:
    """Parse a timestamp while preserving an explicit timezone when provided."""

    if value is None or value == "":
        if required:
            raise ValueError("missing datetime")
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime(value.year, value.month, value.day)
    else:
        to_python = getattr(value, "to_pydatetime", None)
        if callable(to_python):
            parsed = to_python()
        else:
            text = str(value).strip().replace("/", "-")
            if text.endswith("Z"):
                text = f"{text[:-1]}+00:00"
            try:
                parsed = datetime.fromisoformat(text)
            except ValueError:
                parsed = None
                for fmt in (
                    "%Y-%m-%d %H:%M:%S",
                    "%Y-%m-%d %H:%M",
                    "%Y-%m-%dT%H:%M:%S",
                    "%Y-%m-%dT%H:%M",
                    "%Y-%m-%d",
                ):
                    try:
                        parsed = datetime.strptime(text, fmt)
                        break
                    except ValueError:
                        continue
                if parsed is None:
                    if required:
                        raise ValueError(f"invalid datetime: {value!r}") from None
                    return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return parsed.replace(tzinfo=SHANGHAI)
    return parsed.astimezone(SHANGHAI)


def format_shanghai_datetime(value: Any) -> str | None:
    parsed = parse_shanghai_datetime(value)
    return parsed.isoformat(timespec="seconds") if parsed else None


def _format_legacy_local_datetime(value: Any) -> str:
    parsed = parse_shanghai_datetime(value, required=True)
    return parsed.strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class AlignmentPolicy:
    timezone_name: str = "Asia/Shanghai"
    bar_duration: timedelta = DEFAULT_BAR_DURATION
    impact_window_hours: Mapping[str, float | None] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.timezone_name != "Asia/Shanghai":
            raise ValueError("only Asia/Shanghai is supported")
        if any(hours is not None and hours <= 0 for hours in self.impact_window_hours.values()):
            raise ValueError("impact windows must be positive or null")

    def window_for(self, event_type: str) -> timedelta | None:
        hours = self.impact_window_hours.get(event_type, self.impact_window_hours.get("default"))
        return timedelta(hours=hours) if hours is not None else None


@dataclass(frozen=True)
class CalibrationConfig:
    lookback_days: int = 3
    max_articles: int = 15
    fallback_to_sector: bool = True
    summary_cap: int = 200
    preview_cap: int = 160
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-chat"
    temperature: float = 0.3
    max_retries: int = 2
    timeout_seconds: float = 60.0
    max_prob_shift: float = 0.10
    max_return_shift: float = 0.015
    prob_clamp: tuple[float, float] = (0.0, 1.0)
    return_clamp: tuple[float, float] = (-0.10, 0.10)
    alignment_policy: AlignmentPolicy = field(default_factory=AlignmentPolicy)


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _pair(value: Any, default: tuple[float, float], label: str) -> tuple[float, float]:
    if value is None:
        return default
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) != 2:
        raise ValueError(f"{label} must contain two numbers")
    return float(value[0]), float(value[1])


def _env_value(name: str) -> str | None:
    for candidate in (f"ZIXUN_{name}", name):
        value = os.getenv(candidate)
        if value and value.strip():
            return value.strip()
    return None


def _env_int(name: str, default: int) -> int:
    value = _env_value(name)
    return int(value) if value is not None else default


def _env_float(name: str, default: float) -> float:
    value = _env_value(name)
    return float(value) if value is not None else default


def _env_bool(name: str, default: bool) -> bool:
    value = _env_value(name)
    if value is None:
        return default
    normalized = value.lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def load_calibration_config(settings: Settings, overrides: Mapping[str, Any] | None = None) -> CalibrationConfig:
    """Load stable YAML defaults, then environment and request-level overrides."""

    raw: Mapping[str, Any] = {}
    path = settings.resolved_calibration_config_path()
    if path.exists():
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise CalibrationError("calibration_config_invalid", f"cannot read {path}: {exc}") from exc
        if not isinstance(loaded, Mapping):
            raise CalibrationError("calibration_config_invalid", f"{path} must contain a mapping")
        raw = loaded

    retrieval = _mapping(raw.get("retrieval"))
    llm = _mapping(raw.get("llm"))
    calibration = _mapping(raw.get("calibration"))
    alignment = _mapping(raw.get("time_alignment"))
    windows = _mapping(alignment.get("impact_window_hours"))
    policy = AlignmentPolicy(
        timezone_name=str(alignment.get("timezone", "Asia/Shanghai")),
        bar_duration=timedelta(minutes=int(alignment.get("bar_duration_minutes", 60))),
        impact_window_hours={
            str(name): None if hours is None else float(hours) for name, hours in windows.items()
        },
    )
    config = CalibrationConfig(
        lookback_days=_env_int("CALIBRATION_LOOKBACK_DAYS", int(retrieval.get("lookback_days", 3))),
        max_articles=_env_int("CALIBRATION_MAX_ARTICLES", int(retrieval.get("max_articles", 15))),
        fallback_to_sector=_env_bool(
            "CALIBRATION_FALLBACK_TO_SECTOR",
            bool(retrieval.get("fallback_to_sector", retrieval.get("fallback_to_black_sector", True))),
        ),
        summary_cap=_env_int("CALIBRATION_SUMMARY_CAP", int(retrieval.get("summary_cap", 200))),
        preview_cap=_env_int("CALIBRATION_PREVIEW_CAP", int(retrieval.get("preview_cap", 160))),
        base_url=_env_value("CALIBRATION_BASE_URL") or str(llm.get("base_url", "https://api.deepseek.com/v1")),
        model=_env_value("CALIBRATION_MODEL") or str(llm.get("model", "deepseek-chat")),
        temperature=_env_float("CALIBRATION_TEMPERATURE", float(llm.get("temperature", 0.3))),
        max_retries=_env_int("CALIBRATION_MAX_RETRIES", int(llm.get("max_retries", 2))),
        timeout_seconds=_env_float("CALIBRATION_TIMEOUT_SECONDS", float(llm.get("timeout_seconds", 60))),
        max_prob_shift=_env_float("CALIBRATION_MAX_PROB_SHIFT", float(calibration.get("max_prob_shift", 0.10))),
        max_return_shift=_env_float(
            "CALIBRATION_MAX_RETURN_SHIFT", float(calibration.get("max_return_shift", 0.015))
        ),
        prob_clamp=_pair(calibration.get("prob_clamp"), (0.0, 1.0), "calibration.prob_clamp"),
        return_clamp=_pair(calibration.get("return_clamp"), (-0.10, 0.10), "calibration.return_clamp"),
        alignment_policy=policy,
    )
    if config.lookback_days < 1 or config.max_articles < 1:
        raise CalibrationError("calibration_config_invalid", "lookback_days and max_articles must be positive")
    if overrides:
        allowed = {
            "lookback_days",
            "max_articles",
            "fallback_to_sector",
            "model",
            "temperature",
            "max_retries",
        }
        requested = {key: value for key, value in overrides.items() if key in allowed and value is not None}
        config = replace(config, **requested)
    return config


@dataclass(frozen=True)
class ForecastEndpoint:
    index: int
    day: int
    trading_day: str
    target_close_at: datetime

    def __post_init__(self) -> None:
        object.__setattr__(self, "target_close_at", parse_shanghai_datetime(self.target_close_at, required=True))

    @property
    def target_close_at_iso(self) -> str:
        return self.target_close_at.isoformat(timespec="seconds")


@dataclass(frozen=True)
class DayForecast:
    day: int
    up_probability: float
    predicted_return: float
    predicted_return_source: str
    target_close_at: datetime


@dataclass(frozen=True)
class ForecastSnapshot:
    instrument: str
    origin_timestamp: str
    origin_trading_day: str
    origin_close: float
    target_days: tuple[str, str, str]
    days: tuple[DayForecast, DayForecast, DayForecast]
    target_close_at: tuple[datetime, datetime, datetime]
    provider_id: str = "kronos"
    model_version: str = "legacy"

    @property
    def forecast_origin(self) -> datetime:
        return parse_shanghai_datetime(self.origin_timestamp, required=True)

    @property
    def endpoints(self) -> tuple[ForecastEndpoint, ForecastEndpoint, ForecastEndpoint]:
        return tuple(
            ForecastEndpoint(index=index, day=index + 1, trading_day=self.target_days[index], target_close_at=close_at)
            for index, close_at in enumerate(self.target_close_at)
        )  # type: ignore[return-value]


def _compute_returns_from_path(path: Sequence[Any], day_end_indices: Sequence[Any], origin_close: float) -> list[float]:
    if origin_close == 0:
        raise ForecastLoadError("origin_close cannot be zero")
    if len(day_end_indices) != 3:
        raise ForecastLoadError("day_end_indices must contain three elements")
    returns: list[float] = []
    for raw_index in day_end_indices:
        index = int(raw_index)
        if index < 0 or index >= len(path):
            raise ForecastLoadError("day_end_index is outside the predicted path")
        row = path[index]
        if not isinstance(row, Sequence) or len(row) <= CLOSE_FEATURE_INDEX:
            raise ForecastLoadError("predicted path row has no close value")
        returns.append(float(row[CLOSE_FEATURE_INDEX]) / origin_close - 1.0)
    return returns


def _compute_returns_from_close_path(
    path: Sequence[Any], day_end_indices: Sequence[Any], origin_close: float
) -> list[float]:
    if origin_close == 0:
        raise ForecastLoadError("origin_close cannot be zero")
    if len(day_end_indices) != 3:
        raise ForecastLoadError("day_end_indices must contain three elements")
    try:
        values = [float(value) for value in path]
    except (TypeError, ValueError) as exc:
        raise ForecastLoadError("predicted close path contains non-numeric values") from exc
    returns: list[float] = []
    for raw_index in day_end_indices:
        index = int(raw_index)
        if index < 0 or index >= len(values):
            raise ForecastLoadError("day_end_index is outside the predicted close path")
        returns.append(values[index] / origin_close - 1.0)
    return returns


def _three_values(value: Any, label: str) -> list[float] | None:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) != 3:
        return None
    try:
        return [float(item) for item in value]
    except (TypeError, ValueError):
        raise ForecastLoadError(f"{label} must contain three numeric values") from None


def _extract_probabilities(prediction: Mapping[str, Any]) -> list[float]:
    for field_name in ("up_probabilities", "day_up_probabilities"):
        values = _three_values(prediction.get(field_name), f"prediction.{field_name}")
        if values is not None:
            return values
    probabilities: list[float] = []
    for day in (1, 2, 3):
        try:
            probabilities.append(float(prediction[f"day{day}_up_probability"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise ForecastLoadError(f"forecast artifact has no day{day}_up_probability") from exc
    return probabilities


def _extract_predicted_returns(
    prediction: Mapping[str, Any], metrics: Mapping[str, Any]
) -> tuple[list[float], list[str]]:
    endpoints = _mapping(metrics.get("endpoints"))
    if not endpoints:
        endpoints = _mapping(_mapping(_mapping(metrics.get("three_day")).get("kronos")).get("endpoints"))
    if all(isinstance(endpoints.get(f"day{day}"), Mapping) for day in (1, 2, 3)):
        try:
            return [float(_mapping(endpoints[f"day{day}"])["predicted_return"]) for day in (1, 2, 3)], ["metrics"] * 3
        except (KeyError, TypeError, ValueError):
            pass
    direct = _three_values(prediction.get("predicted_returns"), "prediction.predicted_returns")
    if direct is not None:
        return direct, ["predicted_returns"] * 3
    raw_indices = prediction.get("day_end_indices")
    if not isinstance(raw_indices, list) or len(raw_indices) != 3:
        raise ForecastLoadError("prediction.day_end_indices must contain three elements")
    origin_close = prediction.get("origin_close")
    if origin_close is None:
        raise ForecastLoadError("prediction.origin_close is required")
    for path_field in ("p50_close", "predicted_close", "median_close"):
        path = prediction.get(path_field)
        if isinstance(path, list):
            try:
                return _compute_returns_from_close_path(path, raw_indices, float(origin_close)), [path_field] * 3
            except (ForecastLoadError, TypeError, ValueError):
                continue
    for path_field in ("predicted_path", "median_path", "mean_path"):
        path = prediction.get(path_field)
        if not isinstance(path, list):
            continue
        try:
            return _compute_returns_from_path(path, raw_indices, float(origin_close)), [path_field] * 3
        except (ForecastLoadError, TypeError, ValueError):
            continue
    raise ForecastLoadError("no usable three-day predicted close path")


def _extract_target_close_at(
    prediction: Mapping[str, Any], target_days: tuple[str, str, str]
) -> tuple[datetime, datetime, datetime]:
    explicit = prediction.get("target_close_at")
    if isinstance(explicit, list) and len(explicit) == 3:
        return tuple(parse_shanghai_datetime(value, required=True) for value in explicit)  # type: ignore[return-value]
    indices = prediction.get("day_end_indices")
    if not isinstance(indices, list) or len(indices) != 3:
        raise ForecastLoadError("forecast is missing target_close_at and day_end_indices")
    close_timestamps = prediction.get("target_close_timestamps")
    if isinstance(close_timestamps, list):
        try:
            return tuple(parse_shanghai_datetime(close_timestamps[int(index)], required=True) for index in indices)  # type: ignore[return-value]
        except (IndexError, TypeError, ValueError) as exc:
            raise ForecastLoadError("prediction.target_close_timestamps is invalid") from exc
    bar_timestamps = prediction.get("target_timestamps")
    if isinstance(bar_timestamps, list):
        try:
            values = tuple(parse_shanghai_datetime(bar_timestamps[int(index)], required=True) for index in indices)
        except (IndexError, TypeError, ValueError) as exc:
            raise ForecastLoadError("prediction.target_timestamps is invalid") from exc
        if any(value.strftime("%H:%M:%S") != "14:00:00" for value in values):
            raise ForecastLoadError("legacy forecast endpoints do not reach the 15:00 close")
        return tuple(value + DEFAULT_BAR_DURATION for value in values)  # type: ignore[return-value]
    return tuple(parse_shanghai_datetime(f"{day} 15:00:00", required=True) for day in target_days)  # type: ignore[return-value]


def load_forecast(path: Path | str) -> ForecastSnapshot:
    source = Path(path)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ForecastLoadError(f"forecast_result.json does not exist: {source}") from exc
    except json.JSONDecodeError as exc:
        raise ForecastLoadError(f"cannot parse forecast_result.json: {exc}") from exc
    if not isinstance(payload, Mapping):
        raise ForecastLoadError("forecast_result.json must be an object")
    prediction = _mapping(payload.get("prediction"))
    model = _mapping(payload.get("model"))
    if prediction:
        provider_id = str(model.get("provider_id") or prediction.get("provider_id") or "unknown")
        model_version = str(model.get("model_version") or prediction.get("model_version") or "unknown")
    else:
        # Existing artifacts predate the generic provider contract and keep
        # their payload under ``kronos``.
        prediction = _mapping(payload.get("kronos"))
        provider_id = "kronos"
        model_version = "legacy"
    if not prediction:
        raise ForecastLoadError("forecast_result.json is missing prediction")
    instrument = str(prediction.get("instrument") or _mapping(payload.get("source")).get("instrument") or "").strip()
    if not instrument:
        raise ForecastLoadError("forecast artifact has no instrument")
    origin_raw = prediction.get("forecast_origin") or prediction.get("origin_timestamp")
    if origin_raw is None:
        raise ForecastLoadError("forecast artifact has no forecast origin")
    origin = parse_shanghai_datetime(origin_raw, required=True)
    target_raw = prediction.get("target_days")
    if not isinstance(target_raw, list) or len(target_raw) != 3:
        raise ForecastLoadError("prediction.target_days must contain three elements")
    target_days = tuple(
        (parse_shanghai_datetime(value).date().isoformat() if parse_shanghai_datetime(value) else str(value)[:10])
        for value in target_raw
    )
    origin_close = prediction.get("origin_close")
    if origin_close is None:
        raise ForecastLoadError("forecast artifact has no origin_close")
    probabilities = _extract_probabilities(prediction)
    returns, return_sources = _extract_predicted_returns(prediction, _mapping(payload.get("metrics")))
    close_at = _extract_target_close_at(prediction, target_days)  # type: ignore[arg-type]
    days = tuple(
        DayForecast(
            day=day,
            up_probability=probabilities[day - 1],
            predicted_return=returns[day - 1],
            predicted_return_source=return_sources[day - 1],
            target_close_at=close_at[day - 1],
        )
        for day in (1, 2, 3)
    )
    return ForecastSnapshot(
        instrument=instrument,
        origin_timestamp=format_shanghai_datetime(origin) or str(origin_raw),
        origin_trading_day=str(prediction.get("origin_trading_day") or origin.date().isoformat()),
        origin_close=float(origin_close),
        target_days=target_days,  # type: ignore[arg-type]
        days=days,  # type: ignore[arg-type]
        target_close_at=close_at,
        provider_id=provider_id,
        model_version=model_version,
    )


PREFIX_RE = re.compile(r"^([A-Za-z]+)")
EVENT_KEY_NOISE = re.compile(r"(?:mysteel|快讯|跟踪|后续|最新|消息|：|:|\s+)", re.IGNORECASE)


def extract_contract_prefix(instrument: str) -> str:
    match = PREFIX_RE.match(instrument.strip())
    return match.group(1).lower() if match else ""


def commodity_for_instrument(session: Session, instrument: str) -> Commodity | None:
    prefix = extract_contract_prefix(instrument)
    if not prefix:
        return None
    return session.scalar(select(Commodity).where(Commodity.futures_prefix == prefix, Commodity.configured.is_(True)))


def _event_type(article: Article, report_type: str | None) -> str:
    if article.event_type:
        return article.event_type
    text = f"{article.title} {article.summary or ''} {article.body_text[:500]}"
    if report_type in {"daily", "analysis"} or any(word in text for word in ("复盘", "早报", "午报", "晚报")):
        return "daily_recap"
    if report_type in {"weekly", "monthly"}:
        return f"{report_type}_data"
    if any(word in text for word in ("事故", "灾害", "爆炸")):
        return "accident"
    if any(word in text for word in ("运输中断", "铁路中断", "港口中断", "闭关", "通关")):
        return "transport_disruption"
    if any(word in text for word in ("政策", "通知", "环保")):
        return "policy"
    if any(word in text for word in ("停产", "复产", "检修", "限产", "减产")):
        return "production_event"
    if any(word in text for word in ("提涨", "提降", "调价", "结算价")):
        return "price_adjustment"
    if any(word in text for word in ("发运", "离港", "到港")):
        return "shipment_arrival"
    if any(word in text for word in ("库存", "产量", "开工", "产能利用率", "调研")):
        return "supply_data"
    return report_type or "unknown"


def _event_key(title: str, event_type: str) -> str | None:
    if event_type in {"unknown", "daily_recap", "weekly_data", "monthly_data", "supply_data"}:
        return None
    normalized = EVENT_KEY_NOISE.sub("", title).lower()
    return normalized or None


@dataclass(frozen=True)
class ArticleDigest:
    id: int
    title: str
    report_type: str | None
    ai_summary: str
    preview: str
    canonical_url: str
    publish_time: str
    publish_time_at: str
    available_at: str
    effective_age_hours: float
    eligible_endpoint_indices: tuple[int, ...]
    eligible_target_close_at: tuple[str, ...]
    event_type: str
    price_echo: bool
    event_key: str | None
    abstain_recommended: bool


@dataclass(frozen=True)
class RetrievalMeta:
    commodity_queried: tuple[str, ...]
    commodity_fallback: bool
    date_from: str
    date_to: str
    total_found: int
    forecast_origin: str
    target_close_at: tuple[str, ...]
    excluded_after_origin: int = 0
    duplicates_removed: int = 0
    abstain_reason: str | None = None


def _article_rows(
    session: Session,
    commodity_codes: Sequence[str],
    *,
    date_from: datetime,
    forecast_origin: datetime,
    limit: int,
) -> list[tuple[Article, Source]]:
    statement = (
        select(Article, Source)
        .join(ArticleCommodity, ArticleCommodity.article_id == Article.id)
        .join(Source, Source.id == Article.source_id)
        .where(
            ArticleCommodity.commodity_code.in_(commodity_codes),
            Article.available_at >= date_from,
            Article.available_at <= forecast_origin,
            Article.duplicate_of_id.is_(None),
        )
        .order_by(Article.available_at.desc(), Article.id.desc())
        .limit(limit)
    )
    rows: list[tuple[Article, Source]] = []
    seen_ids: set[int] = set()
    for article, source in session.execute(statement):
        if article.id not in seen_ids:
            rows.append((article, source))
            seen_ids.add(article.id)
    return rows


def _digest_for_article(
    article: Article,
    source: Source,
    *,
    forecast_origin: datetime,
    endpoints: Sequence[ForecastEndpoint],
    policy: AlignmentPolicy,
) -> tuple[ArticleDigest | None, str | None]:
    # Calibration's information barrier deliberately requires an article's
    # publisher-declared time. A backfilled first_seen_at alone is not evidence
    # that historic information was knowable at the model's forecast origin.
    if article.published_at is None:
        return None, "missing_publish_time"
    published = parse_shanghai_datetime(article.published_at, required=True)
    available = parse_shanghai_datetime(article.available_at, required=True)
    if available < published:
        available = published
    if available > forecast_origin:
        return None, "available_after_forecast_origin"
    report_type = str(source.config_json.get("report_type") or "").strip() or None
    event_type = _event_type(article, report_type)
    window = policy.window_for(event_type)
    latest = available + window if window else None
    eligible = [
        endpoint
        for endpoint in endpoints
        if endpoint.target_close_at >= available and (latest is None or endpoint.target_close_at <= latest)
    ]
    if not eligible:
        return None, "no_eligible_endpoint"
    text = f"{article.title} {article.summary or ''} {article.body_text[:500]}"
    inferred_echo = report_type in {"daily", "analysis"} or any(
        word in text for word in ("复盘", "行情回顾", "早报", "午报", "晚报", "收盘", "盘面")
    )
    return (
        ArticleDigest(
            id=article.id,
            title=article.title,
            report_type=report_type,
            ai_summary=(article.summary or "").strip(),
            preview=article.body_text.strip(),
            canonical_url=article.canonical_url,
            publish_time=_format_legacy_local_datetime(published),
            publish_time_at=format_shanghai_datetime(published) or "",
            available_at=format_shanghai_datetime(available) or "",
            effective_age_hours=(forecast_origin - available).total_seconds() / 3600.0,
            eligible_endpoint_indices=tuple(endpoint.index for endpoint in eligible),
            eligible_target_close_at=tuple(endpoint.target_close_at_iso for endpoint in eligible),
            event_type=event_type,
            price_echo=article.price_echo or inferred_echo,
            event_key=_event_key(article.title, event_type),
            abstain_recommended=(article.price_echo or inferred_echo),
        ),
        None,
    )


def _deduplicate_digests(digests: Sequence[ArticleDigest]) -> tuple[list[ArticleDigest], int]:
    kept: list[ArticleDigest] = []
    seen_keys: set[str] = set()
    for digest in sorted(digests, key=lambda item: (item.available_at, item.id)):
        if digest.event_key and digest.event_key in seen_keys:
            continue
        if digest.event_key:
            seen_keys.add(digest.event_key)
        if len((digest.ai_summary + digest.preview).strip()) >= 10 or digest.event_type not in {
            "unknown",
            "daily_recap",
        }:
            kept.append(digest)
    kept.sort(key=lambda item: (item.available_at, item.id), reverse=True)
    return kept, len(digests) - len(kept)


def retrieve_articles(
    session: Session,
    *,
    commodity: Commodity,
    snapshot: ForecastSnapshot,
    config: CalibrationConfig,
) -> tuple[list[ArticleDigest], RetrievalMeta]:
    origin = snapshot.forecast_origin
    date_from = origin - timedelta(days=config.lookback_days)
    endpoint_times = tuple(endpoint.target_close_at_iso for endpoint in snapshot.endpoints)

    def collect(codes: Sequence[str]) -> tuple[list[ArticleDigest], int, int]:
        rows = _article_rows(
            session,
            codes,
            date_from=date_from,
            forecast_origin=origin,
            limit=config.max_articles + 5,
        )
        candidates: list[ArticleDigest] = []
        excluded = 0
        for article, source in rows:
            digest, reason = _digest_for_article(
                article,
                source,
                forecast_origin=origin,
                endpoints=snapshot.endpoints,
                policy=config.alignment_policy,
            )
            if digest is not None:
                candidates.append(digest)
            elif reason == "available_after_forecast_origin":
                excluded += 1
        digests, duplicates = _deduplicate_digests(candidates)
        return digests, len(rows), excluded + duplicates

    codes = (commodity.code,)
    digests, total_found, omitted = collect(codes)
    queried = codes
    fallback = False
    if not digests and config.fallback_to_sector:
        fallback_codes = tuple(
            session.scalars(
                select(Commodity.code).where(
                    Commodity.configured.is_(True),
                    Commodity.sector == commodity.sector,
                    Commodity.code != commodity.code,
                )
            ).all()
        )
        if fallback_codes:
            fallback_digests, fallback_found, fallback_omitted = collect(fallback_codes)
            if fallback_digests:
                digests = fallback_digests
                total_found = fallback_found
                omitted += fallback_omitted
                queried = fallback_codes
                fallback = True
    reason = None if digests else "no_eligible_articles"
    return (
        digests[: config.max_articles],
        RetrievalMeta(
            commodity_queried=queried,
            commodity_fallback=fallback,
            date_from=format_shanghai_datetime(date_from) or "",
            date_to=format_shanghai_datetime(origin) or "",
            total_found=total_found,
            forecast_origin=format_shanghai_datetime(origin) or "",
            target_close_at=endpoint_times,
            duplicates_removed=omitted,
            abstain_reason=reason,
        ),
    )


SYSTEM_PROMPT = """你是一名商品产业基本面分析师，擅长结合产业资讯校准技术面预测。

你将收到选定预测模型固定 21 根 K 线路径上第 7、14、21 根的预测节点，
以及预测起点之前可获得的产业资讯。请基于资讯做“研判 + 温和数值校准”。

规则：
1. 只使用提供的资讯，不得编造来源或数据；资讯不足时就明说不确定。
2. 只有 available_at <= forecast_origin 的资讯才可使用。没有发布时间的资讯不得使用。
3. 资讯只能影响列出的、且 target_close_at >= available_at 的收盘端点。
4. price_echo=true 的日报/复盘主要重复预测起点前已经发生的价格变化，默认不对数值做新增调整。
5. 同一 event_key 的跟踪报道若没有新增事实，只采用首次披露。
6. 单个预测节点的上涨概率偏移不得超过 ±0.10，预测收益率偏移不得超过 ±0.015。
7. 严格按以下 JSON 结构返回，不要输出其他内容：
{
  "view": "bullish | bearish | range",
  "confidence": 0.0,
  "commentary": "120-300 字研判",
  "days": {
    "1": {"agreement": "agree | disagree", "prob_shift": 0.0, "return_shift": 0.0},
    "2": {"agreement": "agree | disagree", "prob_shift": 0.0, "return_shift": 0.0},
    "3": {"agreement": "agree | disagree", "prob_shift": 0.0, "return_shift": 0.0}
  }
}"""


def _render_article(index: int, article: ArticleDigest, config: CalibrationConfig) -> str:
    summary = article.ai_summary[: config.summary_cap]
    preview = article.preview[: config.preview_cap]
    text = summary or preview
    return "\n".join(
        [
            f"[{index}] {article.title}",
            f"    publish_time: {article.publish_time_at}  available_at: {article.available_at}",
            f"    可影响端点: {', '.join(article.eligible_target_close_at)}",
            "    事件类型: "
            f"{article.event_type}  price_echo: {str(article.price_echo).lower()}  "
            f"event_key: {article.event_key or '-'}",
            f"    内容: {text}",
        ]
    )


def build_messages(
    snapshot: ForecastSnapshot,
    commodity: Commodity,
    articles: Sequence[ArticleDigest],
    config: CalibrationConfig,
) -> list[dict[str, str]]:
    lines = [
        "【标的】",
        f"合约: {snapshot.instrument}（品种: {commodity.name}）",
        f"forecast_origin: {snapshot.origin_timestamp}  起点收盘价: {snapshot.origin_close}",
        "目标收盘端点:",
    ]
    for endpoint in snapshot.endpoints:
        lines.append(f"  D{endpoint.day}: {endpoint.trading_day} -> {endpoint.target_close_at_iso}")
    lines.extend(["", "【模型 21 根 K 线预测（第 7 / 14 / 21 根节点）】"])
    for day in snapshot.days:
        direction = "偏多" if day.up_probability >= 0.5 else "偏空"
        lines.append(
            f"第{day.day * 7}根 ({day.target_close_at.isoformat(timespec='seconds')}): "
            f"上涨概率 {day.up_probability:.2f} ({direction}), "
            f"预测收益率 {day.predicted_return:+.2%}"
        )
    lines.extend(["", f"【相关资讯（共 {len(articles)} 条）】"])
    for index, article in enumerate(articles, start=1):
        lines.append(_render_article(index, article, config))
    lines.extend(["", "请基于以上资讯，返回 JSON 校准结果。"])
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": "\n".join(lines)}]


@dataclass(frozen=True)
class LLMResponse:
    raw_text: str
    parsed: dict[str, Any] | None
    model: str
    prompt_tokens: int
    completion_tokens: int
    attempt: int


def _parse_json_safely(text: str) -> dict[str, Any] | None:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = candidate.split("\n", 1)[1] if "\n" in candidate else ""
        candidate = candidate.rsplit("```", 1)[0].strip()
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        pass
    depth = 0
    start = -1
    for index, character in enumerate(text):
        if character == "{":
            if depth == 0:
                start = index
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                try:
                    parsed = json.loads(text[start : index + 1])
                except json.JSONDecodeError:
                    start = -1
                    continue
                return parsed if isinstance(parsed, dict) else None
    return None


def call_llm(
    messages: list[dict[str, str]],
    config: CalibrationConfig,
    *,
    api_key: str | None = None,
) -> LLMResponse:
    resolved_api_key = (api_key or os.getenv("OPENAI_API_KEY") or "").strip()
    if not resolved_api_key:
        raise LLMConfigError("OPENAI_API_KEY is not configured")
    endpoint = config.base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = f"{endpoint}/chat/completions"
    last_error: Exception | None = None
    for attempt in range(1, config.max_retries + 2):
        try:
            response = httpx.post(
                endpoint,
                headers={"Authorization": f"Bearer {resolved_api_key}"},
                json={
                    "model": config.model,
                    "messages": messages,
                    "temperature": config.temperature,
                    "response_format": {"type": "json_object"},
                },
                timeout=config.timeout_seconds,
            )
            response.raise_for_status()
            payload = response.json()
            choices = payload.get("choices") if isinstance(payload, Mapping) else None
            if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
                raise LLMCallError("LLM returned no choices")
            content = _mapping(choices[0].get("message")).get("content")
            raw_text = str(content or "").strip()
            usage = _mapping(payload.get("usage"))
            return LLMResponse(
                raw_text=raw_text,
                parsed=_parse_json_safely(raw_text),
                model=config.model,
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
                attempt=attempt,
            )
        except (httpx.HTTPError, ValueError, LLMCallError) as exc:
            last_error = exc
            retryable = not isinstance(exc, httpx.HTTPStatusError) or exc.response.status_code in {
                429,
                500,
                502,
                503,
                504,
            }
            if attempt > config.max_retries or not retryable:
                break
            time.sleep(2 ** (attempt - 1))
    raise LLMCallError(str(last_error or "LLM request failed"))


VIEWS = {"bullish", "bearish", "range"}
AGREEMENTS = {"agree", "disagree"}


@dataclass(frozen=True)
class DayCalibration:
    day: int
    original_probability: float
    calibrated_probability: float
    original_return: float
    calibrated_return: float
    applied_prob_shift: float
    applied_return_shift: float
    agreement: str
    direction_flipped: bool
    target_close_at: datetime


@dataclass(frozen=True)
class CalibrationResult:
    view: str
    confidence: float
    commentary: str
    days: tuple[DayCalibration, DayCalibration, DayCalibration]
    commodity_fallback: bool
    commodity_queried: tuple[str, ...]
    used_articles: tuple[ArticleDigest, ...]


def _as_float(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CalibrationParseError(f"{field_name} must be numeric")
    return float(value)


def _clamp(value: float, lower: float, upper: float) -> float:
    return max(lower, min(upper, value))


def apply_calibration(
    snapshot: ForecastSnapshot,
    parsed: Mapping[str, Any],
    config: CalibrationConfig,
    *,
    commodity_fallback: bool,
    commodity_queried: tuple[str, ...],
    used_articles: Sequence[ArticleDigest],
) -> CalibrationResult:
    view = parsed.get("view")
    if view not in VIEWS:
        raise CalibrationParseError("view must be bullish, bearish, or range")
    confidence = _clamp(_as_float(parsed.get("confidence", 0.0), "confidence"), 0.0, 1.0)
    days_raw = parsed.get("days")
    if not isinstance(days_raw, Mapping):
        raise CalibrationParseError("days must be an object")
    results: list[DayCalibration] = []
    for snapshot_day in snapshot.days:
        raw = days_raw.get(str(snapshot_day.day))
        if not isinstance(raw, Mapping):
            raise CalibrationParseError(f"days.{snapshot_day.day} is missing")
        agreement = raw.get("agreement")
        if agreement not in AGREEMENTS:
            raise CalibrationParseError(f"days.{snapshot_day.day}.agreement is invalid")
        requested_probability = _as_float(raw.get("prob_shift", 0.0), f"days.{snapshot_day.day}.prob_shift")
        requested_return = _as_float(raw.get("return_shift", 0.0), f"days.{snapshot_day.day}.return_shift")
        probability = _clamp(
            snapshot_day.up_probability + _clamp(requested_probability, -config.max_prob_shift, config.max_prob_shift),
            *config.prob_clamp,
        )
        predicted_return = _clamp(
            snapshot_day.predicted_return + _clamp(requested_return, -config.max_return_shift, config.max_return_shift),
            *config.return_clamp,
        )
        results.append(
            DayCalibration(
                day=snapshot_day.day,
                original_probability=snapshot_day.up_probability,
                calibrated_probability=probability,
                original_return=snapshot_day.predicted_return,
                calibrated_return=predicted_return,
                applied_prob_shift=probability - snapshot_day.up_probability,
                applied_return_shift=predicted_return - snapshot_day.predicted_return,
                agreement=agreement,
                direction_flipped=(snapshot_day.up_probability > 0.5) != (probability > 0.5),
                target_close_at=snapshot_day.target_close_at,
            )
        )
    return CalibrationResult(
        view=str(view),
        confidence=confidence,
        commentary=str(parsed.get("commentary") or "").strip(),
        days=(results[0], results[1], results[2]),
        commodity_fallback=commodity_fallback,
        commodity_queried=commodity_queried,
        used_articles=tuple(used_articles),
    )


def passthrough_result(
    snapshot: ForecastSnapshot,
    *,
    commentary: str,
    commodity_fallback: bool = False,
    commodity_queried: tuple[str, ...] = (),
    used_articles: Sequence[ArticleDigest] = (),
) -> CalibrationResult:
    days = tuple(
        DayCalibration(
            day=item.day,
            original_probability=item.up_probability,
            calibrated_probability=item.up_probability,
            original_return=item.predicted_return,
            calibrated_return=item.predicted_return,
            applied_prob_shift=0.0,
            applied_return_shift=0.0,
            agreement="agree",
            direction_flipped=False,
            target_close_at=item.target_close_at,
        )
        for item in snapshot.days
    )
    return CalibrationResult(
        view="range",
        confidence=0.0,
        commentary=commentary,
        days=days,  # type: ignore[arg-type]
        commodity_fallback=commodity_fallback,
        commodity_queried=commodity_queried,
        used_articles=tuple(used_articles),
    )


def build_output(
    snapshot: ForecastSnapshot,
    commodity: Commodity,
    result: CalibrationResult,
    config: CalibrationConfig,
    *,
    skipped_reason: str | None = None,
    llm_error: str | None = None,
    llm_response: LLMResponse | None = None,
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "calibration_version": "2.1-v2",
        "generated_at": datetime.now(tz=ZoneInfo("UTC")).isoformat(timespec="seconds"),
        "timezone": "Asia/Shanghai",
        "config": {
            "lookback_days": config.lookback_days,
            "max_articles": config.max_articles,
            "max_prob_shift": config.max_prob_shift,
            "max_return_shift": config.max_return_shift,
            "time_alignment": {
                "timezone": config.alignment_policy.timezone_name,
                "bar_duration_minutes": config.alignment_policy.bar_duration.total_seconds() / 60,
                "impact_window_hours": dict(config.alignment_policy.impact_window_hours),
            },
        },
    }
    if result.commodity_fallback:
        meta["commodity_fallback"] = True
        meta["commodity_queried"] = list(result.commodity_queried)
    if skipped_reason:
        meta["skipped_reason"] = skipped_reason
    if llm_error:
        meta["llm_error"] = llm_error
    if llm_response:
        meta["llm_model"] = llm_response.model
        meta["llm_tokens"] = {
            "prompt": llm_response.prompt_tokens,
            "completion": llm_response.completion_tokens,
        }
        meta["llm_attempts"] = llm_response.attempt
    return {
        "meta": meta,
        "forecast": {
            "instrument": snapshot.instrument,
            "provider_id": snapshot.provider_id,
            "model_version": snapshot.model_version,
            "commodity_code": commodity.code,
            "commodity_label": commodity.name,
            "origin_timestamp": snapshot.origin_timestamp,
            "forecast_origin": snapshot.origin_timestamp,
            "origin_trading_day": snapshot.origin_trading_day,
            "origin_close": snapshot.origin_close,
            "target_days": list(snapshot.target_days),
            "target_close_at": [item.isoformat(timespec="seconds") for item in snapshot.target_close_at],
        },
        "view": result.view,
        "confidence": result.confidence,
        "commentary": result.commentary,
        "days": [
            {
                "day": day.day,
                "target_close_at": day.target_close_at.isoformat(timespec="seconds"),
                "original": {
                    "up_probability": round(day.original_probability, 6),
                    "predicted_return": round(day.original_return, 6),
                },
                "calibrated": {
                    "up_probability": round(day.calibrated_probability, 6),
                    "predicted_return": round(day.calibrated_return, 6),
                },
                "applied_shift": {
                    "prob": round(day.applied_prob_shift, 6),
                    "return": round(day.applied_return_shift, 6),
                },
                "agreement": day.agreement,
                "direction_flipped": day.direction_flipped,
            }
            for day in result.days
        ],
        "sources": [
            {
                "id": article.id,
                "publish_time": article.publish_time,
                "publish_time_at": article.publish_time_at,
                "available_at": article.available_at,
                "effective_age_hours": article.effective_age_hours,
                "eligible_endpoint_indices": list(article.eligible_endpoint_indices),
                "eligible_target_close_at": list(article.eligible_target_close_at),
                "event_type": article.event_type,
                "price_echo": article.price_echo,
                "event_key": article.event_key,
                "abstain_recommended": article.abstain_recommended,
                "title": article.title,
                "report_type": article.report_type,
                "canonical_url": article.canonical_url,
            }
            for article in result.used_articles
        ],
    }


def write_calibration(output: Mapping[str, Any], path: Path | str) -> Path:
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return destination


@dataclass(frozen=True)
class CalibrationExecution:
    output_path: Path
    status: str
    used_articles: int
    skipped_reason: str | None = None
    error_code: str | None = None
    error_message: str | None = None


def calibrate_forecast(
    session: Session,
    settings: Settings,
    forecast_path: Path,
    output_path: Path,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> CalibrationExecution:
    """Write a calibration artifact; recoverable LLM failures preserve raw forecast values."""

    snapshot = load_forecast(forecast_path)
    commodity = commodity_for_instrument(session, snapshot.instrument)
    if commodity is None:
        raise CalibrationError(
            "unknown_instrument",
            f"no configured commodity matches contract prefix {extract_contract_prefix(snapshot.instrument)!r}",
        )
    config = load_calibration_config(settings, overrides)
    articles, retrieval = retrieve_articles(session, commodity=commodity, snapshot=snapshot, config=config)
    if not articles:
        reason = retrieval.abstain_reason or "no_eligible_articles"
        result = passthrough_result(
            snapshot,
            commentary=f"无可用资讯（{reason}），跳过校准",
            commodity_fallback=retrieval.commodity_fallback,
            commodity_queried=retrieval.commodity_queried,
        )
        write_calibration(build_output(snapshot, commodity, result, config, skipped_reason=reason), output_path)
        return CalibrationExecution(output_path=output_path, status="skipped", used_articles=0, skipped_reason=reason)

    messages = build_messages(snapshot, commodity, articles, config)
    api_key = settings.resolved_openai_api_key()
    try:
        response = call_llm(messages, config, api_key=api_key)
        if response.parsed is None:
            retry_messages = [*messages]
            retry_messages[1] = {
                **retry_messages[1],
                "content": retry_messages[1]["content"] + "\n\n请只返回可解析的合法 JSON。",
            }
            response = call_llm(retry_messages, config, api_key=api_key)
        if response.parsed is None:
            raise CalibrationParseError("LLM returned invalid JSON twice")
        result = apply_calibration(
            snapshot,
            response.parsed,
            config,
            commodity_fallback=retrieval.commodity_fallback,
            commodity_queried=retrieval.commodity_queried,
            used_articles=articles,
        )
    except (LLMConfigError, LLMCallError, CalibrationParseError) as exc:
        result = passthrough_result(
            snapshot,
            commentary="LLM 校准未完成，已透传模型原值",
            commodity_fallback=retrieval.commodity_fallback,
            commodity_queried=retrieval.commodity_queried,
            used_articles=articles,
        )
        write_calibration(
            build_output(snapshot, commodity, result, config, llm_error=str(exc)),
            output_path,
        )
        return CalibrationExecution(
            output_path=output_path,
            status="degraded",
            used_articles=len(articles),
            error_code=exc.code,
            error_message=str(exc),
        )
    write_calibration(build_output(snapshot, commodity, result, config, llm_response=response), output_path)
    return CalibrationExecution(output_path=output_path, status="succeeded", used_articles=len(articles))
