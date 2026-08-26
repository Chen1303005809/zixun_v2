from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from zixun_v2.adapters import AdapterRegistry
from zixun_v2.adapters.base import CollectedRecord, CollectionResult, CollectRequest
from zixun_v2.classification import CommodityClassifier, CommodityTag
from zixun_v2.config import ConfigBundle, SourceConfig
from zixun_v2.filtering import ContentFilter
from zixun_v2.models import Article, ArticleCommodity, RawSnapshot, Source
from zixun_v2.normalization import (
    available_at,
    canonicalise_url,
    content_digest,
    derive_event_type,
    is_price_echo,
    normalise_text,
)
from zixun_v2.raw import RawStore


class IngestionError(RuntimeError):
    code = "ingestion_error"

    def __init__(self, message: str, *, failed_urls: list[str] | tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.failed_urls = tuple(dict.fromkeys(url for url in failed_urls if url))


class ParseEmptyError(IngestionError):
    code = "parse_empty"


class RestrictedContentError(IngestionError):
    code = "restricted"


class NetworkError(IngestionError):
    code = "network_error"


class BrowserRenderRequiredError(IngestionError):
    code = "browser_render_required"


@dataclass
class IngestionOutcome:
    source_id: str
    stats: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    failed_urls: list[str] = field(default_factory=list)
    checkpoint: dict[str, Any] | None = None


def _collection_failed_urls(collection: CollectionResult) -> list[str]:
    candidates = [*collection.failed_urls]
    collected_identities = {record.identity_key for record in collection.records if record.identity_key}
    candidates.extend(
        payload.request_url
        for payload in collection.snapshots
        if (payload.parse_status == "restricted" or (payload.http_status is not None and payload.http_status >= 400))
        and (not payload.identity_key or payload.identity_key not in collected_identities)
    )
    return list(dict.fromkeys(url for url in candidates if url))


class IngestionEngine:
    """Owns the complete source-to-database ingestion transaction."""

    parser_version = "2026-08-26.1"

    def __init__(
        self,
        session: Session,
        bundle: ConfigBundle,
        adapters: AdapterRegistry,
        raw_store: RawStore | None = None,
    ) -> None:
        self.session = session
        self.bundle = bundle
        self.adapters = adapters
        self.raw_store = raw_store or RawStore()
        self.filter = ContentFilter(bundle.filters)
        self.classifier = CommodityClassifier.from_bundle(bundle)

    def ingest(
        self,
        source_row: Source,
        source: SourceConfig,
        *,
        mode: str,
        pages: int,
        first_seen_at,
        options: dict[str, Any] | None = None,
    ) -> IngestionOutcome:
        request = CollectRequest(
            source=source,
            mode=mode,
            pages=pages,
            checkpoint=source_row.checkpoint,
            first_seen_at=first_seen_at,
            config_hash=source_row.config_hash,
            options=options or {},
            listing_title_include_keywords=self._listing_title_include_keywords(source),
        )
        collection = self.adapters.get(source.adapter).collect(request)
        stats = {
            "collected": len(collection.records),
            "accepted": 0,
            "filtered": 0,
            "created": 0,
            "updated": 0,
            "duplicates": 0,
            "snapshots": 0,
            **collection.stats,
        }

        snapshot_by_identity: dict[str, RawSnapshot] = {}
        for payload in collection.snapshots:
            snapshot = self.raw_store.save(
                self.session,
                payload,
                source_id=source.id,
                seen_at=first_seen_at,
            )
            stats["snapshots"] += 1
            if payload.identity_key:
                snapshot_by_identity[payload.identity_key] = snapshot
        self.session.flush()
        failed_urls = _collection_failed_urls(collection)

        if not collection.records and not source.empty_ok:
            no_matching_articles = (
                collection.stats.get("listing_items", 0) > 0
                and collection.stats.get("listing_prefiltered", 0) >= collection.stats["listing_items"]
            )
            if collection.stats.get("restricted_count", 0):
                raise RestrictedContentError(
                    f"source {source.id} only returned restricted content",
                    failed_urls=failed_urls,
                )
            if collection.stats.get("browser_render_required", 0):
                raise BrowserRenderRequiredError(
                    f"source {source.id} needs the optional Playwright transport",
                    failed_urls=failed_urls,
                )
            if collection.stats.get("listing_pages", 0) == 0 and collection.warnings:
                raise NetworkError(
                    f"source {source.id} could not fetch a listing page",
                    failed_urls=failed_urls,
                )
            if no_matching_articles:
                stats["no_matching_articles"] = 1
                source_row.checkpoint = collection.next_checkpoint
                return IngestionOutcome(
                    source_id=source.id,
                    stats=stats,
                    warnings=[*collection.warnings, "no_matching_articles"],
                    failed_urls=failed_urls,
                    checkpoint=collection.next_checkpoint,
                )
            raise ParseEmptyError(
                f"source {source.id} listed no parseable articles",
                failed_urls=failed_urls,
            )

        for record in collection.records:
            decision = self.filter.evaluate(record, source)
            if not decision.accepted:
                stats["filtered"] += 1
                continue
            tags = self.classifier.classify(record, source)
            if source.require_commodity_match and not tags:
                stats["filtered"] += 1
                stats["filtered_no_commodity_match"] = stats.get("filtered_no_commodity_match", 0) + 1
                continue
            stats["accepted"] += 1
            created, duplicate = self._upsert_article(source, record, first_seen_at, mode, tags=tags)
            stats["created" if created else "updated"] += 1
            if duplicate:
                stats["duplicates"] += 1
            snapshot = snapshot_by_identity.get(record.identity_key)
            if snapshot is not None and snapshot.article_id is None:
                snapshot.article_id = self._article_id_for(source.id, record.identity_key)

        source_row.checkpoint = collection.next_checkpoint
        return IngestionOutcome(
            source_id=source.id,
            stats=stats,
            warnings=collection.warnings,
            failed_urls=failed_urls,
            checkpoint=collection.next_checkpoint,
        )

    def _listing_title_include_keywords(self, source: SourceConfig) -> tuple[str, ...] | None:
        """Expand a broad source's listing filter from its configured commodity scope."""

        if not source.listing_include_commodity_aliases:
            return None
        aliases = [
            alias
            for commodity in self.bundle.commodities
            if commodity.code in source.default_commodities
            for alias in commodity.aliases
        ]
        return tuple(dict.fromkeys([*source.title_include_keywords, *aliases]))

    def _article_id_for(self, source_id: str, identity_key: str) -> int:
        article_id = self.session.scalar(
            select(Article.id).where(
                Article.source_id == source_id,
                Article.identity_key == identity_key,
            )
        )
        if article_id is None:
            raise RuntimeError("article was not persisted")
        return article_id

    def _upsert_article(
        self,
        source: SourceConfig,
        record: CollectedRecord,
        first_seen_at,
        mode: str,
        *,
        tags: list[CommodityTag],
    ) -> tuple[bool, bool]:
        identity_key = normalise_text(record.identity_key) or canonicalise_url(record.canonical_url)
        canonical_url = canonicalise_url(record.canonical_url)
        title = normalise_text(record.title)
        body_text = normalise_text(record.body_text)
        summary = normalise_text(record.summary or "") or None
        digest = content_digest(title, body_text, summary)
        article = self.session.scalar(
            select(Article).where(
                Article.source_id == source.id,
                Article.identity_key == identity_key,
            )
        )
        created = article is None
        if article is None:
            same_content = self.session.scalar(
                select(Article).where(Article.content_hash == digest).order_by(Article.id).limit(1)
            )
            duplicate_of_id = None
            if same_content is not None and same_content.source_id != source.id:
                duplicate_of_id = same_content.duplicate_of_id or same_content.id
            article = Article(
                source_id=source.id,
                identity_key=identity_key,
                canonical_url=canonical_url,
                title=title,
                body_text=body_text,
                summary=summary,
                published_at=record.published_at,
                first_seen_at=first_seen_at,
                available_at=available_at(record.published_at, first_seen_at),
                ingest_mode=mode,
                content_hash=digest,
                content_type=record.content_type,
                source_sections=list(record.source_sections),
                event_type=derive_event_type(title, body_text),
                price_echo=is_price_echo(title, body_text) or source.report_type == "daily",
                parser_version=self.parser_version,
                duplicate_of_id=duplicate_of_id,
            )
            self.session.add(article)
            self.session.flush()
        else:
            # `available_at` and `first_seen_at` are immutable evidence. A later
            # page revision must never make an article appear available earlier.
            article.canonical_url = canonical_url
            article.title = title
            article.body_text = body_text
            article.summary = summary
            article.published_at = record.published_at or article.published_at
            article.content_hash = digest
            article.content_type = record.content_type
            article.source_sections = list(record.source_sections)
            article.event_type = derive_event_type(title, body_text)
            article.price_echo = is_price_echo(title, body_text) or source.report_type == "daily"
            article.parser_version = self.parser_version

        article.commodities.clear()
        for tag in tags:
            article.commodities.append(ArticleCommodity(commodity_code=tag.code, classification_basis=tag.basis))
        return created, article.duplicate_of_id is not None
