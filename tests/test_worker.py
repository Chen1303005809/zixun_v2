from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from zixun_v2.adapters.base import CollectionResult
from zixun_v2.config import load_config
from zixun_v2.config_sync import sync_config
from zixun_v2.db import create_schema, get_session_factory
from zixun_v2.jobs import JobService, Worker
from zixun_v2.models import Article, Job, JobEvent
from zixun_v2.settings import Settings


def _fixture_settings(tmp_path: Path) -> Settings:
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    repository_config = Path(__file__).resolve().parents[1] / "config"
    shutil.copy(repository_config / "commodities.yaml", config_dir / "commodities.yaml")
    shutil.copy(repository_config / "filters.yaml", config_dir / "filters.yaml")
    (config_dir / "sources.yaml").write_text(
        """
sources:
  - id: fixture_news
    adapter: fixture
    profile: test
    entry_url: https://example.test/list
    default_commodities: [rebar]
    report_type: event
    max_pages: 1
    empty_ok: false
""".lstrip(),
        encoding="utf-8",
    )
    return Settings(
        database_url=f"sqlite:///{tmp_path / 'worker.db'}",
        data_dir=tmp_path / "data",
        config_dir=config_dir,
    )


def test_worker_processes_fixture_job_and_records_progress(tmp_path: Path) -> None:
    settings = _fixture_settings(tmp_path)
    create_schema(settings)
    factory = get_session_factory(settings.resolved_database_url())
    session = factory()
    try:
        sync_config(session, load_config(settings))
        job = JobService(session).enqueue(
            source_id="fixture_news",
            mode="latest",
            pages=1,
            payload={
                "records": [
                    {
                        "canonical_url": "https://example.test/a/worker.html",
                        "title": "全国螺纹钢库存",
                        "body_text": "测试 Worker 的完整采集链路",
                        "published_at": datetime(2026, 8, 25, tzinfo=UTC).isoformat(),
                    }
                ]
            },
        )
        job_id = job.id
        session.commit()
    finally:
        session.close()

    assert Worker(settings).run_once() is True

    session = factory()
    try:
        completed = session.get(Job, job_id)
        assert completed is not None
        assert completed.status == "succeeded"
        assert completed.stats["created"] == 1
        article = session.scalar(select(Article))
        assert article is not None
        assert article.title == "全国螺纹钢库存"
    finally:
        session.close()


def test_worker_includes_failed_page_urls_in_task_error_and_event(tmp_path: Path, monkeypatch) -> None:
    settings = _fixture_settings(tmp_path)
    create_schema(settings)
    factory = get_session_factory(settings.resolved_database_url())
    session = factory()
    try:
        sync_config(session, load_config(settings))
        job = JobService(session).enqueue(
            source_id="fixture_news",
            mode="latest",
            pages=1,
        )
        job_id = job.id
        session.commit()
    finally:
        session.close()

    failed_url = "https://example.test/a/restricted.html"

    class FailingAdapter:
        def collect(self, _request) -> CollectionResult:  # type: ignore[no-untyped-def]
            return CollectionResult(
                stats={"listing_pages": 1, "restricted_count": 1},
                warnings=[f"restricted:{failed_url}"],
                failed_urls=[failed_url],
            )

    class FailingRegistry:
        names = {"fixture"}

        def __init__(self, _settings) -> None:  # type: ignore[no-untyped-def]
            self.adapter = FailingAdapter()

        def get(self, _name: str) -> FailingAdapter:
            return self.adapter

        def close(self) -> None:
            return None

    monkeypatch.setattr("zixun_v2.jobs.AdapterRegistry", FailingRegistry)
    assert Worker(settings).run_once() is True

    session = factory()
    try:
        completed = session.get(Job, job_id)
        assert completed is not None
        assert completed.status == "failed"
        assert failed_url in (completed.error_message or "")
        event = session.scalar(
            select(JobEvent).where(JobEvent.job_id == job_id, JobEvent.code == "restricted")
        )
        assert event is not None
        assert event.details == {"urls": [failed_url]}
    finally:
        session.close()
