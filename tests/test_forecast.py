from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from zixun_v2.api.app import create_app
from zixun_v2.calibration import (
    CalibrationConfig,
    LLMResponse,
    apply_calibration,
    calibrate_forecast,
    call_llm,
    load_forecast,
    retrieve_articles,
)
from zixun_v2.forecast import (
    FetchedKline,
    ForecastExecutionError,
    ForecastJobService,
    ForecastSelectionError,
    PredictionExecution,
    artifact_paths,
    fetch_kline_by_count,
    forecast_kline_request_window,
    forecast_target_days,
    render_calibrated_plot,
    run_prediction,
)
from zixun_v2.jobs import Worker
from zixun_v2.models import Article, ArticleCommodity, Commodity, Job
from zixun_v2.settings import Settings


def _forecast_payload() -> dict:
    return {
        "kronos": {
            "instrument": "rb2609",
            "forecast_origin": "2026-08-25T10:00:00+08:00",
            "origin_timestamp": "2026-08-25T10:00:00+08:00",
            "origin_trading_day": "2026-08-25",
            "origin_close": 100.0,
            "history_timestamps": [
                "2026-08-24T14:00:00+08:00",
                "2026-08-25T09:00:00+08:00",
            ],
            "history_close": [98.0, 100.0],
            "target_days": ["2026-08-26", "2026-08-27", "2026-08-28"],
            "target_close_at": [
                "2026-08-26T15:00:00+08:00",
                "2026-08-27T15:00:00+08:00",
                "2026-08-28T15:00:00+08:00",
            ],
            "target_close_timestamps": [
                "2026-08-26T15:00:00+08:00",
                "2026-08-27T15:00:00+08:00",
                "2026-08-28T15:00:00+08:00",
            ],
            "day_end_indices": [0, 1, 2],
            "predicted_path": [
                [100.0, 101.0, 99.0, 101.0, 1.0, 1.0],
                [101.0, 102.0, 100.0, 102.0, 1.0, 1.0],
                [102.0, 104.0, 101.0, 103.0, 1.0, 1.0],
            ],
            "q10_path": [
                [100.0, 100.5, 99.0, 100.0, 1.0, 1.0],
                [100.0, 101.0, 99.5, 100.5, 1.0, 1.0],
                [100.5, 102.0, 100.0, 101.0, 1.0, 1.0],
            ],
            "median_path": [
                [100.0, 101.0, 99.0, 101.0, 1.0, 1.0],
                [101.0, 102.0, 100.0, 102.0, 1.0, 1.0],
                [102.0, 104.0, 101.0, 103.0, 1.0, 1.0],
            ],
            "q90_path": [
                [100.0, 102.0, 99.5, 101.5, 1.0, 1.0],
                [101.5, 103.0, 100.5, 102.5, 1.0, 1.0],
                [102.5, 105.0, 101.5, 104.0, 1.0, 1.0],
            ],
            "actual_close": [None, None, None],
            "day1_up_probability": 0.60,
            "day2_up_probability": 0.55,
            "day3_up_probability": 0.52,
        }
    }


def _write_forecast(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_forecast_payload()), encoding="utf-8")
    return path


def _timesfm_forecast_payload() -> dict:
    p50 = [100.0 + index for index in range(21)]
    return {
        "model": {
            "provider_id": "timesfm",
            "model_version": "3.0",
            "prediction_target": "close",
        },
        "prediction": {
            "provider_id": "timesfm",
            "instrument": "rb2609",
            "forecast_origin": "2026-08-25T10:00:00+08:00",
            "origin_timestamp": "2026-08-25T10:00:00+08:00",
            "origin_trading_day": "2026-08-25",
            "origin_close": 100.0,
            "target_days": ["2026-08-26", "2026-08-27", "2026-08-28"],
            "target_close_at": [
                "2026-08-26T15:00:00+08:00",
                "2026-08-27T15:00:00+08:00",
                "2026-08-28T15:00:00+08:00",
            ],
            "day_end_indices": [6, 13, 20],
            "p50_close": p50,
            "predicted_returns": [p50[6] / 100 - 1, p50[13] / 100 - 1, p50[20] / 100 - 1],
            "up_probabilities": [0.6, 0.7, 0.8],
        },
    }


def _write_kline(path: Path, contract: str = "rb2609") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"Ins": contract, "data": [{"T": "09:00:00"}]}), encoding="utf-8")


def test_load_forecast_accepts_generic_timesfm_prediction_contract(tmp_path) -> None:
    path = tmp_path / "timesfm-forecast.json"
    path.write_text(json.dumps(_timesfm_forecast_payload()), encoding="utf-8")

    snapshot = load_forecast(path)

    assert snapshot.provider_id == "timesfm"
    assert snapshot.model_version == "3.0"
    assert [item.predicted_return for item in snapshot.days] == pytest.approx([0.06, 0.13, 0.20])
    assert [item.up_probability for item in snapshot.days] == [0.6, 0.7, 0.8]


def test_forecast_job_captures_timesfm_provider(test_settings, database) -> None:
    job = ForecastJobService(database, test_settings).enqueue(
        contract="rb2609",
        commodity_code="rebar",
        target_start_date="2020-01-06",
        calibrate=False,
        forecast_provider="timesfm",
    )

    assert job.payload["forecast_provider"] == "timesfm"


def test_run_prediction_routes_timesfm_without_loading_the_model(
    test_settings, database, tmp_path, monkeypatch
) -> None:
    settings = test_settings.model_copy(
        update={
            "forecast_output_dir": tmp_path / "outputs",
            "timesfm_device": "cuda",
            "timesfm_revision": "demo-revision",
            "timesfm_local_files_only": True,
        }
    )
    job = ForecastJobService(database, settings).enqueue(
        contract="rb2609",
        commodity_code="rebar",
        target_start_date="2020-01-06",
        calibrate=False,
        forecast_provider="timesfm",
    )
    calls: list[tuple[object, ...]] = []

    def fake_run(command, **_kwargs):  # type: ignore[no-untyped-def]
        calls.append(tuple(command))
        paths = artifact_paths(settings, job)
        paths["forecast_result"].parent.mkdir(parents=True, exist_ok=True)
        paths["forecast_result"].write_text(json.dumps(_timesfm_forecast_payload()), encoding="utf-8")
        return type("Completed", (), {"returncode": 0, "stdout": "ok", "stderr": ""})()

    monkeypatch.setattr("zixun_v2.forecast.subprocess.run", fake_run)

    execution = run_prediction(settings, job, {"Ins": "rb2609", "data": []})

    assert execution.provider_id == "timesfm"
    assert calls and calls[0][1].endswith("timesfm_live_forecast.py")
    assert "--checkpoint" in calls[0]
    assert "--local-files-only" in calls[0]
    assert "cuda" in calls[0]


def _article(
    source_id: str,
    *,
    identity: str,
    title: str,
    published_at: datetime,
    available_at: datetime,
) -> Article:
    article = Article(
        source_id=source_id,
        identity_key=identity,
        canonical_url=f"https://example.test/{identity}",
        title=title,
        body_text="供应收缩、库存下降，形成可用于校准的基本面信号。",
        summary="库存下降，供应收缩。",
        published_at=published_at,
        first_seen_at=available_at,
        available_at=available_at,
        ingest_mode="latest",
        content_hash=f"hash-{identity}",
        content_type="article",
        event_type="supply_data",
        price_echo=False,
        parser_version="test",
    )
    article.commodities.append(ArticleCommodity(commodity_code="rebar", classification_basis="test"))
    return article


def test_retrieval_uses_v2_articles_and_never_admits_future_information(database, tmp_path) -> None:
    before_origin = datetime(2026, 8, 25, 1, tzinfo=UTC)  # 09:00 Shanghai
    after_origin = datetime(2026, 8, 25, 3, tzinfo=UTC)  # 11:00 Shanghai
    database.add_all(
        [
            _article(
                "fixture_news",
                identity="before",
                title="螺纹钢库存下降",
                published_at=before_origin,
                available_at=before_origin,
            ),
            _article(
                "fixture_news",
                identity="after",
                title="螺纹钢午后新增消息",
                published_at=after_origin,
                available_at=after_origin,
            ),
        ]
    )
    database.commit()
    snapshot = load_forecast(_write_forecast(tmp_path / "forecast_result.json"))
    commodity = database.get(Commodity, "rebar")
    assert commodity is not None

    articles, meta = retrieve_articles(
        database,
        commodity=commodity,
        snapshot=snapshot,
        config=CalibrationConfig(fallback_to_sector=False),
    )

    assert [article.title for article in articles] == ["螺纹钢库存下降"]
    assert articles[0].eligible_endpoint_indices == (0, 1, 2)
    assert meta.commodity_queried == ("rebar",)


def test_calibration_clamps_llm_shifts_and_keeps_explicit_close_endpoints(tmp_path) -> None:
    snapshot = load_forecast(_write_forecast(tmp_path / "forecast_result.json"))
    result = apply_calibration(
        snapshot,
        {
            "view": "bullish",
            "confidence": 2.0,
            "commentary": "测试",
            "days": {
                str(day): {"agreement": "disagree", "prob_shift": 1.0, "return_shift": 1.0}
                for day in (1, 2, 3)
            },
        },
        CalibrationConfig(),
        commodity_fallback=False,
        commodity_queried=("rebar",),
        used_articles=(),
    )

    assert result.confidence == 1.0
    assert result.days[0].applied_prob_shift == pytest.approx(0.10)
    assert result.days[0].applied_return_shift == pytest.approx(0.015)
    assert result.days[0].target_close_at.isoformat() == "2026-08-26T15:00:00+08:00"


def test_missing_llm_key_writes_a_passthrough_calibration(database, test_settings, tmp_path, monkeypatch) -> None:
    seen_at = datetime(2026, 8, 25, 1, tzinfo=UTC)
    database.add(
        _article(
            "fixture_news",
            identity="llm",
            title="螺纹钢供应收缩",
            published_at=seen_at,
            available_at=seen_at,
        )
    )
    database.commit()
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    forecast_path = _write_forecast(tmp_path / "forecast_result.json")
    calibration_path = tmp_path / "calibration.json"

    execution = calibrate_forecast(database, test_settings, forecast_path, calibration_path)

    payload = json.loads(calibration_path.read_text(encoding="utf-8"))
    assert execution.status == "degraded"
    assert execution.error_code == "llm_config_error"
    assert payload["meta"]["llm_error"]
    assert payload["days"][0]["calibrated"] == payload["days"][0]["original"]


def test_dotenv_openai_key_reaches_llm_without_a_process_environment_key(tmp_path, monkeypatch) -> None:
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("OPENAI_API_KEY=dotenv-test-key\n", encoding="utf-8")
    settings = Settings(_env_file=dotenv_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    seen: dict[str, object] = {}

    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        @staticmethod
        def json() -> dict[str, object]:
            return {
                "choices": [{"message": {"content": '{"view":"range"}'}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }

    def fake_post(_url: str, **kwargs: object) -> FakeResponse:
        seen.update(kwargs)
        return FakeResponse()

    monkeypatch.setattr("zixun_v2.calibration.httpx.post", fake_post)

    response = call_llm(
        [{"role": "user", "content": "test"}],
        CalibrationConfig(max_retries=0),
        api_key=settings.resolved_openai_api_key(),
    )

    assert response.parsed == {"view": "range"}
    assert seen["headers"] == {"Authorization": "Bearer dotenv-test-key"}


def test_calibration_passes_dotenv_key_to_llm(database, test_settings, tmp_path, monkeypatch) -> None:
    seen_at = datetime(2026, 8, 25, 1, tzinfo=UTC)
    database.add(
        _article(
            "fixture_news",
            identity="dotenv-key",
            title="螺纹钢库存下降",
            published_at=seen_at,
            available_at=seen_at,
        )
    )
    database.commit()
    dotenv_path = tmp_path / ".env"
    dotenv_path.write_text("OPENAI_API_KEY=dotenv-test-key\n", encoding="utf-8")
    dotenv_settings = Settings(_env_file=dotenv_path)
    settings = test_settings.model_copy(update={"openai_api_key": dotenv_settings.openai_api_key})
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    seen: dict[str, str | None] = {}

    def fake_call_llm(_messages, _config, *, api_key=None):  # type: ignore[no-untyped-def]
        seen["api_key"] = api_key
        return LLMResponse(
            raw_text="{}",
            parsed={
                "view": "range",
                "confidence": 0.5,
                "commentary": "测试校准",
                "days": {
                    str(day): {"agreement": "agree", "prob_shift": 0.0, "return_shift": 0.0}
                    for day in (1, 2, 3)
                },
            },
            model="test-model",
            prompt_tokens=1,
            completion_tokens=1,
            attempt=1,
        )

    monkeypatch.setattr("zixun_v2.calibration.call_llm", fake_call_llm)
    execution = calibrate_forecast(
        database,
        settings,
        _write_forecast(tmp_path / "forecast_result.json"),
        tmp_path / "calibration.json",
    )

    assert execution.status == "succeeded"
    assert seen == {"api_key": "dotenv-test-key"}


def test_artifact_renderer_handles_future_only_prediction_with_calibration(database, test_settings, tmp_path) -> None:
    settings = test_settings.model_copy(update={"forecast_output_dir": tmp_path / "outputs"})
    job = ForecastJobService(database, settings).enqueue(
        contract="rb2609",
        commodity_code="rebar",
        target_start_date="2020-01-06",
        calibrate=True,
    )
    paths = artifact_paths(settings, job)
    _write_forecast(paths["forecast_result"])
    paths["calibration"].write_text(
        json.dumps(
            {
                "days": [
                    {"day": 1, "applied_shift": {"return": 0.001}},
                    {"day": 2, "applied_shift": {"return": -0.002}},
                    {"day": 3, "applied_shift": {"return": 0.003}},
                ]
            }
        ),
        encoding="utf-8",
    )

    assert render_calibrated_plot(settings, job) is None
    assert paths["plot"].read_bytes().startswith(b"\x89PNG")


def test_commodity_api_includes_de_duplicated_news_count(database, test_settings) -> None:
    original = _article(
        "fixture_news",
        identity="commodity-count",
        title="螺纹钢资讯计数",
        published_at=datetime(2026, 8, 25, 1, tzinfo=UTC),
        available_at=datetime(2026, 8, 25, 1, tzinfo=UTC),
    )
    database.add(original)
    database.flush()
    duplicate = _article(
        "fixture_news",
        identity="commodity-count-duplicate",
        title="螺纹钢资讯计数（重复）",
        published_at=datetime(2026, 8, 25, 2, tzinfo=UTC),
        available_at=datetime(2026, 8, 25, 2, tzinfo=UTC),
    )
    duplicate.duplicate_of_id = original.id
    database.add(duplicate)
    database.commit()

    with TestClient(create_app(test_settings)) as client:
        payload = client.get("/api/v1/commodities").json()

    rebar = next(item for item in payload if item["code"] == "rebar")
    assert rebar["news_count"] == 1


def test_api_enqueues_a_live_forecast_for_selected_commodity_and_target(test_settings, tmp_path) -> None:
    settings = test_settings.model_copy(
        update={"kline_cache_dir": tmp_path / "kline-cache", "kline_dir": tmp_path / "legacy"}
    )
    app = create_app(settings)
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/forecast-runs",
            json={
                "contract": "rb2609",
                "commodity_code": "rebar",
                "target_start_date": "2020-01-06",
            },
        )
        assert created.status_code == 202
        assert created.json()["kind"] == "forecast"
        assert created.json()["contract"] == "rb2609"
        assert created.json()["target_days"] == ["2020-01-06", "2020-01-07", "2020-01-08"]
        source_id = client.get("/api/v1/sources").json()[0]["id"]
        crawl = client.post("/api/v1/crawl-runs", json={"source_id": source_id, "mode": "latest"})
        assert crawl.status_code == 202
        conflict = client.post(
            "/api/v1/forecast-runs",
            json={
                "contract": "rb2609",
                "commodity_code": "rebar",
                "target_start_date": "2020-01-06",
            },
        )
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "forecast_conflict"


def test_api_can_select_timesfm_for_one_forecast_run(test_settings) -> None:
    with TestClient(create_app(test_settings)) as client:
        created = client.post(
            "/api/v1/forecast-runs",
            json={
                "contract": "rb2609",
                "commodity_code": "rebar",
                "target_start_date": "2020-01-06",
                "forecast_provider": "timesfm",
            },
        )

    assert created.status_code == 202
    assert created.json()["forecast_provider"] == "timesfm"


def test_api_returns_timesfm_result_with_calibration_metadata(database, test_settings, tmp_path) -> None:
    settings = test_settings.model_copy(update={"forecast_output_dir": tmp_path / "outputs"})
    job = ForecastJobService(database, settings).enqueue(
        contract="rb2609",
        commodity_code="rebar",
        target_start_date="2020-01-06",
        calibrate=True,
        forecast_provider="timesfm",
    )
    paths = artifact_paths(settings, job)
    paths["forecast_result"].parent.mkdir(parents=True, exist_ok=True)
    paths["forecast_result"].write_text(json.dumps(_timesfm_forecast_payload()), encoding="utf-8")
    # This creates the same calibration shape as a completed TimesFM run,
    # including provider_id and model_version in the nested forecast object.
    paths["calibration"].write_text(
        json.dumps(
            {
                "meta": {},
                "forecast": {
                    "instrument": "rb2609",
                    "provider_id": "timesfm",
                    "model_version": "3.0",
                    "commodity_code": "rebar",
                    "commodity_label": "螺纹钢",
                    "origin_timestamp": "2026-08-25T10:00:00+08:00",
                    "forecast_origin": "2026-08-25T10:00:00+08:00",
                    "origin_trading_day": "2026-08-25",
                    "origin_close": 100.0,
                    "target_days": ["2026-08-26", "2026-08-27", "2026-08-28"],
                    "target_close_at": [
                        "2026-08-26T15:00:00+08:00",
                        "2026-08-27T15:00:00+08:00",
                        "2026-08-28T15:00:00+08:00",
                    ],
                },
                "view": "range",
                "confidence": 0.0,
                "commentary": "",
                "days": [
                    {
                        "day": day,
                        "target_close_at": f"2026-08-{25 + day}T15:00:00+08:00",
                        "original": {"up_probability": 0.5, "predicted_return": 0.0},
                        "calibrated": {"up_probability": 0.5, "predicted_return": 0.0},
                        "applied_shift": {"prob": 0.0, "return": 0.0},
                        "agreement": "agree",
                        "direction_flipped": False,
                    }
                    for day in (1, 2, 3)
                ],
                "sources": [],
            }
        ),
        encoding="utf-8",
    )
    database.commit()

    with TestClient(create_app(settings)) as client:
        response = client.get(f"/api/v1/forecast-runs/{job.id}/result")

    assert response.status_code == 200
    assert response.json()["calibration"]["forecast"]["provider_id"] == "timesfm"


def test_api_rejects_mismatched_or_unknown_forecast_selection(test_settings) -> None:
    app = create_app(test_settings)
    with TestClient(app) as client:
        mismatch = client.post(
            "/api/v1/forecast-runs",
            json={
                "contract": "i2701",
                "commodity_code": "rebar",
                "target_start_date": "2020-01-06",
            },
        )
        unknown = client.post(
            "/api/v1/forecast-runs",
            json={
                "contract": "rb2701",
                "commodity_code": "missing",
                "target_start_date": "2020-01-06",
            },
        )

    assert mismatch.status_code == 422
    assert mismatch.json()["error"]["code"] == "invalid_forecast_selection"
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "commodity_not_found"


def test_forecast_target_days_accepts_historical_replay_and_limits_future_window() -> None:
    assert forecast_target_days("2020-01-06", today=date(2026, 8, 26)) == (
        "2020-01-06",
        "2020-01-07",
        "2020-01-08",
    )
    assert forecast_target_days("2026-08-27", today=date(2026, 8, 26)) == (
        "2026-08-27",
        "2026-08-28",
        "2026-08-31",
    )
    assert forecast_target_days("2026-08-31", today=date(2026, 8, 26)) == (
        "2026-08-31",
        "2026-09-01",
        "2026-09-02",
    )
    with pytest.raises(ForecastSelectionError, match="third trading day"):
        forecast_target_days("2026-09-01", today=date(2026, 8, 26))
    with pytest.raises(ForecastSelectionError, match="weekday"):
        forecast_target_days("2026-08-29", today=date(2026, 8, 26))


def test_forecast_kline_window_keeps_500_context_bars_and_21_bar_horizon() -> None:
    assert forecast_kline_request_window(
        ["2020-01-06", "2020-01-07", "2020-01-08"],
        context_bars=500,
        today=date(2026, 8, 26),
    ) == (521, 20200108, 150000)
    assert forecast_kline_request_window(
        ["2026-08-27", "2026-08-28", "2026-08-31"],
        context_bars=500,
        today=date(2026, 8, 26),
    ) == (521, 0, 0)


def test_kline_cycle_defaults_to_intraday_hourly_provider_data() -> None:
    assert Settings.model_fields["kline_cycle_type"].default == 2


def test_fetch_kline_by_count_writes_live_provider_payload_to_v2_cache(test_settings, tmp_path, monkeypatch) -> None:
    seen: dict[str, object] = {}

    class FakeKlineClient:
        def __init__(self, *_args, **_kwargs) -> None:  # type: ignore[no-untyped-def]
            pass

        def __enter__(self):  # type: ignore[no-untyped-def]
            return self

        def __exit__(self, *_args) -> None:  # type: ignore[no-untyped-def]
            return None

        def request_history_by_count(self, request_id, instrument_id, **kwargs):  # type: ignore[no-untyped-def]
            seen.update({"request_id": request_id, "instrument_id": instrument_id, **kwargs})
            return {"Ins": "rb2701", "data": [{"T": "14:00:00", "C": 3200}]}

    monkeypatch.setattr("zixun_v2.forecast.KlineClient", FakeKlineClient)
    settings = test_settings.model_copy(
        update={
            "kline_host": "127.0.0.1",
            "kline_cache_dir": tmp_path / "kline-cache",
            "kline_dir": tmp_path / "legacy",
            "kline_cycle_type": 2,
        }
    )

    fetched = fetch_kline_by_count(
        settings,
        contract="rb2701",
        query_bars=527,
        end_date=20200108,
        end_time=150000,
    )

    assert seen["instrument_id"] == "rb2701"
    assert seen["query_count"] == 527
    assert seen["cycle_type"] == 2
    assert seen["end_date"] == 20200108
    assert seen["end_time"] == 150000
    assert fetched.source == "provider"
    assert fetched.cache_path == tmp_path / "kline-cache" / "kline_rb2701_20200108.json"
    assert fetched.bars == 1
    assert fetched.cache_path is not None
    assert json.loads(fetched.cache_path.read_text(encoding="utf-8"))["Ins"] == "rb2701"


def test_fetch_kline_does_not_read_external_legacy_data(test_settings, tmp_path) -> None:
    cache_dir = tmp_path / "kline-cache"
    legacy_dir = tmp_path / "legacy"
    settings = test_settings.model_copy(
        update={"kline_cache_dir": cache_dir, "kline_dir": legacy_dir, "kline_host": None}
    )
    _write_kline(cache_dir / "kline_rb2701.json", contract="rb2701")

    cached = fetch_kline_by_count(settings, contract="rb2701")
    assert cached.source == "v2_cache"
    assert cached.stats()["kline_provider_error"] == "K-line provider is not configured"
    assert cached.stats()["kline_fallback_file"] == "kline_rb2701.json"

    (cache_dir / "kline_rb2701.json").unlink()
    _write_kline(legacy_dir / "kline_rb2701.json", contract="rb2701")
    with pytest.raises(ForecastExecutionError, match="no v2 cache is available"):
        fetch_kline_by_count(settings, contract="rb2701")


def test_fetch_kline_window_caps_cached_history_at_selected_target_endpoint(test_settings, tmp_path) -> None:
    cache_dir = tmp_path / "kline-cache"
    cache_path = cache_dir / "kline_rb2701.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "Ins": "rb2701",
                "data": [
                    {"TeD": "20200107", "T": "14:00:00", "C": 3200},
                    {"TeD": "20200108", "T": "14:00:00", "C": 3210},
                    {"TeD": "20200109", "T": "14:00:00", "C": 3220},
                ],
            }
        ),
        encoding="utf-8",
    )
    settings = test_settings.model_copy(update={"kline_cache_dir": cache_dir, "kline_dir": tmp_path / "legacy"})

    fetched = fetch_kline_by_count(
        settings,
        contract="rb2701",
        query_bars=2,
        end_date=20200108,
        end_time=150000,
    )

    assert fetched.source == "v2_cache"
    assert [record["TeD"] for record in fetched.payload["data"]] == ["20200107", "20200108"]
    assert fetched.cache_path == cache_dir / "kline_rb2701_20200108.json"


def test_fetch_kline_skips_a_cache_with_the_wrong_cycle_type(test_settings, tmp_path) -> None:
    cache_dir = tmp_path / "kline-cache"
    cache_path = cache_dir / "kline_cu2610.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps({"Ins": "cu2610", "Ty": 3, "data": [{"T": "14:00:00", "C": 3200}]}),
        encoding="utf-8",
    )
    settings = test_settings.model_copy(
        update={
            "kline_cache_dir": cache_dir,
            "kline_dir": tmp_path / "legacy",
            "kline_host": None,
            "kline_cycle_type": 2,
        }
    )

    with pytest.raises(ForecastExecutionError, match="no v2 cache is available"):
        fetch_kline_by_count(settings, contract="cu2610")


def test_worker_claims_forecast_without_routing_it_through_ingestion(
    database, test_settings, tmp_path, monkeypatch
) -> None:
    settings = test_settings.model_copy(update={"forecast_output_dir": tmp_path / "outputs"})
    job = ForecastJobService(database, settings).enqueue(
        contract="rb2609",
        commodity_code="rebar",
        target_start_date="2020-01-06",
        calibrate=False,
    )
    database.commit()

    def fake_fetch(_settings, *, contract, query_bars=None, end_date=0, end_time=0):  # type: ignore[no-untyped-def]
        return FetchedKline(
            contract=contract,
            payload={"Ins": contract, "data": [{"T": "14:00:00", "C": 3200}]},
            bars=512,
            requested_bars=query_bars or 500,
            cycle_type=3,
            source="provider",
        )

    def fake_prediction(run_settings, run_job, kline_payload):  # type: ignore[no-untyped-def]
        assert kline_payload["Ins"] == "rb2609"
        paths = artifact_paths(run_settings, run_job)
        _write_forecast(paths["forecast_result"])
        return PredictionExecution(
            forecast_path=paths["forecast_result"],
            plot_path=None,
            paths_csv=None,
            metrics_path=None,
            command=("fake",),
            log_tail="ok",
        )

    monkeypatch.setattr("zixun_v2.forecast.fetch_kline_by_count", fake_fetch)
    monkeypatch.setattr("zixun_v2.forecast.run_prediction", fake_prediction)
    assert Worker(settings).run_once() is True

    database.expire_all()
    refreshed = database.scalar(select(Job).where(Job.id == job.id))
    assert refreshed is not None
    assert refreshed.kind == "forecast"
    assert refreshed.status == "succeeded"
    assert refreshed.stats["forecast_result"] == "forecast_result.json"


def test_worker_fetches_cached_or_live_kline_before_running_prediction(
    database, test_settings, tmp_path, monkeypatch
) -> None:
    settings = test_settings.model_copy(update={"forecast_output_dir": tmp_path / "outputs"})
    job = ForecastJobService(database, settings).enqueue(
        contract="rb2701",
        commodity_code="rebar",
        target_start_date="2020-01-06",
        calibrate=False,
    )
    database.commit()
    fetch_calls: list[tuple[str, int | None, int, int]] = []
    prediction_inputs: list[dict[str, object]] = []

    def fake_fetch(_settings, *, contract, query_bars=None, end_date=0, end_time=0):  # type: ignore[no-untyped-def]
        fetch_calls.append((contract, query_bars, end_date, end_time))
        return FetchedKline(
            contract=contract,
            payload={"Ins": contract, "data": [{"T": "14:00:00", "C": 3200}]},
            bars=512,
            requested_bars=query_bars or 500,
            cycle_type=3,
            source="v2_cache",
        )

    def fake_prediction(run_settings, run_job, kline_payload):  # type: ignore[no-untyped-def]
        prediction_inputs.append(dict(kline_payload))
        paths = artifact_paths(run_settings, run_job)
        _write_forecast(paths["forecast_result"])
        return PredictionExecution(
            forecast_path=paths["forecast_result"],
            plot_path=None,
            paths_csv=None,
            metrics_path=None,
            command=("fake",),
            log_tail="ok",
        )

    monkeypatch.setattr("zixun_v2.forecast.fetch_kline_by_count", fake_fetch)
    monkeypatch.setattr("zixun_v2.forecast.run_prediction", fake_prediction)
    assert Worker(settings).run_once() is True

    database.expire_all()
    refreshed = database.get(Job, job.id)
    assert refreshed is not None
    assert refreshed.status == "succeeded"
    assert fetch_calls == [("rb2701", 521, 20200108, 150000)]
    assert prediction_inputs == [{"Ins": "rb2701", "data": [{"T": "14:00:00", "C": 3200}]}]
    assert refreshed.stats["kline_bars"] == 512
    codes = [event.code for event in refreshed.events]
    assert {
        "forecast_queued",
        "kline_fetch_started",
        "kline_fetch_succeeded",
        "prediction_started",
        "prediction_succeeded",
    } <= set(codes)
    assert codes.index("kline_fetch_started") < codes.index("kline_fetch_succeeded") < codes.index("prediction_started")
