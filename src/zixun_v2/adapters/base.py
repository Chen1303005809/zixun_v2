from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from zixun_v2.config import SourceConfig
from zixun_v2.raw import RawPayload


@dataclass(frozen=True)
class CollectRequest:
    source: SourceConfig
    mode: str
    pages: int
    checkpoint: dict[str, Any] | None
    first_seen_at: datetime
    config_hash: str
    options: dict[str, Any] = field(default_factory=dict)
    listing_title_include_keywords: tuple[str, ...] | None = None


@dataclass(frozen=True)
class CollectedRecord:
    identity_key: str
    canonical_url: str
    title: str
    body_text: str
    summary: str | None = None
    published_at: datetime | None = None
    content_type: str = "article"
    suggested_commodities: tuple[str, ...] = ()
    section_headings: tuple[str, ...] = ()
    source_sections: tuple[str, ...] = ()
    raw_content_sha256: str | None = None


@dataclass
class CollectionResult:
    records: list[CollectedRecord] = field(default_factory=list)
    next_checkpoint: dict[str, Any] | None = None
    stats: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    snapshots: list[RawPayload] = field(default_factory=list)
    failed_urls: list[str] = field(default_factory=list)


class SourceAdapter(Protocol):
    """The only site-facing seam used by the ingestion engine."""

    def collect(self, request: CollectRequest) -> CollectionResult: ...
