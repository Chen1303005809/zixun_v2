"""Forecast-provider bridges and v2-owned forecast job/artifact helpers."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from zixun_v2.calibration import ForecastLoadError, ForecastSnapshot, extract_contract_prefix, load_forecast
from zixun_v2.forecast_providers import normalize_forecast_provider, provider_label
from zixun_v2.jobs import ACTIVE_JOB_STATUSES, JobConflictError, JobNotFoundError, JobService
from zixun_v2.kline_client import KlineClient, KlineClientError
from zixun_v2.models import Commodity, Job
from zixun_v2.settings import SHANGHAI, Settings

_CONTRACT_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9._-]*$")
_FORECAST_TARGET_BAR_ALLOWANCE = 21
_FORECAST_QUERY_END_TIME = 150000


class ForecastJobConflictError(JobConflictError):
    """The same contract and selected target period is already active."""


class ForecastJobNotFoundError(JobNotFoundError):
    pass


class ForecastExecutionError(RuntimeError):
    def __init__(self, code: str, message: str, *, log_tail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.log_tail = log_tail


class ForecastSelectionError(ValueError):
    """The selected sector, commodity, and contract do not agree."""


def resolve_forecast_provider(requested: Any = None) -> str:
    """Resolve and validate the provider captured by a forecast job.

    The default is deliberately code-owned. Model selection from the Web UI,
    API, or CLI is stored on each job and is never read from Settings.
    """

    if requested is not None and not isinstance(requested, str):
        raise ForecastSelectionError("forecast_provider must be a string")
    try:
        return normalize_forecast_provider(requested)
    except ValueError as exc:
        raise ForecastSelectionError(str(exc)) from exc


@dataclass(frozen=True)
class FetchedKline:
    """One in-memory K-line response for a forecast job.

    The payload is passed directly to the selected forecast bridge. Fresh responses are
    additionally cached under v2's ``data/kline``; the optional source path is
    audit metadata only and never becomes a prediction input path.
    """

    contract: str
    payload: dict[str, Any]
    bars: int
    requested_bars: int
    cycle_type: int
    source: str
    cache_path: Path | None = None
    fallback_path: Path | None = None
    provider_error: str | None = None
    end_date: int = 0
    end_time: int = 0

    def stats(self) -> dict[str, Any]:
        result: dict[str, Any] = {
            "kline_source": self.source,
            "kline_bars": self.bars,
            "kline_requested_bars": self.requested_bars,
            "kline_cycle_type": self.cycle_type,
        }
        if self.cache_path is not None:
            result["kline_cache_file"] = self.cache_path.name
        if self.fallback_path is not None:
            result["kline_fallback_file"] = self.fallback_path.name
        if self.provider_error:
            result["kline_provider_error"] = self.provider_error
        if self.end_date:
            result["kline_end_date"] = self.end_date
            result["kline_end_time"] = self.end_time
        return result


@dataclass(frozen=True)
class PredictionExecution:
    forecast_path: Path
    plot_path: Path | None
    paths_csv: Path | None
    metrics_path: Path | None
    command: tuple[str, ...]
    log_tail: str
    provider_id: str = "kronos"

    def stats(self) -> dict[str, Any]:
        return {
            "forecast_result": self.forecast_path.name,
            "forecast_plot": self.plot_path.name if self.plot_path else None,
            "forecast_paths": self.paths_csv.name if self.paths_csv else None,
            "metrics": self.metrics_path.name if self.metrics_path else None,
            "forecast_provider": self.provider_id,
            "prediction_log_tail": self.log_tail,
        }


def _normalise_contract(contract: str) -> str:
    value = contract.strip()
    if not _CONTRACT_PATTERN.fullmatch(value):
        raise ForecastSelectionError(
            "contract must start with a letter and contain only letters, digits, '.', '_' or '-'"
        )
    return value


def _following_trading_days(start: date, count: int) -> tuple[date, ...]:
    """Return weekday trading days strictly after ``start``.

    The quote provider is the authority for historical exchange closures.  We
    use the weekday calendar only to constrain near-future selections before a
    market session exists in the provider data.
    """

    days: list[date] = []
    cursor = start
    while len(days) < count:
        cursor += timedelta(days=1)
        if cursor.weekday() < 5:
            days.append(cursor)
    return tuple(days)


def _three_weekdays_starting_on(start: date) -> tuple[date, date, date]:
    if start.weekday() >= 5:
        raise ForecastSelectionError("target_start_date must be a weekday trading day")
    following = _following_trading_days(start, 2)
    return (start, following[0], following[1])


def forecast_target_days(
    target_start_date: date | str,
    *,
    today: date | None = None,
) -> tuple[str, str, str]:
    """Validate a selected start and return bounded request-window weekdays.

    The model itself always forecasts 21 bars.  Three weekdays are retained
    only to bound a historical provider query and preserve the job payload
    shape used by existing API consumers.  A user may replay historical dates;
    the selected start may be no farther than the third trading weekday after
    today's Shanghai date.
    """

    if isinstance(target_start_date, str):
        try:
            selected = date.fromisoformat(target_start_date)
        except ValueError as exc:
            raise ForecastSelectionError("target_start_date must use YYYY-MM-DD") from exc
    else:
        selected = target_start_date
    anchor = today or datetime.now(SHANGHAI).date()
    maximum_target = _following_trading_days(anchor, 3)[-1]
    if selected > maximum_target:
        raise ForecastSelectionError(
            "the target start cannot be later than the third trading day after today "
            f"({maximum_target.isoformat()})"
        )
    days = _three_weekdays_starting_on(selected)
    return tuple(value.isoformat() for value in days)  # type: ignore[return-value]


def forecast_kline_request_window(
    target_days: Sequence[str],
    *,
    context_bars: int,
    today: date | None = None,
) -> tuple[int, int, int]:
    """Build a bounded K-line query for a fixed 21-bar forecast horizon.

    The response needs the requested history before the first target day plus
    21 target bars. Queries whose
    target reaches today use the provider's ``EndDate=0`` latest-data mode:
    this provider returns an empty payload when asked for a future end date.
    Fully historical replays retain an explicit endpoint so their actual bars
    remain reproducible.
    """

    if context_bars < 1:
        raise ForecastSelectionError("K-line history bar count must be positive")
    if len(target_days) != 3:
        raise ForecastSelectionError("forecast job has no valid target request window")
    try:
        parsed_days = tuple(date.fromisoformat(value) for value in target_days)
    except ValueError as exc:
        raise ForecastSelectionError("forecast job has an invalid target request window") from exc
    if parsed_days[-1] >= (today or datetime.now(SHANGHAI).date()):
        return (context_bars + _FORECAST_TARGET_BAR_ALLOWANCE, 0, 0)
    endpoint = parsed_days[-1]
    return (
        context_bars + _FORECAST_TARGET_BAR_ALLOWANCE,
        int(endpoint.strftime("%Y%m%d")),
        _FORECAST_QUERY_END_TIME,
    )


def _commodity_for_selection(session: Session, *, contract: str, commodity_code: str) -> Commodity:
    commodity = session.get(Commodity, commodity_code)
    if commodity is None or not commodity.configured:
        raise KeyError(commodity_code)
    prefix = extract_contract_prefix(contract)
    if not prefix or prefix != commodity.futures_prefix:
        raise ForecastSelectionError(
            f"contract {contract!r} does not match selected commodity {commodity.name} ({commodity.futures_prefix})"
        )
    return commodity


def kline_cache_path(settings: Settings, contract: str, *, end_date: int = 0) -> Path:
    if end_date < 0:
        raise ForecastSelectionError("K-line end date must be non-negative")
    suffix = f"_{end_date:08d}" if end_date else ""
    return settings.resolved_kline_cache_dir() / f"kline_{_normalise_contract(contract).lower()}{suffix}.json"


def _validate_kline_payload(
    payload: Mapping[str, Any],
    contract: str,
    *,
    cycle_type: int | None = None,
) -> tuple[dict[str, Any], str, int]:
    returned_contract = str(payload.get("Ins") or contract).strip()
    if returned_contract.lower() != contract.lower():
        raise ForecastExecutionError(
            "kline_contract_mismatch",
            f"K-line payload returned {returned_contract!r} for requested contract {contract!r}",
        )
    records = payload.get("data")
    if not isinstance(records, list) or not records:
        raise ForecastExecutionError("kline_empty", f"K-line payload contains no bars for {contract}")
    if not all(isinstance(record, Mapping) for record in records):
        raise ForecastExecutionError("kline_invalid_payload", "K-line payload contains a non-object bar record")
    raw_cycle_type = payload.get("Ty")
    if raw_cycle_type is not None:
        try:
            returned_cycle_type = int(raw_cycle_type)
        except (TypeError, ValueError) as exc:
            raise ForecastExecutionError("kline_invalid_payload", "K-line payload has an invalid cycle type") from exc
        if cycle_type is not None and returned_cycle_type != cycle_type:
            raise ForecastExecutionError(
                "kline_cycle_mismatch",
                f"K-line payload returned cycle type {returned_cycle_type} for requested cycle type {cycle_type}",
            )
    normalized = dict(payload)
    normalized["Ins"] = returned_contract
    return normalized, returned_contract, len(records)


def _read_kline_payload(
    path: Path,
    contract: str,
    *,
    cycle_type: int | None = None,
) -> tuple[dict[str, Any], str, int] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, Mapping):
        return None
    try:
        return _validate_kline_payload(raw, contract, cycle_type=cycle_type)
    except ForecastExecutionError:
        return None


def _record_timestamp(record: Mapping[str, Any]) -> datetime | None:
    """Parse the provider's calendar timestamp when it is present."""

    raw_day = record.get("TeD")
    raw_time = record.get("T")
    if raw_day is None or raw_time is None:
        return None
    try:
        day = f"{int(str(raw_day).strip()):08d}"
        return datetime.strptime(f"{day} {str(raw_time).strip()}", "%Y%m%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def _window_kline_payload(
    payload: Mapping[str, Any],
    *,
    requested_bars: int,
    end_date: int,
    end_time: int,
) -> dict[str, Any] | None:
    """Keep only the bounded point-in-time window relevant to one forecast."""

    records = payload.get("data")
    if not isinstance(records, list):
        return None
    selected = [record for record in records if isinstance(record, Mapping)]
    if end_date:
        try:
            endpoint = datetime.strptime(f"{end_date:08d} {end_time:06d}", "%Y%m%d %H%M%S")
        except ValueError as exc:
            raise ForecastSelectionError("K-line query end date or time is invalid") from exc
        dated_records = [(record, _record_timestamp(record)) for record in selected]
        # Minimal test fixtures and malformed legacy data may not carry a
        # calendar date. In that case retain their ordering and let the bridge
        # validate the full record shape; valid provider data is always cut at
        # the selected endpoint to prevent future leakage.
        if any(timestamp is not None for _, timestamp in dated_records):
            selected = [
                record
                for record, timestamp in dated_records
                if timestamp is not None and timestamp <= endpoint
            ]
    if not selected:
        return None
    windowed = dict(payload)
    windowed["data"] = selected[-requested_bars:]
    return windowed


def _write_kline_cache(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        staged.write_text(json.dumps(dict(payload), ensure_ascii=False), encoding="utf-8")
        staged.replace(path)
    except OSError as exc:
        staged.unlink(missing_ok=True)
        raise ForecastExecutionError(
            "kline_cache_write_failed",
            f"cannot save K-line cache {path.name}: {exc}",
        ) from exc


def _fallback_kline(
    settings: Settings,
    *,
    contract: str,
    requested_bars: int,
    cycle_type: int,
    provider_error: str | None,
    end_date: int,
    end_time: int,
) -> FetchedKline | None:
    cache_path = kline_cache_path(settings, contract, end_date=end_date)
    generic_cache_path = kline_cache_path(settings, contract)
    cache_candidates = (
        (cache_path,) if cache_path == generic_cache_path else (cache_path, generic_cache_path)
    )
    for candidate_path in cache_candidates:
        cached = _read_kline_payload(candidate_path, contract, cycle_type=cycle_type)
        if cached is None:
            continue
        raw_payload, _, _ = cached
        payload = _window_kline_payload(
            raw_payload,
            requested_bars=requested_bars,
            end_date=end_date,
            end_time=end_time,
        )
        if payload is None:
            continue
        payload, returned_contract, bars = _validate_kline_payload(payload, contract, cycle_type=cycle_type)
        if candidate_path != cache_path:
            _write_kline_cache(cache_path, payload)
        return FetchedKline(
            contract=returned_contract,
            payload=payload,
            bars=bars,
            requested_bars=requested_bars,
            cycle_type=cycle_type,
            source="v2_cache",
            cache_path=cache_path,
            fallback_path=candidate_path,
            provider_error=provider_error,
            end_date=end_date,
            end_time=end_time,
        )
    return None


def fetch_kline_by_count(
    settings: Settings,
    *,
    contract: str,
    query_bars: int | None = None,
    cycle_type: int | None = None,
    end_date: int = 0,
    end_time: int = 0,
) -> FetchedKline:
    """Fetch a bounded point-in-time history from the provider or v2 cache."""

    normalised_contract = _normalise_contract(contract)
    requested_bars = settings.kline_history_bars if query_bars is None else query_bars
    if requested_bars < 1 or end_date < 0 or end_time < 0:
        raise ForecastSelectionError("K-line query values must be non-negative and bar count must be positive")
    actual_cycle_type = settings.kline_cycle_type if cycle_type is None else cycle_type
    live_error: str | None = None
    if settings.kline_host:
        request_id = uuid.uuid4().int & 0x7FFFFFFF
        if request_id == 0:
            request_id = 1
        try:
            with KlineClient(
                settings.kline_host,
                settings.kline_port,
                timeout_seconds=settings.kline_timeout_seconds,
                max_response_bytes=settings.kline_max_response_bytes,
            ) as client:
                response = client.request_history_by_count(
                    request_id,
                    normalised_contract,
                    cycle_type=actual_cycle_type,
                    query_count=requested_bars,
                    end_date=end_date,
                    end_time=end_time,
                )
            payload, _, _ = _validate_kline_payload(
                response,
                normalised_contract,
                cycle_type=actual_cycle_type,
            )
            payload = _window_kline_payload(
                payload,
                requested_bars=requested_bars,
                end_date=end_date,
                end_time=end_time,
            )
            if payload is None:
                raise ForecastExecutionError(
                    "kline_empty",
                    f"K-line payload contains no bars on or before the selected endpoint for {normalised_contract}",
                )
            payload, returned_contract, bars = _validate_kline_payload(
                payload,
                normalised_contract,
                cycle_type=actual_cycle_type,
            )
            cache_path = kline_cache_path(settings, normalised_contract, end_date=end_date)
            _write_kline_cache(cache_path, payload)
            return FetchedKline(
                contract=returned_contract,
                payload=payload,
                bars=bars,
                requested_bars=requested_bars,
                cycle_type=actual_cycle_type,
                source="provider",
                cache_path=cache_path,
                end_date=end_date,
                end_time=end_time,
            )
        except (KlineClientError, ValueError, ForecastExecutionError) as exc:
            live_error = str(exc)
    else:
        live_error = "K-line provider is not configured"

    fallback = _fallback_kline(
        settings,
        contract=normalised_contract,
        requested_bars=requested_bars,
        cycle_type=actual_cycle_type,
        provider_error=live_error,
        end_date=end_date,
        end_time=end_time,
    )
    if fallback is not None:
        return fallback
    raise ForecastExecutionError(
        "kline_fetch_failed",
        "failed to fetch K-line history for "
        f"{normalised_contract}; no v2 cache is available: {live_error}",
    )


def artifact_dir(settings: Settings, job: Job) -> Path:
    if job.kind != "forecast":
        raise ForecastJobNotFoundError(job.id)
    return settings.resolved_forecast_output_dir() / job.id


def artifact_paths(settings: Settings, job: Job) -> dict[str, Path]:
    directory = artifact_dir(settings, job)
    return {
        "directory": directory,
        "forecast_result": directory / "forecast_result.json",
        "calibration": directory / "calibration.json",
        "plot": directory / "forecast_plot.png",
        "paths_csv": directory / "forecast_paths.csv",
        "metrics": directory / "metrics.json",
    }


class ForecastJobService:
    """Create and look up forecast jobs while reusing the common Job queue."""

    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    def enqueue(
        self,
        *,
        contract: str,
        commodity_code: str,
        target_start_date: date | str,
        calibrate: bool = True,
        requested_by: str = "api",
        calibration_options: Mapping[str, Any] | None = None,
        forecast_provider: str | None = None,
    ) -> Job:
        normalised_contract = _normalise_contract(contract)
        selected_provider = resolve_forecast_provider(forecast_provider)
        commodity = _commodity_for_selection(
            self.session,
            contract=normalised_contract,
            commodity_code=commodity_code,
        )
        target_days = forecast_target_days(target_start_date)
        active = self.session.scalars(
            select(Job).where(Job.kind == "forecast", Job.status.in_(ACTIVE_JOB_STATUSES)).order_by(Job.created_at)
        ).all()
        for job in active:
            existing_target_days = job.payload.get("target_days")
            if (
                str(job.payload.get("contract") or "").lower() == normalised_contract.lower()
                and existing_target_days == list(target_days)
            ):
                raise ForecastJobConflictError(job.id)
        job = Job(
            id=str(uuid.uuid4()),
            kind="forecast",
            source_id=None,
            mode="forecast",
            pages=1,
            max_attempts=1,
            status="queued",
            requested_by=requested_by,
            payload={
                "contract": normalised_contract,
                "forecast_provider": selected_provider,
                "calibrate": calibrate,
                "calibration_options": dict(calibration_options or {}),
                "commodity_code": commodity.code,
                "sector": commodity.sector,
                "target_start_date": target_days[0],
                "target_days": list(target_days),
            },
            stats={},
        )
        self.session.add(job)
        JobService(self.session).add_event(
            job,
            "info",
            "forecast_queued",
            f"forecast for {normalised_contract} queued",
            {
                "contract": normalised_contract,
                "calibrate": calibrate,
                "target_days": list(target_days),
            },
        )
        self.session.flush()
        return job

    def get(self, job_id: str) -> Job:
        job = self.session.get(Job, job_id)
        if job is None or job.kind != "forecast":
            raise ForecastJobNotFoundError(job_id)
        return job

    def list(self, *, page: int, page_size: int) -> tuple[list[Job], int]:
        statement = select(Job).where(Job.kind == "forecast")
        total = len(self.session.scalars(statement).all())
        items = self.session.scalars(
            statement.order_by(Job.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
        ).all()
        return items, total


def _tail_output(completed: subprocess.CompletedProcess[str], *, limit: int = 6000) -> str:
    text = "\n".join(part for part in (completed.stdout, completed.stderr) if part).strip()
    return text[-limit:]


def _bridge_for_provider(provider_id: str) -> Path:
    bridge_name = {
        "kronos": "kronos_live_forecast.py",
        "timesfm": "timesfm_live_forecast.py",
    }.get(provider_id)
    if bridge_name is None:
        raise ForecastSelectionError(f"unsupported forecast provider: {provider_id}")
    return Path(__file__).with_name(bridge_name)


def _artifact_provider(path: Path) -> str | None:
    """Read a provider id without requiring a model package."""

    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    model = payload.get("model")
    if isinstance(model, Mapping) and isinstance(model.get("provider_id"), str):
        return model["provider_id"]
    if isinstance(payload.get("kronos"), Mapping):
        return "kronos"
    return None


def run_prediction(
    settings: Settings,
    job: Job,
    kline_payload: Mapping[str, Any],
) -> PredictionExecution:
    """Run the selected live forecast bridge with this job's transient payload."""

    python = Path(sys.executable)
    provider_id = resolve_forecast_provider(job.payload.get("forecast_provider"))
    bridge = _bridge_for_provider(provider_id)
    target_start = job.payload.get("target_start_date")
    if not isinstance(target_start, str):
        target_days = job.payload.get("target_days")
        target_start = target_days[0] if isinstance(target_days, list) and target_days else None
    if not isinstance(target_start, str):
        raise ForecastExecutionError("forecast_target_invalid", "forecast job has no valid target start")
    if not python.is_file():
        raise ForecastExecutionError("forecast_runtime_missing", f"forecast runtime does not exist: {python}")
    if not bridge.is_file():
        raise ForecastExecutionError("forecast_bridge_missing", f"live forecast bridge is missing: {bridge}")

    paths = artifact_paths(settings, job)
    paths["directory"].mkdir(parents=True, exist_ok=True)
    command_parts = [
        str(python),
        str(bridge),
        "--output-dir",
        str(paths["directory"]),
        "--target-start",
        target_start,
        "--device",
    ]
    if provider_id == "timesfm":
        command_parts.extend(
            [
                settings.timesfm_device,
                "--checkpoint",
                settings.timesfm_checkpoint,
                "--cache-dir",
                str(settings.resolved_timesfm_cache_dir()),
                "--context-bars",
                str(settings.timesfm_context_bars),
                "--per-core-batch-size",
                str(settings.timesfm_per_core_batch_size),
            ]
        )
        if settings.timesfm_revision:
            command_parts.extend(["--revision", settings.timesfm_revision])
        if settings.timesfm_local_files_only:
            command_parts.append("--local-files-only")
    else:
        command_parts.append(settings.kronos_device)
    command = tuple(command_parts)
    try:
        completed = subprocess.run(
            command,
            cwd=Path(__file__).resolve().parents[2],
            capture_output=True,
            text=True,
            input=json.dumps(dict(kline_payload), ensure_ascii=False),
            timeout=settings.forecast_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(part for part in (exc.stdout, exc.stderr) if isinstance(part, str))[-6000:]
        raise ForecastExecutionError(
            "forecast_timeout",
            f"{provider_label(provider_id)} prediction exceeded {settings.forecast_timeout_seconds} seconds",
            log_tail=output,
        ) from exc
    except OSError as exc:
        raise ForecastExecutionError("forecast_start_failed", str(exc)) from exc

    log_tail = _tail_output(completed)
    if completed.returncode != 0:
        raise ForecastExecutionError(
            "prediction_failed",
            f"{provider_label(provider_id)} exited with status {completed.returncode}",
            log_tail=log_tail,
        )
    if not paths["forecast_result"].is_file():
        raise ForecastExecutionError(
            "forecast_artifact_missing",
            f"{provider_label(provider_id)} succeeded without forecast_result.json",
            log_tail=log_tail,
        )
    return PredictionExecution(
        forecast_path=paths["forecast_result"],
        plot_path=paths["plot"] if paths["plot"].is_file() else None,
        paths_csv=paths["paths_csv"] if paths["paths_csv"].is_file() else None,
        metrics_path=paths["metrics"] if paths["metrics"].is_file() else None,
        command=command,
        log_tail=log_tail,
        provider_id=provider_id,
    )


def render_calibrated_plot(settings: Settings, job: Job) -> str | None:
    """Overlay calibration using the artifact's provider-specific renderer."""

    paths = artifact_paths(settings, job)
    if not paths["forecast_result"].is_file() or not paths["calibration"].is_file():
        return "forecast or calibration artifact is missing"
    python = Path(sys.executable)
    try:
        provider_id = _artifact_provider(paths["forecast_result"]) or resolve_forecast_provider(
            job.payload.get("forecast_provider")
        )
        bridge = _bridge_for_provider(provider_id)
    except ForecastSelectionError as exc:
        return str(exc)
    if not python.is_file() or not bridge.is_file():
        return "forecast environment is unavailable for calibrated plot rendering"
    staged = paths["plot"].with_name(f".{paths['plot'].stem}.calibrating{paths['plot'].suffix}")
    command = (
        str(python),
        str(bridge),
        "--render-forecast",
        str(paths["forecast_result"]),
        "--calibration",
        str(paths["calibration"]),
        "--output",
        str(staged),
    )
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
        if completed.returncode != 0 or not staged.is_file():
            return _tail_output(completed) or f"{provider_label(provider_id)} calibrated plot renderer failed"
        staged.replace(paths["plot"])
        return None
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    finally:
        staged.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return dict(payload) if isinstance(payload, Mapping) else None


def load_forecast_display(settings: Settings, job: Job) -> dict[str, Any] | None:
    """Return only the UI/API-safe forecast summary, not dense sample paths."""

    paths = artifact_paths(settings, job)
    try:
        snapshot: ForecastSnapshot = load_forecast(paths["forecast_result"])
    except ForecastLoadError:
        return None
    calibration = _read_json(paths["calibration"])
    return {
        "forecast": {
            "instrument": snapshot.instrument,
            "provider_id": snapshot.provider_id,
            "model_version": snapshot.model_version,
            "origin_timestamp": snapshot.origin_timestamp,
            "origin_close": snapshot.origin_close,
            "target_days": list(snapshot.target_days),
            "target_close_at": [item.isoformat(timespec="seconds") for item in snapshot.target_close_at],
            "days": [
                {
                    "day": item.day,
                    "up_probability": item.up_probability,
                    "predicted_return": item.predicted_return,
                }
                for item in snapshot.days
            ],
        },
        "calibration": calibration,
        "has_plot": paths["plot"].is_file(),
    }
