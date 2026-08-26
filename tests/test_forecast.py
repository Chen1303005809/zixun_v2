from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from zixun_v2.api.app import create_app
from zixun_v2.calibration import (
    CalibrationConfig,
    apply_calibration,
    calibrate_forecast,
    load_forecast,
    retrieve_articles,
)
from zixun_v2.forecast import ForecastJobService, PredictionExecution, artifact_paths
from zixun_v2.jobs import Worker
from zixun_v2.models import Article, ArticleCommodity, Commodity, Job


def _forecast_payload() -> dict:
    return {
        "kronos": {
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
            "day_end_indices": [0, 1, 2],
            "predicted_path": [
                [100.0, 101.0, 99.0, 101.0, 1.0, 1.0],
                [101.0, 102.0, 100.0, 102.0, 1.0, 1.0],
                [102.0, 104.0, 101.0, 103.0, 1.0, 1.0],
            ],
            "day1_up_probability": 0.60,
            "day2_up_probability": 0.55,
            "day3_up_probability": 0.52,
        }
    }


def _write_forecast(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_forecast_payload()), encoding="utf-8")
    return path


def _write_kline(path: Path, contract: str = "rb2609") -> None:
    path.write_text(json.dumps({"Ins": contract, "data": [{"T": "09:00:00"}]}), encoding="utf-8")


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


def test_api_enqueues_a_forecast_job_for_a_known_contract(test_settings, tmp_path) -> None:
    _write_kline(tmp_path / "kline_rb2609.json")
    settings = test_settings.model_copy(update={"kline_dir": tmp_path})
    app = create_app(settings)
    with TestClient(app) as client:
        contracts = client.get("/api/v1/forecast-contracts")
        assert contracts.status_code == 200
        assert contracts.json() == [
            {"contract": "rb2609", "commodity_code": "rebar", "commodity_name": "螺纹钢", "bars": 1}
        ]
        created = client.post("/api/v1/forecast-runs", json={"contract": "rb2609"})
        assert created.status_code == 202
        assert created.json()["kind"] == "forecast"
        assert created.json()["contract"] == "rb2609"
        source_id = client.get("/api/v1/sources").json()[0]["id"]
        crawl = client.post("/api/v1/crawl-runs", json={"source_id": source_id, "mode": "latest"})
        assert crawl.status_code == 202
        conflict = client.post("/api/v1/forecast-runs", json={"contract": "rb2609"})
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "forecast_conflict"


def test_worker_claims_forecast_without_routing_it_through_ingestion(
    database, test_settings, tmp_path, monkeypatch
) -> None:
    _write_kline(tmp_path / "kline_rb2609.json")
    settings = test_settings.model_copy(update={"kline_dir": tmp_path, "forecast_output_dir": tmp_path / "outputs"})
    job = ForecastJobService(database, settings).enqueue(contract="rb2609", calibrate=False)
    database.commit()

    def fake_prediction(run_settings, run_job):  # type: ignore[no-untyped-def]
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

    monkeypatch.setattr("zixun_v2.forecast.run_prediction", fake_prediction)
    assert Worker(settings).run_once() is True

    database.expire_all()
    refreshed = database.scalar(select(Job).where(Job.id == job.id))
    assert refreshed is not None
    assert refreshed.kind == "forecast"
    assert refreshed.status == "succeeded"
    assert refreshed.stats["forecast_result"] == "forecast_result.json"
