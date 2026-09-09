from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from zixun_v2 import timesfm_live_forecast as bridge


def test_probability_above_threshold_is_interpolated_from_quantiles() -> None:
    probability = bridge._probability_above_threshold(
        [90.0, 95.0, 100.0, 105.0, 110.0],
        [0.1, 0.3, 0.5, 0.7, 0.9],
        102.5,
    )

    assert probability == pytest.approx(0.4)


def test_probability_above_threshold_clamps_outside_returned_quantile_range() -> None:
    levels = [0.1, 0.5, 0.9]

    assert bridge._probability_above_threshold([100.0, 110.0, 120.0], levels, 90.0) == pytest.approx(0.9)
    assert bridge._probability_above_threshold([100.0, 110.0, 120.0], levels, 130.0) == pytest.approx(0.1)


def test_forecast_arrays_rejects_non_21_bar_output() -> None:
    output = SimpleNamespace(
        forecast=np.zeros(20, dtype=np.float32),
        quantiles=np.zeros((20, 9), dtype=np.float32),
    )

    with pytest.raises(ValueError, match="expected 21"):
        bridge._forecast_arrays(output)


def test_timesfm_renderer_handles_generic_prediction_artifact(tmp_path) -> None:
    start = datetime.fromisoformat("2026-08-26T15:00:00+08:00")
    timestamps = [(start + timedelta(hours=index)).isoformat() for index in range(21)]
    p50 = [100.0 + index for index in range(21)]
    forecast = {
        "prediction": {
            "instrument": "rb2609",
            "forecast_origin": "2026-08-25T10:00:00+08:00",
            "origin_close": 100.0,
            "target_close_timestamps": timestamps,
            "day_end_indices": [6, 13, 20],
            "requested_target_start": "2026-08-26",
            "p10_close": [value - 1 for value in p50],
            "p50_close": p50,
            "p90_close": [value + 1 for value in p50],
            "predicted_close": p50,
            "history_timestamps": ["2026-08-25T09:00:00+08:00"],
            "history_close": [99.0],
        }
    }

    output = tmp_path / "timesfm.png"
    bridge._render(forecast, output, calibration=None)

    assert output.read_bytes().startswith(b"\x89PNG")
