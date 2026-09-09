"""Run or render a live fixed-horizon TimesFM 3.0 forecast.

The bridge deliberately forecasts only the close series.  K-line session
alignment, target timestamps, actual-value auditing, and news calibration stay
owned by zixun_v2; TimesFM only supplies the close quantiles.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from zixun_v2.forecast_providers.common import (
    FORECAST_HORIZON_BARS,
    HISTORY_PLOT_BARS,
    actual_close,
    provider_frame,
    target_horizon,
)

DEFAULT_CHECKPOINT = "google/timesfm-3.0-pytorch"
DEFAULT_CONTEXT_BARS = 500
DEFAULT_PER_CORE_BATCH_SIZE = 1
DEFAULT_QUANTILE_LEVELS = tuple(float(index) / 10 for index in range(1, 10))
_CHECKPOINT_WEIGHT_PATTERNS = ("*.safetensors", "*.bin", "*.pt", "*.pth", "*.ckpt")
_LOCAL_CHECKPOINT_SUFFIXES = {".safetensors", ".bin", ".pt", ".pth", ".ckpt"}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Live K-line TimesFM 3.0 21-bar forecast bridge")
    parser.add_argument("--output-dir", type=Path, help="directory for forecast artifacts")
    parser.add_argument("--target-start", help="selected forecast start trading day (YYYY-MM-DD)")
    parser.add_argument("--device", default="auto")
    parser.add_argument("--checkpoint", default=DEFAULT_CHECKPOINT)
    parser.add_argument("--cache-dir", type=Path)
    parser.add_argument("--revision")
    parser.add_argument("--local-files-only", action="store_true")
    parser.add_argument("--context-bars", type=int, default=DEFAULT_CONTEXT_BARS)
    parser.add_argument("--per-core-batch-size", type=int, default=DEFAULT_PER_CORE_BATCH_SIZE)
    parser.add_argument("--render-forecast", type=Path, help="render an existing forecast_result.json instead")
    parser.add_argument("--calibration", type=Path, help="optional calibration.json for an orange overlay")
    parser.add_argument("--output", type=Path, help="output PNG for --render-forecast")
    return parser


def _parse_target_start(value: str | None) -> date:
    if not value:
        raise ValueError("--target-start is required for prediction")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("target start must use YYYY-MM-DD") from exc


def _resolve_device(requested: str) -> str:
    if requested != "auto":
        return requested
    import torch

    if torch.cuda.is_available():
        return "cuda"
    if hasattr(torch.backends, "mps") and torch.backends.mps.is_available():
        return "mps"
    return "cpu"


def _local_checkpoint_dir(value: str | Path | None) -> Path | None:
    """Return a direct local checkpoint file/directory when it is loadable."""

    if value is None:
        return None
    candidate = Path(value).expanduser()
    if candidate.is_file() and candidate.suffix in _LOCAL_CHECKPOINT_SUFFIXES:
        return candidate.resolve()
    if not candidate.is_dir() or not (candidate / "config.json").is_file():
        return None
    if not any(
        weight_path.is_file()
        for pattern in _CHECKPOINT_WEIGHT_PATTERNS
        for weight_path in candidate.glob(pattern)
    ):
        return None
    return candidate.resolve()


def _hf_cache_root(cache_dir: Path | None, checkpoint: str) -> Path | None:
    """Find the actual HF cache root, including an ``HF_HOME``-style parent."""

    if cache_dir is None or "/" not in checkpoint:
        return None
    repo_dir_name = f"models--{checkpoint.replace('/', '--')}"
    for root in (cache_dir, cache_dir / "hub"):
        repo_dir = root / repo_dir_name
        snapshots = repo_dir / "snapshots"
        if repo_dir.is_dir() and snapshots.is_dir() and any(item.is_dir() for item in snapshots.iterdir()):
            return root
    return None


def _checkpoint_source(checkpoint: str, cache_dir: Path | None) -> tuple[str, bool]:
    """Resolve a local checkpoint directory without changing HF cache semantics.

    ``hf download --local-dir`` writes the repository files directly into the
    requested directory.  That directory is a checkpoint source, not a
    ``huggingface_hub`` cache root, so passing it as ``cache_dir`` while still
    using the repo id fails in offline mode.
    """

    direct = _local_checkpoint_dir(checkpoint)
    if direct is not None:
        return str(direct), True
    cached = _local_checkpoint_dir(cache_dir)
    if cached is not None:
        return str(cached), True
    return checkpoint, False


def _load_forecaster(args: argparse.Namespace):  # type: ignore[no-untyped-def]
    """Load the official TimesFM 3.0 PyTorch forecaster lazily."""

    from timesfm3 import ModelConfig, TimesFM3Forecaster

    if args.context_bars < 1:
        raise ValueError("--context-bars must be positive")
    if args.per_core_batch_size < 1:
        raise ValueError("--per-core-batch-size must be positive")
    checkpoint_path, is_local_checkpoint = _checkpoint_source(args.checkpoint, args.cache_dir)
    cache_root = _hf_cache_root(args.cache_dir, args.checkpoint)
    if args.local_files_only and args.cache_dir is not None and not is_local_checkpoint and cache_root is None:
        raise ValueError(
            "TimesFM checkpoint was not found in the configured offline cache. "
            f"checkpoint={args.checkpoint!r}, cache_dir={Path(args.cache_dir).expanduser().resolve()}. "
            "For `hf download --local-dir DIR`, set this directory as "
            "ZIXUN_TIMESFM_CHECKPOINT or ZIXUN_TIMESFM_CACHE_DIR; for a normal HF cache, "
            "set the parent containing models--.../snapshots. Keep local-files-only enabled."
        )
    config_kwargs: dict[str, object] = {
        "checkpoint_path": checkpoint_path,
        "per_core_batch_size": args.per_core_batch_size,
        "device": _resolve_device(args.device),
        "local_files_only": args.local_files_only,
    }
    if args.cache_dir is not None and not is_local_checkpoint:
        config_kwargs["cache_dir"] = str(cache_root or args.cache_dir)
    if args.revision and not is_local_checkpoint:
        config_kwargs["revision"] = args.revision
    return TimesFM3Forecaster(ModelConfig(**config_kwargs))


def _quantile_levels(forecaster: Any, width: int) -> np.ndarray:
    raw_levels = getattr(getattr(forecaster, "config", None), "quantiles", DEFAULT_QUANTILE_LEVELS)
    levels = np.asarray(raw_levels, dtype=np.float64)
    if levels.ndim != 1 or len(levels) != width or not np.isfinite(levels).all():
        raise ValueError("TimesFM returned quantiles with no matching quantile levels")
    if (levels <= 0).any() or (levels >= 1).any() or not np.all(np.diff(levels) > 0):
        raise ValueError("TimesFM quantile levels must be strictly increasing between zero and one")
    return levels


def _quantile_column(levels: np.ndarray, target: float) -> int:
    matches = np.flatnonzero(np.isclose(levels, target, atol=1e-8, rtol=0.0))
    if len(matches) != 1:
        raise ValueError(f"TimesFM output does not contain the {target:g} quantile")
    return int(matches[0])


def _probability_above_threshold(
    quantile_values: Sequence[float],
    quantile_levels: Sequence[float],
    threshold: float,
) -> float:
    """Approximate P(X > threshold) from the returned quantile function."""

    values = np.asarray(quantile_values, dtype=np.float64)
    levels = np.asarray(quantile_levels, dtype=np.float64)
    if values.ndim != 1 or levels.ndim != 1 or values.shape != levels.shape:
        raise ValueError("quantile values and levels must be one-dimensional and equally sized")
    if not np.isfinite(values).all() or not np.isfinite(levels).all():
        raise ValueError("TimesFM quantiles contain non-finite values")
    # The bridge asks the official API to sort quantiles.  The cumulative max
    # also keeps this audit calculation safe if a compatible backend returns a
    # tiny numerical crossing.
    monotonic_values = np.maximum.accumulate(values)
    cdf = float(np.interp(float(threshold), monotonic_values, levels))
    return float(np.clip(1.0 - cdf, 0.0, 1.0))


def _forecast_arrays(output: Any) -> tuple[np.ndarray, np.ndarray]:
    point = np.asarray(output.forecast, dtype=np.float64)
    quantiles = np.asarray(output.quantiles, dtype=np.float64)
    if point.ndim != 1 or quantiles.ndim != 2 or quantiles.shape[0] != len(point):
        raise ValueError("TimesFM output must contain forecast [horizon] and quantiles [horizon, quantile]")
    if len(point) != FORECAST_HORIZON_BARS:
        raise ValueError(f"TimesFM returned {len(point)} bars; expected {FORECAST_HORIZON_BARS}")
    if not np.isfinite(point).all() or not np.isfinite(quantiles).all():
        raise ValueError("TimesFM returned non-finite close values")
    return point, quantiles


def _json_safe(value: Any) -> Any:
    if isinstance(value, (pd.Timestamp, np.datetime64)):
        return pd.Timestamp(value).isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.ndarray):
        return _json_safe(value.tolist())
    if isinstance(value, (np.bool_, bool)):
        return bool(value)
    if isinstance(value, (np.integer, int)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        number = float(value)
        if not np.isfinite(number):
            raise ValueError("forecast artifact contains a non-finite number")
        return number
    return value


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(_json_safe(payload), ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _run(args: argparse.Namespace) -> int:
    if args.output_dir is None:
        raise ValueError("--output-dir is required for prediction")
    payload = json.load(sys.stdin)
    if not isinstance(payload, Mapping):
        raise ValueError("stdin must contain a provider JSON object")
    target_start = _parse_target_start(args.target_start)
    raw_frame, instrument = provider_frame(payload)
    known_days = {pd.Timestamp(value).date() for value in raw_frame["trading_day"].unique()}
    latest_observed_day = max(known_days)
    if target_start <= latest_observed_day and target_start not in known_days:
        raise ValueError(f"selected target {target_start.isoformat()} is not a trading day in provider history")
    if args.context_bars < 1:
        raise ValueError("--context-bars must be positive")
    first_target = pd.Timestamp(target_start)
    history = (
        raw_frame.loc[raw_frame["trading_day"] < first_target]
        .tail(max(HISTORY_PLOT_BARS, args.context_bars))
        .copy()
    )
    context = history.tail(args.context_bars).copy()
    if context.empty:
        raise ValueError("provider history has no bars before the selected first target day")
    target, day_end_indices = target_horizon(context, raw_frame, target_start)
    forecaster = _load_forecaster(args)
    output = forecaster.predict(
        context=context["close"].to_numpy(dtype=np.float32),
        horizon=FORECAST_HORIZON_BARS,
        return_quantiles=True,
        use_symmetric_averaging=False,
        make_positive=False,
        sort_quantiles=True,
        use_znorm=False,
        padding_mode="none",
    )
    predicted_close, quantiles = _forecast_arrays(output)
    levels = _quantile_levels(forecaster, quantiles.shape[1])
    q10_path = quantiles[:, _quantile_column(levels, 0.1)]
    q50_path = quantiles[:, _quantile_column(levels, 0.5)]
    q90_path = quantiles[:, _quantile_column(levels, 0.9)]
    if not np.allclose(predicted_close, q50_path, rtol=1e-5, atol=1e-5):
        # The official API defines forecast as the configured median quantile;
        # retain the explicit p50 column as the chart/return source of truth.
        predicted_close = q50_path.copy()
    origin_close = float(context["close"].iloc[-1])
    if origin_close == 0:
        raise ValueError("forecast origin close cannot be zero")
    actual = actual_close(raw_frame, target)
    origin_timestamp = context["close_timestamps"].iloc[-1]
    target_close_timestamps = target["close_timestamps"].tolist()
    checkpoint_days = [
        pd.Timestamp(target["trading_day"].iloc[index]).date().isoformat()
        for index in day_end_indices
    ]
    predicted_returns = predicted_close[list(day_end_indices)] / origin_close - 1.0
    up_probabilities = np.asarray(
        [
            _probability_above_threshold(quantiles[index], levels, origin_close)
            for index in day_end_indices
        ],
        dtype=np.float64,
    )
    prediction = {
        "provider_id": "timesfm",
        "instrument": instrument,
        "split": "live",
        "origin_timestamp": origin_timestamp,
        "forecast_origin": origin_timestamp,
        "origin_trading_day": pd.Timestamp(context["trading_day"].iloc[-1]).date().isoformat(),
        "target_day": target_start.isoformat(),
        "target_days": checkpoint_days,
        "requested_target_start": target_start.isoformat(),
        "horizon_bars": FORECAST_HORIZON_BARS,
        "calibration_endpoint_kind": "seven_bar_checkpoints",
        "target_timestamps": target["timestamps"].tolist(),
        "target_close_timestamps": target_close_timestamps,
        "target_close_at": [target_close_timestamps[index] for index in day_end_indices],
        "pred_len": len(target),
        "day_end_indices": list(day_end_indices),
        "origin_close": origin_close,
        "history_timestamps": history.tail(HISTORY_PLOT_BARS)["timestamps"].tolist(),
        "history_close": history.tail(HISTORY_PLOT_BARS)["close"].tolist(),
        "history_bar_count": min(len(history), HISTORY_PLOT_BARS),
        "quantile_levels": levels.tolist(),
        "quantiles": quantiles.tolist(),
        "p10_close": q10_path.tolist(),
        "p50_close": q50_path.tolist(),
        "p90_close": q90_path.tolist(),
        "predicted_close": predicted_close.tolist(),
        "predicted_returns": predicted_returns.tolist(),
        "up_probabilities": up_probabilities.tolist(),
        "probability_source": "quantile_interpolation",
        "day1_up_probability": float(up_probabilities[0]),
        "day2_up_probability": float(up_probabilities[1]),
        "day3_up_probability": float(up_probabilities[2]),
        "day1_predicted_return": float(predicted_returns[0]),
        "day2_predicted_return": float(predicted_returns[1]),
        "day3_predicted_return": float(predicted_returns[2]),
        "actual_close": actual,
        "actual_bar_count": sum(value is not None for value in actual),
    }
    loaded_device = getattr(forecaster, "device", None)
    if loaded_device is None:
        loaded_device = _resolve_device(args.device)
    model = {
        "provider_id": "timesfm",
        "model_version": "3.0",
        "checkpoint": args.checkpoint,
        "revision": args.revision,
        "prediction_target": "close",
        "input_kind": "univariate",
        "quantile_levels": levels.tolist(),
        "probability_source": "quantile_interpolation",
        "device": str(loaded_device),
    }
    forecast = {
        "source": {
            "instrument": instrument,
            "kind": "live_tcp",
            "audit": {
                "raw_bars": len(raw_frame),
                "forecast_input_bars": len(raw_frame),
                "forecast_input_trading_days": int(raw_frame["trading_day"].nunique()),
                "latest_observed_trading_day": latest_observed_day.isoformat(),
            },
        },
        "config": {
            "context_bars": args.context_bars,
            "horizon_bars": FORECAST_HORIZON_BARS,
            "checkpoint": args.checkpoint,
            "revision": args.revision,
            "cache_dir": str(args.cache_dir) if args.cache_dir is not None else None,
            "local_files_only": args.local_files_only,
            "per_core_batch_size": args.per_core_batch_size,
            "device": model["device"],
        },
        "model": model,
        "prediction": prediction,
        "metrics": {
            "mode": "live_forecast",
            "provider_id": "timesfm",
            "model_version": "3.0",
            "prediction_target": "close",
            "probability_source": "quantile_interpolation",
            "actual_bar_count": prediction["actual_bar_count"],
            "target_bar_count": len(target),
        },
    }
    output_dir = args.output_dir.resolve()
    result_path = output_dir / "forecast_result.json"
    metrics_path = output_dir / "metrics.json"
    paths_path = output_dir / "forecast_paths.csv"
    _write_json(result_path, forecast)
    _write_json(metrics_path, forecast["metrics"])
    path_table = pd.DataFrame(
        {
            "timestamp": target["timestamps"],
            "close_timestamp": target["close_timestamps"],
            "trading_day": target["trading_day"],
            "actual_close": actual,
            "timesfm_p10_close": q10_path,
            "timesfm_p50_close": q50_path,
            "timesfm_p90_close": q90_path,
        }
    )
    output_dir.mkdir(parents=True, exist_ok=True)
    path_table.to_csv(paths_path, index=False)
    _render(forecast, output_dir / "forecast_plot.png", calibration=None)
    print(
        json.dumps(
            {
                "instrument": instrument,
                "target_start": target_start.isoformat(),
                "horizon_bars": FORECAST_HORIZON_BARS,
                "provider_id": "timesfm",
                "model_version": "3.0",
            },
            ensure_ascii=False,
        )
    )
    return 0


def _prediction_node(forecast: Mapping[str, Any]) -> Mapping[str, Any]:
    prediction = forecast.get("prediction")
    if not isinstance(prediction, Mapping):
        raise ValueError("forecast has no prediction payload")
    return prediction


def _close_path(prediction: Mapping[str, Any], field: str, length: int) -> np.ndarray:
    values = np.asarray(prediction.get(field), dtype=np.float64)
    if values.ndim != 1 or len(values) != length:
        raise ValueError(f"prediction.{field} has an invalid close path shape")
    return values


def _calibrated_returns(
    predicted_close: np.ndarray,
    origin_close: float,
    day_ends: Sequence[int],
    calibration: Mapping[str, Any],
) -> np.ndarray:
    days = calibration.get("days")
    if not isinstance(days, list):
        raise ValueError("calibration has no day adjustments")
    shifts: dict[int, float] = {}
    for item in days:
        if not isinstance(item, Mapping) or not isinstance(item.get("day"), int):
            continue
        applied = item.get("applied_shift")
        if isinstance(applied, Mapping):
            shifts[item["day"]] = float(applied.get("return", 0.0))
    if set(shifts) != {1, 2, 3}:
        raise ValueError("calibration has incomplete day adjustments")
    offsets = np.empty(len(predicted_close), dtype=np.float64)
    previous_index, previous_shift = -1, 0.0
    for day, end_index in enumerate(day_ends, start=1):
        count = end_index - previous_index
        offsets[previous_index + 1 : end_index + 1] = np.linspace(previous_shift, shifts[day], count + 1)[1:]
        previous_index, previous_shift = end_index, shifts[day]
    return predicted_close / origin_close - 1.0 + offsets


def _render(forecast: Mapping[str, Any], output_path: Path, calibration: Mapping[str, Any] | None) -> None:
    os.environ.setdefault("MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "zixun-v2-matplotlib"))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    from matplotlib.ticker import FuncFormatter

    prediction = _prediction_node(forecast)
    raw_timestamps = prediction.get("target_close_timestamps")
    if not isinstance(raw_timestamps, list) or not raw_timestamps:
        raise ValueError("forecast has no target close timestamps")
    close_timestamps = pd.DatetimeIndex([pd.Timestamp(value) for value in raw_timestamps])
    origin_timestamp = pd.Timestamp(prediction.get("forecast_origin") or prediction.get("origin_timestamp"))
    origin_close = float(prediction.get("origin_close"))
    if origin_close == 0:
        raise ValueError("forecast origin close cannot be zero")
    length = len(close_timestamps)
    q10_close = _close_path(prediction, "p10_close", length)
    q50_close = _close_path(prediction, "p50_close", length)
    q90_close = _close_path(prediction, "p90_close", length)
    predicted_close = _close_path(prediction, "predicted_close", length)
    forecast_x = pd.DatetimeIndex([origin_timestamp, *close_timestamps.tolist()])
    q10_y = np.concatenate(([0.0], q10_close / origin_close - 1.0))
    q50_y = np.concatenate(([0.0], q50_close / origin_close - 1.0))
    q90_y = np.concatenate(([0.0], q90_close / origin_close - 1.0))
    fig, axis = plt.subplots(figsize=(14, 7))
    history_timestamps = prediction.get("history_timestamps")
    history_close = prediction.get("history_close")
    if (
        isinstance(history_timestamps, list)
        and isinstance(history_close, list)
        and len(history_timestamps) == len(history_close)
        and history_timestamps
    ):
        try:
            history_x = pd.DatetimeIndex([pd.Timestamp(value) for value in history_timestamps])
            history_y = np.asarray(history_close, dtype=np.float64) / origin_close - 1.0
        except (TypeError, ValueError):
            history_x = pd.DatetimeIndex([])
            history_y = np.asarray([], dtype=np.float64)
        if len(history_x) and np.isfinite(history_y).any():
            axis.plot(history_x, history_y, color="#6b7280", linewidth=1.15, label="input close")
    actual = prediction.get("actual_close")
    if isinstance(actual, list) and len(actual) == length:
        actual_y = np.asarray([np.nan if value is None else float(value) / origin_close - 1.0 for value in actual])
        if np.isfinite(actual_y).any():
            axis.plot(
                forecast_x,
                np.concatenate(([0.0], actual_y)),
                color="black",
                linewidth=2.1,
                label="actual close",
            )
    axis.fill_between(forecast_x, q10_y, q90_y, color="#2563eb", alpha=0.18, label="TimesFM 10–90%")
    axis.plot(forecast_x, q50_y, color="#2563eb", linewidth=2.0, label="TimesFM median")
    if calibration is not None:
        day_ends = prediction.get("day_end_indices")
        if isinstance(day_ends, list) and len(day_ends) == 3:
            calibrated = _calibrated_returns(predicted_close, origin_close, day_ends, calibration)
            axis.plot(
                forecast_x,
                np.concatenate(([0.0], calibrated)),
                color="#d97706",
                linewidth=1.8,
                linestyle="--",
                label="TimesFM calibrated",
            )
    day_ends = prediction.get("day_end_indices")
    if isinstance(day_ends, list):
        for index in day_ends[:-1]:
            axis.axvline(close_timestamps[int(index)], color="#9ca3af", linewidth=0.9, linestyle=":")
    requested_start = prediction.get("requested_target_start") or prediction.get("target_day") or "unknown"
    horizon_bars = prediction.get("horizon_bars") or length
    axis.axhline(0.0, color="#9ca3af", linewidth=0.8)
    axis.set_title(
        f"{prediction.get('instrument', 'unknown')} · TimesFM 3.0 forecast\n"
        f"target start: {requested_start} · horizon: {horizon_bars} bars"
    )
    axis.set_ylabel("Close return from forecast origin")
    axis.set_xlabel("Timestamp")
    axis.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:.1%}"))
    locator = mdates.AutoDateLocator()
    axis.xaxis.set_major_locator(locator)
    axis.xaxis.set_major_formatter(mdates.ConciseDateFormatter(locator))
    axis.grid(alpha=0.22)
    axis.legend(loc="best", ncol=2)
    fig.tight_layout()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(output_path, dpi=160, bbox_inches="tight")
    plt.close(fig)


def _render_existing(args: argparse.Namespace) -> int:
    if args.render_forecast is None or args.output is None:
        raise ValueError("--render-forecast and --output are required for rendering")
    forecast = json.loads(args.render_forecast.read_text(encoding="utf-8"))
    if not isinstance(forecast, Mapping):
        raise ValueError("forecast artifact must be a JSON object")
    calibration: Mapping[str, Any] | None = None
    if args.calibration is not None and args.calibration.is_file():
        loaded = json.loads(args.calibration.read_text(encoding="utf-8"))
        if isinstance(loaded, Mapping):
            calibration = loaded
    _render(forecast, args.output, calibration)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _render_existing(args) if args.render_forecast is not None else _run(args)
    except (ImportError, OSError, TypeError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"timesfm forecast failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
