"""Forecast-model provider metadata and shared provider helpers."""

from __future__ import annotations

from typing import Any

DEFAULT_FORECAST_PROVIDER = "kronos"
SUPPORTED_FORECAST_PROVIDERS = ("kronos", "timesfm")


def normalize_forecast_provider(value: Any, *, default: str = DEFAULT_FORECAST_PROVIDER) -> str:
    """Return a supported provider id or raise a useful selection error."""

    selected = default if value is None else str(value).strip().lower()
    if selected not in SUPPORTED_FORECAST_PROVIDERS:
        choices = ", ".join(SUPPORTED_FORECAST_PROVIDERS)
        raise ValueError(f"forecast provider must be one of: {choices}")
    return selected


def provider_label(provider_id: str) -> str:
    """Return the stable user-facing label for a provider id."""

    return {"kronos": "Kronos", "timesfm": "TimesFM 3.0"}.get(provider_id, provider_id)


__all__ = [
    "DEFAULT_FORECAST_PROVIDER",
    "SUPPORTED_FORECAST_PROVIDERS",
    "normalize_forecast_provider",
    "provider_label",
]
