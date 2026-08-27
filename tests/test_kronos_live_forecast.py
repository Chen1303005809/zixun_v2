from __future__ import annotations

import sys
from datetime import date
from types import ModuleType, SimpleNamespace
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from zixun_v2 import kronos_live_forecast as bridge


def test_model_loader_retries_with_published_architecture_when_v1_loader_lacks_config(monkeypatch) -> None:
    calls: list[tuple[str, str, dict[str, object]]] = []

    class FakeTokenizer:
        @classmethod
        def from_pretrained(cls, model_id: str, **kwargs: object) -> str:
            calls.append(("tokenizer", model_id, kwargs))
            return "tokenizer"

    class FakeModel:
        @classmethod
        def from_pretrained(cls, model_id: str, **kwargs: object) -> str:
            calls.append(("model", model_id, kwargs))
            return "model"

    fake_model_module = ModuleType("model")
    fake_model_module.Kronos = FakeModel
    fake_model_module.KronosTokenizer = FakeTokenizer
    monkeypatch.setitem(sys.modules, "model", fake_model_module)
    engine = SimpleNamespace(
        load_native_kronos_models=lambda: (_ for _ in ()).throw(
            TypeError("missing 16 required positional arguments")
        ),
        DEFAULT_LOCAL_FILES_ONLY=True,
        DEFAULT_CACHE_DIR="/tmp/kronos-cache",
        DEFAULT_TOKENIZER_ID="tokenizer-id",
        DEFAULT_TOKENIZER_REVISION="tokenizer-revision",
        DEFAULT_MODEL_ID="model-id",
        DEFAULT_MODEL_REVISION="model-revision",
    )

    assert bridge._load_models(engine) == ("model", "tokenizer")
    assert calls[0] == (
        "tokenizer",
        "tokenizer-id",
        {
            "revision": "tokenizer-revision",
            **bridge._TOKENIZER_INIT,
            "local_files_only": True,
            "cache_dir": "/tmp/kronos-cache",
        },
    )
    assert calls[1] == (
        "model",
        "model-id",
        {
            "revision": "model-revision",
            **bridge._PREDICTOR_INIT,
            "local_files_only": True,
            "cache_dir": "/tmp/kronos-cache",
        },
    )


def test_model_loader_preserves_unrelated_v1_loader_errors() -> None:
    engine = SimpleNamespace(
        load_native_kronos_models=lambda: (_ for _ in ()).throw(TypeError("unexpected model error"))
    )

    with pytest.raises(TypeError, match="unexpected model error"):
        bridge._load_models(engine)


def test_target_horizon_is_fixed_at_21_bars_without_a_session_count_whitelist() -> None:
    bar_times = [
        "21:00:00",
        "22:00:00",
        "23:00:00",
        "00:00:00",
        "01:00:00",
        "09:00:00",
        "10:00:00",
        "14:00:00",
    ]
    context = pd.DataFrame(
        {
            "trading_day": [pd.Timestamp("2026-08-26")] * len(bar_times),
            "bar_time": bar_times,
            "timestamps": pd.to_datetime(
                [
                    "2026-08-25 21:00:00",
                    "2026-08-25 22:00:00",
                    "2026-08-25 23:00:00",
                    "2026-08-26 00:00:00",
                    "2026-08-26 01:00:00",
                    "2026-08-26 09:00:00",
                    "2026-08-26 10:00:00",
                    "2026-08-26 14:00:00",
                ]
            ).tz_localize("Asia/Shanghai"),
        }
    )
    context["close_timestamps"] = context["timestamps"] + pd.Timedelta(hours=1)
    engine = SimpleNamespace(
        pd=pd,
        DEFAULT_BAR_DURATION=pd.Timedelta(hours=1),
        SHANGHAI=ZoneInfo("Asia/Shanghai"),
    )

    target, checkpoint_indices = bridge._target_horizon(
        engine,
        context,
        context,
        date(2026, 8, 27),
    )

    assert len(target) == 21
    assert checkpoint_indices == (6, 13, 20)
    assert target["timestamps"].iloc[0] == pd.Timestamp("2026-08-26 21:00:00", tz="Asia/Shanghai")
    assert target["trading_day"].iloc[0] == pd.Timestamp("2026-08-27")


def test_target_horizon_keeps_available_actual_target_bars() -> None:
    bar_times = [
        "21:00:00",
        "22:00:00",
        "23:00:00",
        "00:00:00",
        "01:00:00",
        "02:00:00",
        "09:00:00",
        "10:00:00",
        "11:00:00",
        "13:00:00",
        "14:00:00",
    ]
    context = pd.DataFrame(
        {
            "trading_day": [pd.Timestamp("2026-08-26")] * len(bar_times),
            "bar_time": bar_times,
            "timestamps": pd.to_datetime(
                [
                    "2026-08-25 21:00:00",
                    "2026-08-25 22:00:00",
                    "2026-08-25 23:00:00",
                    "2026-08-26 00:00:00",
                    "2026-08-26 01:00:00",
                    "2026-08-26 02:00:00",
                    "2026-08-26 09:00:00",
                    "2026-08-26 10:00:00",
                    "2026-08-26 11:00:00",
                    "2026-08-26 13:00:00",
                    "2026-08-26 14:00:00",
                ]
            ).tz_localize("Asia/Shanghai"),
        }
    )
    context["close_timestamps"] = context["timestamps"] + pd.Timedelta(hours=1)
    engine = SimpleNamespace(
        pd=pd,
        DEFAULT_BAR_DURATION=pd.Timedelta(hours=1),
        SHANGHAI=ZoneInfo("Asia/Shanghai"),
    )
    actual = pd.DataFrame(
        {
            "trading_day": [pd.Timestamp("2026-08-27")] * 2,
            "bar_time": ["21:00:00", "22:00:00"],
            "timestamps": pd.to_datetime(["2026-08-26 21:00:00", "2026-08-26 22:00:00"]).tz_localize(
                "Asia/Shanghai"
            ),
            "close_timestamps": pd.to_datetime(
                ["2026-08-26 22:00:00", "2026-08-26 23:00:00"]
            ).tz_localize("Asia/Shanghai"),
        }
    )
    raw_frame = pd.concat([context, actual], ignore_index=True)

    target, checkpoint_indices = bridge._target_horizon(
        engine,
        context,
        raw_frame,
        date(2026, 8, 27),
    )

    assert len(target) == 21
    assert checkpoint_indices == (6, 13, 20)
    assert target["timestamps"].iloc[:2].tolist() == actual["timestamps"].tolist()
    assert target["bar_time"].iloc[2] == "23:00:00"
