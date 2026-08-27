"""Run or render a live fixed-horizon Kronos forecast owned by zixun_v2."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from pathlib import Path
from typing import Any

# These are the published architecture values for the pinned tokenizer and
# predictor IDs. They are a compatibility fallback for older model loaders.
_TOKENIZER_INIT = {
    "d_in": 6,
    "d_model": 256,
    "n_heads": 4,
    "ff_dim": 512,
    "n_enc_layers": 4,
    "n_dec_layers": 4,
    "ffn_dropout_p": 0.0,
    "attn_dropout_p": 0.0,
    "resid_dropout_p": 0.0,
    "s1_bits": 10,
    "s2_bits": 10,
    "beta": 0.05,
    "gamma0": 1.0,
    "gamma": 1.1,
    "zeta": 0.05,
    "group_size": 4,
}
_PREDICTOR_INIT = {
    "s1_bits": 10,
    "s2_bits": 10,
    "n_layers": 8,
    "d_model": 512,
    "n_heads": 8,
    "ff_dim": 1024,
    "ffn_dropout_p": 0.25,
    "attn_dropout_p": 0.1,
    "resid_dropout_p": 0.25,
    "token_dropout_p": 0.1,
    "learn_te": True,
}
_HISTORY_PLOT_BARS = 500
_FORECAST_HORIZON_BARS = 21
# The existing news-calibration artifact has three adjustment anchors. They
# divide the fixed 21-bar path into equal seven-bar segments; they are not
# trading-day boundaries.
_CALIBRATION_CHECKPOINT_INDICES = (6, 13, 20)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Live K-line Kronos 21-bar forecast bridge")
    parser.add_argument("--output-dir", type=Path, help="directory for forecast artifacts")
    parser.add_argument("--target-start", help="selected forecast start trading day (YYYY-MM-DD)")
    parser.add_argument("--device", default="auto")
    parser.add_argument("--render-forecast", type=Path, help="render an existing forecast_result.json instead")
    parser.add_argument("--calibration", type=Path, help="optional calibration.json for an orange overlay")
    parser.add_argument("--output", type=Path, help="output PNG for --render-forecast")
    return parser


def _load_engine():  # type: ignore[no-untyped-def]
    from zixun_v2.kronos import three_day_json_forecast as engine
    return engine


def _load_models(engine: Any):  # type: ignore[no-untyped-def]
    try:
        return engine.load_native_kronos_models()
    except TypeError as exc:
        if "required positional arguments" not in str(exc):
            raise
        from model import Kronos, KronosTokenizer

        kwargs: dict[str, object] = {"local_files_only": engine.DEFAULT_LOCAL_FILES_ONLY}
        if engine.DEFAULT_CACHE_DIR is not None:
            kwargs["cache_dir"] = str(engine.DEFAULT_CACHE_DIR)
        tokenizer = KronosTokenizer.from_pretrained(
            engine.DEFAULT_TOKENIZER_ID,
            revision=engine.DEFAULT_TOKENIZER_REVISION,
            **_TOKENIZER_INIT,
            **kwargs,
        )
        model = Kronos.from_pretrained(
            engine.DEFAULT_MODEL_ID,
            revision=engine.DEFAULT_MODEL_REVISION,
            **_PREDICTOR_INIT,
            **kwargs,
        )
        return model, tokenizer


def _provider_frame(engine: Any, payload: Mapping[str, Any]):  # type: ignore[no-untyped-def]
    if not isinstance(payload.get("data"), list):
        raise ValueError("provider payload must contain a list-valued data field")
    instrument = str(payload.get("Ins") or "").strip()
    if not instrument:
        raise ValueError("provider payload has no Ins instrument")
    records: list[dict[str, object]] = []
    for item in payload["data"]:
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
    frame = engine.pd.DataFrame.from_records(records)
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
    frame[numeric_columns] = frame[numeric_columns].apply(engine.pd.to_numeric, errors="coerce")
    frame["timestamps"] = engine.pd.to_datetime(
        frame["calendar_day"].astype(str) + " " + frame["bar_time"].astype(str),
        format="%Y%m%d %H:%M:%S",
        errors="raise",
    ).dt.tz_localize(engine.SHANGHAI)
    frame["close_timestamps"] = frame["timestamps"] + engine.DEFAULT_BAR_DURATION
    frame["trading_day"] = engine.pd.to_datetime(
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
            *engine.MODEL_FEATURES,
            "open_interest",
            "calendar_day",
            "bar_time",
            "cumulative_volume",
            "cumulative_amount",
        ]
    ]
    engine._validate_frame(frame)
    return frame, instrument


def _parse_target_start(value: str | None) -> date:
    if not value:
        raise ValueError("--target-start is required for prediction")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError("target start must use YYYY-MM-DD") from exc


def _next_weekday(day: date) -> date:
    cursor = day + timedelta(days=1)
    while cursor.weekday() >= 5:
        cursor += timedelta(days=1)
    return cursor


def _target_slot(engine: Any, *, trading_day: date, bar_time: str) -> dict[str, object]:  # type: ignore[no-untyped-def]
    calendar_day = trading_day - timedelta(days=1) if bar_time >= "20:00:00" else trading_day
    timestamp = engine.pd.Timestamp(f"{calendar_day.isoformat()} {bar_time}").tz_localize(engine.SHANGHAI)
    return {
        "timestamps": timestamp,
        "close_timestamps": timestamp + engine.DEFAULT_BAR_DURATION,
        "trading_day": engine.pd.Timestamp(trading_day),
        "bar_time": bar_time,
    }


def _target_horizon(
    engine: Any,
    context: Any,
    raw_frame: Any,
    target_start: date,
):  # type: ignore[no-untyped-def]
    """Build a fixed 21-bar path, preserving actual target bars when present.

    Kronos consumes bar sequences, so session length is deliberately not a
    validity criterion.  The last observed session supplies timestamp slots
    only when the provider has no actual target bar for that position.
    """

    latest_day = context["trading_day"].max()
    template = context.loc[context["trading_day"] == latest_day].sort_values("timestamps", kind="stable")
    bar_times = list(dict.fromkeys(str(value) for value in template["bar_time"].tolist()))
    if not bar_times:
        raise ValueError("provider history has no timestamp template before the forecast start")
    columns = ["timestamps", "close_timestamps", "trading_day", "bar_time"]
    first_target = engine.pd.Timestamp(target_start)
    target = (
        raw_frame.loc[raw_frame["trading_day"] >= first_target, columns]
        .sort_values("timestamps", kind="stable")
        .head(_FORECAST_HORIZON_BARS)
        .copy()
    )
    if len(target) == _FORECAST_HORIZON_BARS:
        return target.reset_index(drop=True), _CALIBRATION_CHECKPOINT_INDICES

    if target.empty:
        next_day = target_start
        next_index = 0
    else:
        last_day = engine.pd.Timestamp(target["trading_day"].iloc[-1]).date()
        last_time = str(target["bar_time"].iloc[-1])
        next_day = last_day
        try:
            next_index = bar_times.index(last_time) + 1
        except ValueError:
            # A special early-close bar has no ordinary-template successor;
            # continue at the next trading day rather than rejecting it.
            next_index = len(bar_times)
        if next_index >= len(bar_times):
            next_day = _next_weekday(next_day)
            next_index = 0

    rows: list[dict[str, object]] = []
    while len(target) + len(rows) < _FORECAST_HORIZON_BARS:
        rows.append(_target_slot(engine, trading_day=next_day, bar_time=bar_times[next_index]))
        next_index += 1
        if next_index == len(bar_times):
            next_day = _next_weekday(next_day)
            next_index = 0
    generated = engine.pd.DataFrame.from_records(rows)
    target = engine.pd.concat([target, generated], ignore_index=True)
    return target, _CALIBRATION_CHECKPOINT_INDICES


def _sample_paths(engine: Any, context: Any, target: Any, device_name: str):  # type: ignore[no-untyped-def]
    config = engine.ThreeDayForecastConfig(device=device_name)
    model, tokenizer = _load_models(engine)
    device = engine.resolve_device(config.device)
    engine.set_seed(config.seed)
    model = model.to(device)
    tokenizer = tokenizer.to(device)
    model.eval()
    tokenizer.eval()
    values = context[engine.MODEL_FEATURES].to_numpy(dtype=engine.np.float64)
    mean = values.mean(axis=0)
    std = values.std(axis=0)
    normalized_context = engine.np.clip(
        (values - mean) / (std + config.normalization_epsilon),
        -config.clip,
        config.clip,
    ).astype(engine.np.float32)
    x = engine.torch.from_numpy(normalized_context[None, ...]).to(device)
    x_stamp = engine.torch.from_numpy(engine._time_features(context["timestamps"])[None, ...]).to(device)
    y_stamp = engine.torch.from_numpy(engine._time_features(target["timestamps"])[None, ...]).to(device)
    inference_args = {
        "max_context": config.max_context,
        "pred_len": len(target),
        "clip": config.clip,
        "T": config.temperature,
        "top_k": config.top_k,
        "top_p": config.top_p,
        "verbose": False,
    }
    try:
        normalized_samples = engine.auto_regressive_inference(
            tokenizer,
            model,
            x,
            x_stamp,
            y_stamp,
            sample_count=config.sample_count,
            return_samples=True,
            **inference_args,
        )
        normalized_samples = engine.np.asarray(normalized_samples)
        if normalized_samples.ndim != 4:
            raise ValueError("return_samples=True must return [batch, sample, bars, feature]")
        normalized_samples = normalized_samples[:, :, -len(target) :, :]
    except TypeError as exc:
        if "return_samples" not in str(exc):
            raise
        samples: list[Any] = []
        for _ in range(config.sample_count):
            one = engine.auto_regressive_inference(
                tokenizer,
                model,
                x,
                x_stamp,
                y_stamp,
                sample_count=1,
                **inference_args,
            )
            one = engine.np.asarray(one)
            if one.ndim != 3 or one.shape[0] != 1:
                raise ValueError("Kronos package API must return [batch, bars, feature]") from exc
            samples.append(one[0, -len(target) :, :])
        normalized_samples = engine.np.stack(samples, axis=0)[None, ...]
    raw_paths = normalized_samples[0] * (std + config.normalization_epsilon) + mean
    raw_paths = engine.np.asarray(raw_paths, dtype=engine.np.float64)
    diagnostics = engine._path_diagnostics(raw_paths)
    if diagnostics["raw_nonfinite_values"]:
        raise RuntimeError("Native Kronos produced non-finite values")
    return engine._sanitize_paths(raw_paths), raw_paths, config, device, diagnostics


def _actual_close(raw_frame: Any, target: Any):  # type: ignore[no-untyped-def]
    by_timestamp = {
        row.timestamps: float(row.close)
        for row in raw_frame[["timestamps", "close"]].dropna().itertuples(index=False)
    }
    return [by_timestamp.get(timestamp) for timestamp in target["timestamps"].tolist()]


def _write_json(engine: Any, path: Path, payload: Mapping[str, Any]) -> None:  # type: ignore[no-untyped-def]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(engine._json_safe(payload), ensure_ascii=False, indent=2, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def _run(args: argparse.Namespace) -> int:
    if args.output_dir is None:
        raise ValueError("--output-dir is required for prediction")
    payload = json.load(sys.stdin)
    if not isinstance(payload, Mapping):
        raise ValueError("stdin must contain a provider JSON object")
    target_start = _parse_target_start(args.target_start)
    engine = _load_engine()
    raw_frame, instrument = _provider_frame(engine, payload)
    known_days = {engine.pd.Timestamp(value).date() for value in raw_frame["trading_day"].unique()}
    latest_observed_day = max(known_days)
    if target_start <= latest_observed_day and target_start not in known_days:
        raise ValueError(f"selected target {target_start.isoformat()} is not a trading day in provider history")
    first_target = engine.pd.Timestamp(target_start)
    history = raw_frame.loc[raw_frame["trading_day"] < first_target].tail(_HISTORY_PLOT_BARS).copy()
    context = history.tail(engine.DEFAULT_LOOKBACK).copy()
    if len(context) != engine.DEFAULT_LOOKBACK:
        raise ValueError("provider history does not contain enough bars before the selected first target day")
    target, day_end_indices = _target_horizon(engine, context, raw_frame, target_start)
    paths, raw_paths, config, device, diagnostics = _sample_paths(engine, context, target, args.device)
    origin_close = float(context["close"].iloc[-1])
    predicted_path = engine.np.median(paths, axis=0)
    mean_path = engine.np.mean(paths, axis=0)
    median_path = engine.np.median(paths, axis=0)
    q10_path = engine.np.quantile(paths, 0.10, axis=0)
    q90_path = engine.np.quantile(paths, 0.90, axis=0)
    sample_returns = paths[:, list(day_end_indices), 3] / origin_close - 1.0
    predicted_returns = predicted_path[list(day_end_indices), 3] / origin_close - 1.0
    actual_close = _actual_close(raw_frame, target)
    origin_timestamp = context["close_timestamps"].iloc[-1]
    target_close_timestamps = target["close_timestamps"].tolist()
    checkpoint_days = [
        engine.pd.Timestamp(target["trading_day"].iloc[index]).date().isoformat()
        for index in day_end_indices
    ]
    output_dir = args.output_dir.resolve()
    kronos = {
        "instrument": instrument,
        "split": "live",
        "origin_timestamp": origin_timestamp,
        "forecast_origin": origin_timestamp,
        "origin_trading_day": context["trading_day"].iloc[-1].date().isoformat(),
        "target_day": target_start.isoformat(),
        "target_days": checkpoint_days,
        "requested_target_start": target_start.isoformat(),
        "horizon_bars": _FORECAST_HORIZON_BARS,
        "calibration_endpoint_kind": "seven_bar_checkpoints",
        "target_timestamps": target["timestamps"].tolist(),
        "target_close_timestamps": target_close_timestamps,
        "target_close_at": [target_close_timestamps[index] for index in day_end_indices],
        "pred_len": len(target),
        "day_end_indices": list(day_end_indices),
        "origin_close": origin_close,
        "history_timestamps": history["timestamps"].tolist(),
        "history_close": history["close"].tolist(),
        "history_bar_count": len(history),
        "mean_path": mean_path.tolist(),
        "median_path": median_path.tolist(),
        "q10_path": q10_path.tolist(),
        "q90_path": q90_path.tolist(),
        "predicted_path": predicted_path.tolist(),
        "sample_endpoint_returns": sample_returns.tolist(),
        "day1_up_probability": float(engine.np.mean(sample_returns[:, 0] > 0)),
        "day2_up_probability": float(engine.np.mean(sample_returns[:, 1] > 0)),
        "day3_up_probability": float(engine.np.mean(sample_returns[:, 2] > 0)),
        "day1_predicted_return": float(predicted_returns[0]),
        "day2_predicted_return": float(predicted_returns[1]),
        "day3_predicted_return": float(predicted_returns[2]),
        "actual_close": actual_close,
        "actual_bar_count": sum(value is not None for value in actual_close),
        **diagnostics,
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
            "lookback": config.lookback,
            "sample_count": config.sample_count,
            "temperature": config.temperature,
            "top_k": config.top_k,
            "top_p": config.top_p,
            "max_context": config.max_context,
            "clip": config.clip,
            "normalization_epsilon": config.normalization_epsilon,
            "seed": config.seed,
            "device": str(device),
        },
        "kronos": kronos,
        "metrics": {
            "mode": "live_forecast",
            "actual_bar_count": kronos["actual_bar_count"],
            "target_bar_count": len(target),
        },
    }
    result_path = output_dir / "forecast_result.json"
    metrics_path = output_dir / "metrics.json"
    paths_path = output_dir / "forecast_paths.csv"
    _write_json(engine, result_path, forecast)
    _write_json(engine, metrics_path, forecast["metrics"])
    path_table = engine.pd.DataFrame(
        {
            "timestamp": target["timestamps"],
            "close_timestamp": target["close_timestamps"],
            "trading_day": target["trading_day"],
            "actual_close": actual_close,
            "kronos_q10_close": q10_path[:, 3],
            "kronos_q50_close": median_path[:, 3],
            "kronos_q90_close": q90_path[:, 3],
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
                "horizon_bars": _FORECAST_HORIZON_BARS,
            },
            ensure_ascii=False,
        )
    )
    return 0


def _path_close(np: Any, kronos: Mapping[str, Any], field: str, length: int):  # type: ignore[no-untyped-def]
    values = np.asarray(kronos.get(field), dtype=np.float64)
    if values.ndim != 2 or values.shape != (length, 6):
        raise ValueError(f"kronos.{field} has an invalid path shape")
    return values[:, 3]


def _calibrated_returns(
    np: Any,
    predicted_close: Any,
    origin_close: float,
    day_ends: Sequence[int],
    calibration: Mapping[str, Any],
):  # type: ignore[no-untyped-def]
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
        offsets[previous_index + 1 : end_index + 1] = np.linspace(
            previous_shift, shifts[day], count + 1
        )[1:]
        previous_index, previous_shift = end_index, shifts[day]
    return predicted_close / origin_close - 1.0 + offsets


def _render(forecast: Mapping[str, Any], output_path: Path, calibration: Mapping[str, Any] | None) -> None:
    os.environ.setdefault("MPLCONFIGDIR", str(Path(tempfile.gettempdir()) / "zixun-v2-matplotlib"))
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt
    import numpy as np
    import pandas as pd
    from matplotlib.ticker import FuncFormatter

    kronos = forecast.get("kronos")
    if not isinstance(kronos, Mapping):
        raise ValueError("forecast has no kronos payload")
    raw_timestamps = kronos.get("target_close_timestamps")
    if not isinstance(raw_timestamps, list) or not raw_timestamps:
        raise ValueError("forecast has no target close timestamps")
    close_timestamps = pd.DatetimeIndex([pd.Timestamp(value) for value in raw_timestamps])
    origin_timestamp = pd.Timestamp(kronos.get("forecast_origin") or kronos.get("origin_timestamp"))
    origin_close = float(kronos.get("origin_close"))
    if origin_close == 0:
        raise ValueError("forecast origin close cannot be zero")
    length = len(close_timestamps)
    q10_close = _path_close(np, kronos, "q10_path", length)
    q50_close = _path_close(np, kronos, "median_path", length)
    q90_close = _path_close(np, kronos, "q90_path", length)
    predicted_close = _path_close(np, kronos, "predicted_path", length)
    forecast_x = pd.DatetimeIndex([origin_timestamp, *close_timestamps.tolist()])
    q10_y = np.concatenate(([0.0], q10_close / origin_close - 1.0))
    q50_y = np.concatenate(([0.0], q50_close / origin_close - 1.0))
    q90_y = np.concatenate(([0.0], q90_close / origin_close - 1.0))
    fig, axis = plt.subplots(figsize=(14, 7))
    history_timestamps = kronos.get("history_timestamps")
    history_close = kronos.get("history_close")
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
            axis.plot(
                history_x,
                history_y,
                color="#6b7280",
                linewidth=1.15,
                label="input close",
            )
    actual = kronos.get("actual_close")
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
    axis.fill_between(forecast_x, q10_y, q90_y, color="#2563eb", alpha=0.18, label="Kronos 10–90%")
    axis.plot(forecast_x, q50_y, color="#2563eb", linewidth=2.0, label="Kronos median")
    if calibration is not None:
        day_ends = kronos.get("day_end_indices")
        if isinstance(day_ends, list) and len(day_ends) == 3:
            calibrated = _calibrated_returns(np, predicted_close, origin_close, day_ends, calibration)
            axis.plot(
                forecast_x,
                np.concatenate(([0.0], calibrated)),
                color="#d97706",
                linewidth=1.8,
                linestyle="--",
                label="Kronos calibrated",
            )
    day_ends = kronos.get("day_end_indices")
    if isinstance(day_ends, list):
        for index in day_ends[:-1]:
            axis.axvline(close_timestamps[int(index)], color="#9ca3af", linewidth=0.9, linestyle=":")
    requested_start = kronos.get("requested_target_start") or kronos.get("target_day") or "unknown"
    horizon_bars = kronos.get("horizon_bars") or length
    axis.axhline(0.0, color="#9ca3af", linewidth=0.8)
    axis.set_title(
        f"{kronos.get('instrument', 'unknown')} · Kronos forecast\n"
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
    except (OSError, TypeError, ValueError, json.JSONDecodeError, RuntimeError) as exc:
        print(f"live forecast failed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
