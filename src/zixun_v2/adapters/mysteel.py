from __future__ import annotations

import hashlib
import re

from bs4 import BeautifulSoup

from zixun_v2.adapters.base import CollectedRecord, CollectionResult, CollectRequest
from zixun_v2.adapters.common import (
    extract_ai_summary,
    extract_article,
    extract_listing_items,
    infer_content_type,
    is_complete_ai_summary,
    parsed_listing_time,
    title_matches_source,
)
from zixun_v2.adapters.http import FetchError, HttpTransport
from zixun_v2.normalization import canonicalise_url
from zixun_v2.raw import RawPayload

MYSTEEL_ARTICLE_URL = re.compile(
    r"https?://(?:[a-z0-9-]+\.)+mysteel\.com/(?:[a-z0-9]+/)*(?:a|m)/\d{6,}/[a-f0-9]{8,}"
    r"(?:_[a-z0-9]+)?\.html$",
    re.IGNORECASE,
)


class MysteelAdapter:
    """Parser for public Mysteel listing and detail pages."""

    parser_version = "mysteel-1"

    def __init__(self, transport: HttpTransport) -> None:
        self.transport = transport

    def collect(self, request: CollectRequest) -> CollectionResult:
        result = CollectionResult(
            stats={
                "listing_pages": 0,
                "listing_items": 0,
                "detail_pages": 0,
                "restricted_count": 0,
                "restricted_summary_count": 0,
            }
        )
        visited: set[str] = set()
        for page in range(1, request.pages + 1):
            url = (
                request.source.entry_url.format(page=page)
                if "{page}" in request.source.entry_url
                else request.source.entry_url
            )
            try:
                response = self.transport.fetch(url, interval_seconds=request.source.rate_limit_seconds)
            except FetchError as exc:
                result.warnings.append(f"listing_fetch_failed:{url}:{exc}")
                result.failed_urls.append(url)
                continue
            result.stats["listing_pages"] += 1
            listing_status = "restricted" if response.restricted else "fetched"
            result.snapshots.append(
                RawPayload(
                    request_url=response.url,
                    body=response.content,
                    snapshot_kind="listing",
                    http_status=response.status_code,
                    mime_type=response.headers.get("content-type"),
                    response_headers=response.headers,
                    parse_status=listing_status,
                    error_code="restricted" if response.restricted else None,
                )
            )
            if response.restricted:
                result.stats["restricted_count"] += 1
                result.warnings.append(f"restricted:{response.url}")
                result.failed_urls.append(response.url)
                continue
            if response.status_code >= 400:
                result.warnings.append(f"listing_http_{response.status_code}:{response.url}")
                result.failed_urls.append(response.url)
                continue
            listing_items = self._extract_listing_items(response.content, response.url)
            result.stats["listing_items"] += len(listing_items)
            for item in listing_items:
                if not self._is_article_url(item.url):
                    continue
                if item.url in visited:
                    continue
                visited.add(item.url)
                if not title_matches_source(
                    item.title,
                    request.source,
                    include_keywords=request.listing_title_include_keywords,
                ):
                    result.stats["listing_prefiltered"] = result.stats.get("listing_prefiltered", 0) + 1
                    continue
                self._collect_detail(item.url, item.title, item.published_text, request, result)
        result.stats["records"] = len(result.records)
        result.next_checkpoint = {"last_collected_at": request.first_seen_at.isoformat()}
        return result

    @staticmethod
    def _extract_listing_items(content: bytes, base_url: str):  # type: ignore[no-untyped-def]
        return extract_listing_items(content, base_url)

    @staticmethod
    def _is_article_url(url: str) -> bool:
        return bool(MYSTEEL_ARTICLE_URL.match(url))

    def _collect_detail(
        self,
        url: str,
        fallback_title: str,
        fallback_time: str | None,
        request: CollectRequest,
        result: CollectionResult,
    ) -> None:
        try:
            response = self.transport.fetch(url, interval_seconds=request.source.rate_limit_seconds)
        except FetchError as exc:
            result.warnings.append(f"detail_fetch_failed:{url}:{exc}")
            result.failed_urls.append(url)
            return
        result.stats["detail_pages"] += 1
        status = "restricted" if response.restricted else "fetched"
        detail_restricted = response.restricted or self._has_restricted_allow_flag(response.content)
        if detail_restricted:
            status = "restricted"
        identity_key = canonicalise_url(response.url)
        result.snapshots.append(
            RawPayload(
                request_url=response.url,
                body=response.content,
                snapshot_kind="detail",
                http_status=response.status_code,
                mime_type=response.headers.get("content-type"),
                response_headers=response.headers,
                parse_status=status,
                error_code="restricted" if detail_restricted else None,
                identity_key=identity_key,
            )
        )
        if detail_restricted:
            result.stats["restricted_count"] += 1
            result.warnings.append(f"restricted:{response.url}")
            title, _, published_text, _ = extract_article(
                response.content,
                response.url,
                fallback_title,
                fallback_time,
            )
            summary = extract_ai_summary(response.content)
            if not is_complete_ai_summary(summary):
                result.warnings.append(f"restricted_summary_unusable:{response.url}")
                result.failed_urls.append(response.url)
                return
            body = summary
            result.stats["restricted_summary_count"] += 1
            result.warnings.append(f"restricted_summary_used:{response.url}")
        elif response.status_code >= 400:
            result.warnings.append(f"detail_http_{response.status_code}:{response.url}")
            result.failed_urls.append(response.url)
            return
        else:
            title, body, published_text, summary = extract_article(
                response.content,
                response.url,
                fallback_title,
                fallback_time,
            )
        if not body:
            result.warnings.append(f"detail_empty:{response.url}")
            result.failed_urls.append(response.url)
            return
        digest = hashlib.sha256(response.content).hexdigest()
        result.records.append(
            CollectedRecord(
                identity_key=identity_key,
                canonical_url=identity_key,
                title=title,
                body_text=body,
                summary=summary,
                published_at=parsed_listing_time(type("Item", (), {"published_text": published_text})()),
                content_type=infer_content_type(title, response.url),
                raw_content_sha256=digest,
            )
        )

    @staticmethod
    def _has_restricted_allow_flag(content: bytes) -> bool:
        soup = BeautifulSoup(content, "lxml")
        node = soup.select_one('meta[name="allow"]')
        return bool(node and str(node.get("content") or "").strip().lower() in {"0", "false", "no"})
