"""v1 Kronos bridge plus v2-owned forecast job and artifact helpers.

The prediction engine stays in the established v1 environment because it owns
the model package and cached weights. v2 only invokes that explicit entry point
from its worker, writes artifacts under its own data directory, and never lets
the web client spawn a process. News retrieval and calibration remain in
``zixun_v2.calibration`` and therefore use only the v2 database.
"""
from __future__ import annotations

import json
import subprocess
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from zixun_v2.calibration import ForecastLoadError, ForecastSnapshot, load_forecast
from zixun_v2.jobs import ACTIVE_JOB_STATUSES, JobConflictError, JobNotFoundError, JobService
from zixun_v2.models import Commodity, Job
from zixun_v2.settings import Settings


class ForecastJobConflictError(JobConflictError):
    """The same contract already has a queued or running forecast."""


class ForecastJobNotFoundError(JobNotFoundError):
    pass


class ForecastExecutionError(RuntimeError):
    def __init__(self, code: str, message: str, *, log_tail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.log_tail = log_tail


@dataclass(frozen=True)
class ForecastContract:
    contract: str
    commodity_code: str | None
    commodity_name: str | None
    bars: int
    input_path: Path

    def serialize(self) -> dict[str, Any]:
        return {
            "contract": self.contract,
            "commodity_code": self.commodity_code,
            "commodity_name": self.commodity_name,
            "bars": self.bars,
        }


@dataclass(frozen=True)
class PredictionExecution:
    forecast_path: Path
    plot_path: Path | None
    paths_csv: Path | None
    metrics_path: Path | None
    command: tuple[str, ...]
    log_tail: str

    def stats(self) -> dict[str, Any]:
        return {
            "forecast_result": self.forecast_path.name,
            "forecast_plot": self.plot_path.name if self.plot_path else None,
            "forecast_paths": self.paths_csv.name if self.paths_csv else None,
            "metrics": self.metrics_path.name if self.metrics_path else None,
            "prediction_log_tail": self.log_tail,
        }


def _read_contract_file(path: Path) -> tuple[str, int] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    data = payload.get("data")
    if not isinstance(data, list) or not data:
        return None
    contract = str(payload.get("Ins") or path.stem.removeprefix("kline_")).strip()
    return (contract, len(data)) if contract else None


def list_forecast_contracts(session: Session, settings: Settings) -> list[ForecastContract]:
    """Return valid local provider payloads without exposing their filesystem paths."""

    by_prefix = {
        commodity.futures_prefix: commodity
        for commodity in session.scalars(select(Commodity).where(Commodity.configured.is_(True))).all()
    }
    directory = settings.resolved_kline_dir()
    if not directory.is_dir():
        return []
    contracts: list[ForecastContract] = []
    for path in sorted(directory.glob("kline_*.json")):
        parsed = _read_contract_file(path)
        if parsed is None:
            continue
        contract, bars = parsed
        prefix = "".join(character for character in contract.lower() if character.isalpha())
        commodity = by_prefix.get(prefix)
        contracts.append(
            ForecastContract(
                contract=contract,
                commodity_code=commodity.code if commodity else None,
                commodity_name=commodity.name if commodity else None,
                bars=bars,
                input_path=path.resolve(),
            )
        )
    return sorted(contracts, key=lambda item: (item.commodity_name or "~", item.contract))


def resolve_forecast_contract(session: Session, settings: Settings, contract: str) -> ForecastContract:
    normalised = contract.strip().lower()
    for candidate in list_forecast_contracts(session, settings):
        if candidate.contract.lower() == normalised:
            return candidate
    raise KeyError(contract)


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
        calibrate: bool = True,
        requested_by: str = "api",
        calibration_options: Mapping[str, Any] | None = None,
    ) -> Job:
        candidate = resolve_forecast_contract(self.session, self.settings, contract)
        active = self.session.scalars(
            select(Job).where(Job.kind == "forecast", Job.status.in_(ACTIVE_JOB_STATUSES)).order_by(Job.created_at)
        ).all()
        for job in active:
            if str(job.payload.get("contract") or "").lower() == candidate.contract.lower():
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
                "contract": candidate.contract,
                "input_path": str(candidate.input_path),
                "calibrate": calibrate,
                "calibration_options": dict(calibration_options or {}),
            },
            stats={},
        )
        self.session.add(job)
        JobService(self.session).add_event(
            job,
            "info",
            "forecast_queued",
            f"forecast for {candidate.contract} queued",
            {"contract": candidate.contract, "calibrate": calibrate},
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


def run_prediction(settings: Settings, job: Job) -> PredictionExecution:
    """Run v1's supported Kronos entry point into a v2-owned artifact directory."""

    input_path = Path(str(job.payload.get("input_path") or ""))
    project_dir = settings.resolved_forecast_project_dir()
    python = settings.resolved_forecast_python()
    if not input_path.is_file():
        raise ForecastExecutionError("kline_not_found", f"K-line input does not exist: {input_path}")
    if not project_dir.is_dir() or not (project_dir / "kronos" / "prediction_3day_json.py").is_file():
        raise ForecastExecutionError(
            "forecast_backend_missing",
            f"v1 Kronos entry point is unavailable under {project_dir}",
        )
    if not python.is_file():
        raise ForecastExecutionError("forecast_python_missing", f"forecast Python does not exist: {python}")

    paths = artifact_paths(settings, job)
    paths["directory"].mkdir(parents=True, exist_ok=True)
    command = (
        str(python),
        "-m",
        "kronos.prediction_3day_json",
        "--input",
        str(input_path),
        "--output-dir",
        str(paths["directory"]),
        "--device",
        settings.kronos_device,
    )
    try:
        completed = subprocess.run(
            command,
            cwd=project_dir,
            capture_output=True,
            text=True,
            timeout=settings.forecast_timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(part for part in (exc.stdout, exc.stderr) if isinstance(part, str))[-6000:]
        raise ForecastExecutionError(
            "forecast_timeout",
            f"Kronos prediction exceeded {settings.forecast_timeout_seconds} seconds",
            log_tail=output,
        ) from exc
    except OSError as exc:
        raise ForecastExecutionError("forecast_start_failed", str(exc)) from exc

    log_tail = _tail_output(completed)
    if completed.returncode != 0:
        raise ForecastExecutionError(
            "prediction_failed",
            f"v1 Kronos exited with status {completed.returncode}",
            log_tail=log_tail,
        )
    if not paths["forecast_result"].is_file():
        raise ForecastExecutionError(
            "forecast_artifact_missing",
            "v1 Kronos succeeded without forecast_result.json",
            log_tail=log_tail,
        )
    return PredictionExecution(
        forecast_path=paths["forecast_result"],
        plot_path=paths["plot"] if paths["plot"].is_file() else None,
        paths_csv=paths["paths_csv"] if paths["paths_csv"].is_file() else None,
        metrics_path=paths["metrics"] if paths["metrics"].is_file() else None,
        command=command,
        log_tail=log_tail,
    )


def render_calibrated_plot(settings: Settings, job: Job) -> str | None:
    """Ask v1's plot-only renderer to overlay v2's calibration artifact.

    The renderer is pure-artifact code: it never connects to v1's article DB.
    Failure is intentionally non-fatal because the JSON calibration remains the
    source of truth.
    """

    paths = artifact_paths(settings, job)
    if not paths["forecast_result"].is_file() or not paths["calibration"].is_file():
        return "forecast or calibration artifact is missing"
    python = settings.resolved_forecast_python()
    project_dir = settings.resolved_forecast_project_dir()
    if not python.is_file() or not project_dir.is_dir():
        return "v1 forecast environment is unavailable for calibrated plot rendering"
    staged = paths["plot"].with_name(f".{paths['plot'].stem}.calibrating{paths['plot'].suffix}")
    command = (
        str(python),
        "-c",
        (
            "from calibration.forecast_plot import render_calibrated_forecast_plot; "
            "import sys; render_calibrated_forecast_plot(sys.argv[1], sys.argv[2], sys.argv[3])"
        ),
        str(paths["forecast_result"]),
        str(paths["calibration"]),
        str(staged),
    )
    try:
        completed = subprocess.run(command, cwd=project_dir, capture_output=True, text=True, timeout=120, check=False)
        if completed.returncode != 0 or not staged.is_file():
            return _tail_output(completed) or "v1 calibrated plot renderer failed"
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
