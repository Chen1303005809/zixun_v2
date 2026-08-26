from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import func, select

from zixun_v2.adapters import AdapterRegistry
from zixun_v2.adapters.base import CollectedRecord, CollectionResult
from zixun_v2.catalog import Catalog
from zixun_v2.config import load_config
from zixun_v2.ingestion import IngestionEngine
from zixun_v2.models import Article, RawSnapshot, Source
from zixun_v2.raw import RawStore


def _record(body: str, *, url: str = "https://example.test/a/1.html") -> dict:
    return {
        "canonical_url": url,
        "title": "全国螺纹钢库存测试全文",
        "body_text": body,
        "published_at": "2020-01-01 10:00",
    }


class _NoMatchingListingAdapter:
    def collect(self, _request) -> CollectionResult:  # type: ignore[no-untyped-def]
        return CollectionResult(
            next_checkpoint={"last_collected_at": "2026-08-25T00:00:00+00:00"},
            stats={"listing_pages": 1, "listing_items": 80, "listing_prefiltered": 80, "records": 0},
        )


class _BodyMatchedComprehensiveAdapter:
    def collect(self, _request) -> CollectionResult:  # type: ignore[no-untyped-def]
        return CollectionResult(
            records=[
                CollectedRecord(
                    identity_key="body-rebar",
                    canonical_url="https://example.test/a/body-rebar",
                    title="黑色板块消息汇总",
                    body_text="螺纹钢\n供需边际改善，现货成交回升。",
                ),
                CollectedRecord(
                    identity_key="body-macro",
                    canonical_url="https://example.test/a/body-macro",
                    title="科技板块消息汇总",
                    body_text="芯片和软件公司公布新的产品计划。",
                ),
            ],
            next_checkpoint={"last_collected_at": "2026-08-25T00:00:00+00:00"},
            stats={"listing_pages": 1, "listing_items": 2, "detail_pages": 2, "records": 2},
        )


def test_backfill_keeps_first_seen_time_and_snapshots(database, fixture_bundle, test_settings) -> None:
    adapters = AdapterRegistry(test_settings)
    first_seen = datetime(2026, 8, 25, 2, tzinfo=UTC)
    source = fixture_bundle.sources[0]
    source_row = database.get(Source, source.id)
    assert source_row is not None
    engine = IngestionEngine(database, fixture_bundle, adapters, RawStore(test_settings))
    try:
        outcome = engine.ingest(
            source_row,
            source,
            mode="backfill",
            pages=1,
            first_seen_at=first_seen,
            options={"records": [{**_record("首次正文"), "source_sections": ["钢铁"]}]},
        )
        database.commit()
        assert outcome.stats["created"] == 1
        article = database.scalar(select(Article))
        assert article is not None
        assert article.available_at == first_seen
        assert article.first_seen_at == first_seen
        assert article.ingest_mode == "backfill"
        assert article.source_sections == ["钢铁"]
        assert database.scalar(select(func.count()).select_from(RawSnapshot)) == 1

        later_seen = datetime(2026, 8, 26, 2, tzinfo=UTC)
        updated = engine.ingest(
            source_row,
            source,
            mode="latest",
            pages=1,
            first_seen_at=later_seen,
            options={"records": [_record("修订后的正文")]},
        )
        database.commit()
        assert updated.stats["updated"] == 1
        article = database.scalar(select(Article))
        assert article is not None
        assert article.available_at == first_seen
        assert article.first_seen_at == first_seen
        assert article.body_text == "修订后的正文"
        assert database.scalar(select(func.count()).select_from(RawSnapshot)) == 2
        assert Catalog(database).list_articles(keyword="测试全文").total == 1
    finally:
        adapters.close()


def test_cross_source_exact_duplicate_is_grouped(database, fixture_bundle, test_settings) -> None:
    from zixun_v2.config import ConfigBundle, SourceConfig
    from zixun_v2.config_sync import sync_config

    second = SourceConfig(
        id="fixture_news_two",
        adapter="fixture",
        profile="test",
        entry_url="https://example.test/second",
        default_commodities=["rebar"],
        report_type="event",
        max_pages=1,
    )
    bundle = ConfigBundle(
        commodities=fixture_bundle.commodities,
        sources=(fixture_bundle.sources[0], second),
        filters=fixture_bundle.filters,
        config_hash="two-fixtures",
    )
    sync_config(database, bundle)
    database.commit()
    adapters = AdapterRegistry(test_settings)
    try:
        engine = IngestionEngine(database, bundle, adapters, RawStore(test_settings))
        now = datetime(2026, 8, 25, tzinfo=UTC)
        for source in bundle.sources:
            source_row = database.get(Source, source.id)
            assert source_row is not None
            engine.ingest(
                source_row,
                source,
                mode="latest",
                pages=1,
                first_seen_at=now,
                options={"records": [_record("相同正文", url=f"https://example.test/{source.id}.html")]},
            )
            database.commit()
        articles = database.scalars(select(Article).order_by(Article.id)).all()
        assert len(articles) == 2
        assert articles[0].duplicate_of_id is None
        assert articles[1].duplicate_of_id == articles[0].id
    finally:
        adapters.close()


def test_listing_with_no_matching_articles_is_a_successful_empty_scan(database, fixture_bundle, test_settings) -> None:
    adapters = AdapterRegistry(test_settings)
    adapters._adapters["fixture"] = _NoMatchingListingAdapter()  # type: ignore[assignment]
    source = fixture_bundle.sources[0]
    source_row = database.get(Source, source.id)
    assert source_row is not None
    try:
        outcome = IngestionEngine(database, fixture_bundle, adapters, RawStore(test_settings)).ingest(
            source_row,
            source,
            mode="latest",
            pages=1,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
        )

        assert outcome.stats["listing_prefiltered"] == 80
        assert outcome.stats["created"] == 0
    finally:
        adapters.close()


def test_required_commodity_match_uses_detail_body_and_discards_unrelated_articles(
    database, fixture_bundle, test_settings
) -> None:
    adapters = AdapterRegistry(test_settings)
    adapters._adapters["fixture"] = _BodyMatchedComprehensiveAdapter()  # type: ignore[assignment]
    source = fixture_bundle.sources[0].model_copy(
        update={"commodity_tagging": "keyword", "require_commodity_match": True}
    )
    source_row = database.get(Source, source.id)
    assert source_row is not None
    try:
        outcome = IngestionEngine(database, fixture_bundle, adapters, RawStore(test_settings)).ingest(
            source_row,
            source,
            mode="latest",
            pages=1,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
        )

        assert outcome.stats["collected"] == 2
        assert outcome.stats["accepted"] == 1
        assert outcome.stats["filtered"] == 1
        assert outcome.stats["filtered_no_commodity_match"] == 1
        article = database.scalar(select(Article).where(Article.identity_key == "body-rebar"))
        assert article is not None
        assert [tag.commodity_code for tag in article.commodities] == ["rebar"]
        assert database.scalar(select(Article).where(Article.identity_key == "body-macro")) is None
    finally:
        adapters.close()


def test_comprehensive_listing_defers_commodity_matching_until_detail_content(database, test_settings) -> None:
    bundle = load_config(test_settings)
    source = bundle.source_by_id("eastmoney_futures_comprehensive")
    adapters = AdapterRegistry(test_settings)
    try:
        engine = IngestionEngine(database, bundle, adapters, RawStore(test_settings))
        keywords = engine._listing_title_include_keywords(source)

        assert keywords is None
        assert source.commodity_tagging == "keyword"
        assert source.require_commodity_match is True
    finally:
        adapters.close()
