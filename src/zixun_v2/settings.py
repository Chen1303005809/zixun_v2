from __future__ import annotations

from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import AliasChoices, Field, SecretStr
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
    # Kronos is a native v2 dependency. Weights are downloaded on first use
    # and kept in this project's data directory.
    kronos_cache_dir: Path = Path("data/models/kronos")
    kronos_local_files_only: bool = False
    kline_cache_dir: Path | None = None
    kline_host: str | None = None
    kline_port: int = Field(default=8891, ge=1, le=65535)
    kline_timeout_seconds: float = Field(default=20.0, gt=0, le=300)
    # Cycle type 2 is the hourly/intraday feed used by the forecast bridges.
    # Cycle type 3 returns one daily bar and cannot supply a session path.
    kline_cycle_type: int = Field(default=2, ge=0, le=100)
    # Keep a modest pre-target history for model input and chart rendering,
    # rather than fetching the provider's old 4,000-bar default for every
    # prediction. Forecast requests reserve 21 bars for the fixed horizon.
    kline_history_bars: int = Field(default=500, ge=256, le=2_000)
    kline_max_response_bytes: int = Field(default=64 * 1024 * 1024, ge=1024, le=512 * 1024 * 1024)
    forecast_output_dir: Path = Path("data/forecasts")
    kronos_device: str = "auto"
    timesfm_checkpoint: str = "google/timesfm-3.0-pytorch"
    timesfm_revision: str | None = None
    timesfm_cache_dir: Path = Path("data/models/timesfm3")
    timesfm_local_files_only: bool = False
    timesfm_device: str = "auto"
    timesfm_context_bars: int = Field(default=500, ge=32, le=15_360)
    timesfm_per_core_batch_size: int = Field(default=1, ge=1, le=256)
    forecast_timeout_seconds: int = 1800
    calibration_config_path: Path = Path("config/calibration.yaml")
    # This deliberately accepts the conventional key name from the same .env
    # file as v2 settings, while keeping the secret masked in model reprs.
    openai_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("OPENAI_API_KEY", "ZIXUN_OPENAI_API_KEY"),
    )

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

    def resolved_kronos_cache_dir(self) -> Path:
        return self._resolve(self.kronos_cache_dir)

    def resolved_timesfm_cache_dir(self) -> Path:
        return self._resolve(self.timesfm_cache_dir)

    def resolved_kline_cache_dir(self) -> Path:
        if self.kline_cache_dir is not None:
            return self._resolve(self.kline_cache_dir)
        return self.resolved_data_dir() / "kline"

    def resolved_forecast_output_dir(self) -> Path:
        return self._resolve(self.forecast_output_dir)

    def resolved_calibration_config_path(self) -> Path:
        return self._resolve(self.calibration_config_path)

    def resolved_openai_api_key(self) -> str | None:
        return self.openai_api_key.get_secret_value() if self.openai_api_key is not None else None

    def resolved_frontend_dist_dir(self) -> Path:
        return self._resolve(self.frontend_dist_dir)

    @staticmethod
    def _resolve(path: Path) -> Path:
        return path if path.is_absolute() else REPOSITORY_ROOT / path

    def ensure_directories(self) -> None:
        self.resolved_data_dir().mkdir(parents=True, exist_ok=True)
        (self.resolved_data_dir() / "raw").mkdir(parents=True, exist_ok=True)
        self.resolved_kline_cache_dir().mkdir(parents=True, exist_ok=True)
        self.resolved_kronos_cache_dir().mkdir(parents=True, exist_ok=True)
        self.resolved_timesfm_cache_dir().mkdir(parents=True, exist_ok=True)
        self.resolved_forecast_output_dir().mkdir(parents=True, exist_ok=True)
        (REPOSITORY_ROOT / "logs").mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def utcnow() -> datetime:
    return datetime.now(UTC)
