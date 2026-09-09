"""Shared K-line preparation used by forecast-model bridges.

The forecast models receive the same validated provider payload and the same
v2-owned target timestamp slots.  Keeping this translation outside a model
bridge prevents a new model from accidentally changing market-session
alignment or introducing future OHLCV data as model input.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import date, timedelta
from typing import Any

import pandas as pd

from zixun_v2.time_alignment import DEFAULT_BAR_DURATION, SHANGHAI

MODEL_FEATURES = ["open", "high", "low", "close", "volume", "amount"]
HISTORY_PLOT_BARS = 500
FORECAST_HORIZON_BARS = 21
CALIBRATION_CHECKPOINT_INDICES = (6, 13, 20)


def _validate_frame(frame: pd.DataFrame) -> None:
    if frame.empty:
        raise ValueError("K-line payload contains no bars")
    if frame[MODEL_FEATURES + ["timestamps", "close_timestamps", "trading_day"]].isna().any().any():
        raise ValueError("K-line payload contains missing model fields")
    if frame["timestamps"].duplicated().any():
        raise ValueError("K-line payload contains duplicate timestamps")
    if not frame["timestamps"].is_monotonic_increasing:
        raise ValueError("K-line timestamps are not monotonically increasing")
    if (frame[["volume", "amount"]] < 0).any().any():
        raise ValueError("Volume and amount must be non-negative")
    high_floor = frame[["open", "close", "low"]].max(axis=1)
    low_ceiling = frame[["open", "close", "high"]].min(axis=1)
    if (frame["high"] < high_floor).any() or (frame["low"] > low_ceiling).any():
        raise ValueError("Invalid OHLC relationship found")


def provider_frame(payload: Mapping[str, Any]) -> tuple[pd.DataFrame, str]:
    """Convert the v2 TCP-provider payload into a validated K-line frame."""

    records_raw = payload.get("data")
    if not isinstance(records_raw, list):
        raise ValueError("provider payload must contain a list-valued data field")
    instrument = str(payload.get("Ins") or "").strip()
    if not instrument:
        raise ValueError("provider payload has no Ins instrument")
    records: list[dict[str, object]] = []
    for item in records_raw:
        if not isinstance(item, Mapping):
            raise ValueError("every provider bar must be an object")
        records.append(
            {
                "instrument": instrument,
                "open": item.get("O"),
                "high": item.get("H"),
                "low": item.get("L"),
                "close": item.get("C"),
                "cumulative_volume": item.get("V"),
                "volume_delta": item.get("VD"),
                "cumulative_amount": item.get("A"),
                "open_interest": item.get("OI"),
                "calendar_day": item.get("TeD"),
                "trading_day_raw": item.get("TiD"),
                "bar_time": item.get("T"),
            }
        )
    frame = pd.DataFrame.from_records(records)
    if frame.empty:
        raise ValueError("provider payload contains no K-line bars")
    numeric_columns = [
        "open",
        "high",
        "low",
        "close",
        "cumulative_volume",
        "volume_delta",
        "cumulative_amount",
        "open_interest",
    ]
    frame[numeric_columns] = frame[numeric_columns].apply(pd.to_numeric, errors="coerce")
    frame["timestamps"] = pd.to_datetime(
        frame["calendar_day"].astype(str) + " " + frame["bar_time"].astype(str),
        format="%Y%m%d %H:%M:%S",
        errors="raise",
    ).dt.tz_localize(SHANGHAI)
    frame["close_timestamps"] = frame["timestamps"] + pd.Timedelta(DEFAULT_BAR_DURATION)
    frame["trading_day"] = pd.to_datetime(
        frame["trading_day_raw"].astype(str), format="%Y%m%d", errors="raise"
    )
    frame = frame.sort_values("timestamps", kind="stable").reset_index(drop=True)
    grouped = frame.groupby("trading_day", sort=False)
    derived_volume = grouped["cumulative_volume"].diff()
    derived_amount = grouped["cumulative_amount"].diff()
    first_bar = grouped.cumcount().eq(0)
    derived_volume.loc[first_bar] = frame.loc[first_bar, "cumulative_volume"]
    derived_amount.loc[first_bar] = frame.loc[first_bar, "cumulative_amount"]
    frame["volume"] = frame["volume_delta"].fillna(derived_volume)
    frame["amount"] = derived_amount
    frame = frame[
        [
            "instrument",
            "timestamps",
            "close_timestamps",
            "trading_day",
            *MODEL_FEATURES,
            "open_interest",
            "calendar_day",
            "bar_time",
            "cumulative_volume",
            "cumulative_amount",
        ]
    ]
    _validate_frame(frame)
    return frame, instrument


def _next_weekday(day: date) -> date:
    cursor = day + timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor += timedelta(days=1)
    return cursor


def _target_slot(*, trading_day: date, bar_time: str) -> dict[str, object]:
    calendar_day = trading_day - timedelta(days=1) if bar_time >= "20:00:00" else trading_day
    timestamp = pd.Timestamp(f"{calendar_day.isoformat()} {bar_time}").tz_localize(SHANGHAI)
    return {
        "timestamps": timestamp,
        "close_timestamps": timestamp + pd.Timedelta(DEFAULT_BAR_DURATION),
        "trading_day": pd.Timestamp(trading_day),
        "bar_time": bar_time,
    }


def target_horizon(
    context: pd.DataFrame,
    raw_frame: pd.DataFrame,
    target_start: date,
) -> tuple[pd.DataFrame, tuple[int, int, int]]:
    """Build the fixed 21-bar target slots, retaining available actual bars."""

    latest_day = context["trading_day"].max()
    template = context.loc[context["trading_day"] == latest_day].sort_values("timestamps", kind="stable")
    bar_times = list(dict.fromkeys(str(value) for value in template["bar_time"].tolist()))
    if not bar_times:
        raise ValueError("provider history has no timestamp template before the forecast start")
    columns = ["timestamps", "close_timestamps", "trading_day", "bar_time"]
    first_target = pd.Timestamp(target_start)
    target = (
        raw_frame.loc[raw_frame["trading_day"] >= first_target, columns]
        .sort_values("timestamps", kind="stable")
        .head(FORECAST_HORIZON_BARS)
        .copy()
    )
    if len(target) == FORECAST_HORIZON_BARS:
        return target.reset_index(drop=True), CALIBRATION_CHECKPOINT_INDICES

    if target.empty:
        next_day = target_start
        next_index = 0
    else:
        last_day = pd.Timestamp(target["trading_day"].iloc[-1]).date()
        last_time = str(target["bar_time"].iloc[-1])
        next_day = last_day
        try:
            next_index = bar_times.index(last_time) + 1
        except ValueError:
            next_index = len(bar_times)
        if next_index >= len(bar_times):
            next_day = _next_weekday(next_day)
            next_index = 0

    rows: list[dict[str, object]] = []
    while len(target) + len(rows) < FORECAST_HORIZON_BARS:
        rows.append(_target_slot(trading_day=next_day, bar_time=bar_times[next_index]))
        next_index += 1
        if next_index == len(bar_times):
            next_day = _next_weekday(next_day)
            next_index = 0
    generated = pd.DataFrame.from_records(rows)
    target = pd.concat([target, generated], ignore_index=True)
    return target, CALIBRATION_CHECKPOINT_INDICES


def actual_close(raw_frame: pd.DataFrame, target: pd.DataFrame) -> list[float | None]:
    """Align observed close values to target timestamps for audit/plotting."""

    by_timestamp = {
        row.timestamps: float(row.close)
        for row in raw_frame[["timestamps", "close"]].dropna().itertuples(index=False)
    }
    return [by_timestamp.get(timestamp) for timestamp in target["timestamps"].tolist()]
