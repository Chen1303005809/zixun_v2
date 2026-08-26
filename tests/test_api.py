from __future__ import annotations

from fastapi.testclient import TestClient

from zixun_v2.api.app import create_app


def test_api_source_job_and_schedule_contract(test_settings) -> None:
    app = create_app(test_settings)
    with TestClient(app) as client:
        assert client.get("/api/v1/health").json() == {"status": "ok"}
        commodities = client.get("/api/v1/commodities")
        assert commodities.status_code == 200
        assert len(commodities.json()) == 88
        sources = client.get("/api/v1/sources").json()
        source_id = sources[0]["id"]
        source_names = {item["id"]: item["name"] for item in sources}
        assert source_names["eastmoney_futures_commodities"] == "东方财富·期货商品资讯"

        job = client.post("/api/v1/crawl-runs", json={"source_id": source_id, "mode": "latest"})
        assert job.status_code == 202
        job_id = job.json()["id"]
        conflict = client.post("/api/v1/crawl-runs", json={"source_id": source_id, "mode": "latest"})
        assert conflict.status_code == 409
        assert conflict.json()["error"]["code"] == "job_conflict"
        assert client.get(f"/api/v1/jobs/{job_id}").status_code == 200
        assert client.get(f"/api/v1/jobs/{job_id}/events").json()[0]["code"] == "queued"

        disabled = client.patch(f"/api/v1/sources/{source_id}", json={"enabled": False})
        assert disabled.status_code == 200
        assert disabled.json()["enabled"] is False

        created = client.post(
            "/api/v1/schedules",
            json={
                "name": "daily",
                "source_id": None,
                "cron_expression": "0 8 * * *",
                "enabled": False,
            },
        )
        assert created.status_code == 201
        schedule_id = created.json()["id"]
        assert client.patch(f"/api/v1/schedules/{schedule_id}", json={"enabled": True}).status_code == 200
        assert client.delete(f"/api/v1/schedules/{schedule_id}").status_code == 204

        invalid = client.post("/api/v1/crawl-runs", json={"mode": "backfill", "pages": 21})
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "validation_error"


def test_api_exposes_frontend_facets_filters_and_schedule_summary(test_settings) -> None:
    app = create_app(test_settings)
    with TestClient(app) as client:
        overview = client.get("/api/v1/overview")
        assert overview.status_code == 200
        assert overview.json()["enabled_source_count"] >= 0
        assert "task_status_counts" in overview.json()

        facets = client.get("/api/v1/articles/facets")
        assert facets.status_code == 200
        assert set(facets.json()) == {"content_types", "event_types"}
        filtered_articles = client.get(
            "/api/v1/articles",
            params={"event_type": "inventory", "price_echo": "true", "page": 1, "page_size": 10},
        )
        assert filtered_articles.status_code == 200
        assert filtered_articles.json()["page_size"] == 10

        source_id = client.get("/api/v1/sources").json()[0]["id"]
        job = client.post("/api/v1/crawl-runs", json={"source_id": source_id, "mode": "latest"})
        assert job.status_code == 202
        jobs = client.get(
            "/api/v1/jobs",
            params={"kind": "crawl", "status": "queued", "source_id": source_id},
        )
        assert jobs.status_code == 200
        assert all(item["source_id"] == source_id for item in jobs.json()["items"])

        schedule = client.post(
            "/api/v1/schedules",
            json={"name": "derived", "cron_expression": "0 8 * * *", "enabled": True},
        )
        assert schedule.status_code == 201
        assert schedule.json()["next_run_at"]
        assert schedule.json()["recent_run"] is None


def test_api_keeps_root_503_when_frontend_build_is_missing(test_settings, tmp_path) -> None:
    settings = test_settings.model_copy(update={"frontend_dist_dir": tmp_path / "missing-dist"})
    app = create_app(settings)
    with TestClient(app) as client:
        root = client.get("/")
        assert root.status_code == 503
        assert root.json()["error"]["code"] == "frontend_not_built"
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/docs").status_code == 200
