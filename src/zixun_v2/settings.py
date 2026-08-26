from __future__ import annotations

import sys
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic_settings import BaseSettings, SettingsConfigDict

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
SHANGHAI = ZoneInfo("Asia/Shanghai")


class Settings(BaseSettings):
    """Process settings. Configuration structure itself lives in YAML."""

    model_config = SettingsConfigDict(
        env_file=REPOSITORY_ROOT / ".env",
        env_prefix="ZIXUN_",
        extra="ignore",
    )

    database_url: str = "sqlite:///data/zixun_v2.db"
    data_dir: Path = Path("data")
    config_dir: Path = Path("config")
    log_level: str = "INFO"
    http_timeout_seconds: float = 20.0
    domain_interval_seconds: float = 2.0
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    frontend_dist_dir: Path = Path("frontend/dist")
    # Forecasting reuses the stable Kronos entry point from the sibling v1
    # project. It is read-only from v2's perspective: all generated artifacts
    # live below v2's data directory and calibration always queries v2's DB.
    forecast_project_dir: Path = REPOSITORY_ROOT.parent / "zixun"
    forecast_python: Path | None = None
    kline_dir: Path | None = None
    forecast_output_dir: Path = Path("data/forecasts")
    kronos_device: str = "auto"
    forecast_timeout_seconds: int = 1800
    calibration_config_path: Path = Path("config/calibration.yaml")

    def resolved_data_dir(self) -> Path:
        return self._resolve(self.data_dir)

    def resolved_config_dir(self) -> Path:
        return self._resolve(self.config_dir)

    def resolved_database_url(self) -> str:
        prefix = "sqlite:///"
        if not self.database_url.startswith(prefix):
            return self.database_url
        database_path = Path(self.database_url.removeprefix(prefix))
        if database_path.is_absolute():
            return self.database_url
        return f"{prefix}{self._resolve(database_path)}"

    def resolved_forecast_project_dir(self) -> Path:
        return self._resolve(self.forecast_project_dir)

    def resolved_forecast_python(self) -> Path:
        if self.forecast_python is not None:
            return self._resolve(self.forecast_python)
        v1_python = self.resolved_forecast_project_dir() / ".venv" / "bin" / "python"
        return v1_python if v1_python.exists() else Path(sys.executable)

    def resolved_kline_dir(self) -> Path:
        if self.kline_dir is not None:
            return self._resolve(self.kline_dir)
        return self.resolved_forecast_project_dir() / "kline_data"

    def resolved_forecast_output_dir(self) -> Path:
        return self._resolve(self.forecast_output_dir)

    def resolved_calibration_config_path(self) -> Path:
        return self._resolve(self.calibration_config_path)

    def resolved_frontend_dist_dir(self) -> Path:
        return self._resolve(self.frontend_dist_dir)

    @staticmethod
    def _resolve(path: Path) -> Path:
        return path if path.is_absolute() else REPOSITORY_ROOT / path

    def ensure_directories(self) -> None:
        self.resolved_data_dir().mkdir(parents=True, exist_ok=True)
        (self.resolved_data_dir() / "raw").mkdir(parents=True, exist_ok=True)
        self.resolved_forecast_output_dir().mkdir(parents=True, exist_ok=True)
        (REPOSITORY_ROOT / "logs").mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def utcnow() -> datetime:
    return datetime.now(UTC)
