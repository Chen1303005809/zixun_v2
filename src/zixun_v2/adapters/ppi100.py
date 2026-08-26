from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Protocol
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from zixun_v2.adapters.base import CollectedRecord, CollectionResult, CollectRequest
from zixun_v2.adapters.common import infer_content_type, title_matches_source
from zixun_v2.adapters.http import BrowserRenderUnavailable, FetchError, HttpResponse
from zixun_v2.normalization import canonicalise_url, normalise_text, parse_published_at
from zixun_v2.raw import RawPayload
from zixun_v2.settings import SHANGHAI

PPI100_DETAIL_URL = re.compile(
    r"https?://(?:www\.)?100ppi\.com/data/detail-20\d{6}-\d+\.html$",
    re.IGNORECASE,
)
_PPI100_DETAIL_DATE_URL = re.compile(
    r"/data/detail-(20\d{2})(\d{2})(\d{2})-\d+\.html$",
    re.IGNORECASE,
)
_PPI100_DATE_PATTERN = re.compile(
    r"(20\d{2}(?:(?:[-/]\d{1,2}){2}|年\d{1,2}月\d{1,2}日?)(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?)"
)
_PPI100_LISTING_PATH_PREFIX = "/data/dlist"
_PPI100_RELATED_SELECTORS = (
    "script",
    "style",
    "noscript",
    "iframe",
    ".share",
    ".recommend",
    ".related",
    ".relate",
    ".advertisement",
    ".ad",
)


class Ppi100Transport(Protocol):
    def fetch(self, url: str, *, interval_seconds: float | None = None) -> HttpResponse: ...


@dataclass(frozen=True)
class Ppi100ListingItem:
    url: str
    title: str
    published_text: str | None
    section: str | None = None


class Ppi100Adapter:
    """Parser for the public 100ppi spot-data listing and detail pages.

    100ppi may return a JavaScript security-check page to a plain HTTP client.
    The registry supplies the optional public-page Playwright transport; this
    adapter only consumes the rendered page and never supplies credentials or
    attempts to bypass a challenge.
    """

    parser_version = "ppi100-1"

    def __init__(self, transport: Ppi100Transport) -> None:
        self.transport = transport

    def collect(self, request: CollectRequest) -> CollectionResult:
        result = CollectionResult(
            stats={
                "listing_pages": 0,
                "listing_items": 0,
                "detail_pages": 0,
                "restricted_count": 0,
                "lookback_filtered": 0,
                "browser_render_required": 0,
            }
        )
        cutoff = _lookback_cutoff(request.first_seen_at)
        cutoff_local_date = cutoff.astimezone(SHANGHAI).date()
        seen_urls: set[str] = set()

        for page in range(1, request.pages + 1):
            url = (
                request.source.entry_url.format(page=page)
                if "{page}" in request.source.entry_url
                else request.source.entry_url
            )
            try:
                response = self.transport.fetch(url, interval_seconds=request.source.rate_limit_seconds)
            except BrowserRenderUnavailable as exc:
                result.stats["browser_render_required"] += 1
                result.warnings.append(f"browser_render_required:{url}:{exc}")
                result.failed_urls.append(url)
                continue
            except FetchError as exc:
                result.warnings.append(f"listing_fetch_failed:{url}:{exc}")
                result.failed_urls.append(url)
                continue

            result.stats["listing_pages"] += 1
            result.snapshots.append(_snapshot(response, snapshot_kind="listing"))
            if response.restricted:
                result.stats["restricted_count"] += 1
                result.warnings.append(f"restricted:{response.url}")
                result.failed_urls.append(response.url)
                continue
            if response.status_code >= 400:
                result.warnings.append(f"listing_http_{response.status_code}:{response.url}")
                result.failed_urls.append(response.url)
                continue

            listing_items = extract_ppi100_listing_items(response.content, response.url)
            result.stats["listing_items"] += len(listing_items)
            page_has_possible_recent_item = False
            for item in listing_items:
                if item.url in seen_urls:
                    continue
                seen_urls.add(item.url)
                listing_date = _date_from_value(item.published_text)
                if listing_date is None or listing_date < cutoff_local_date:
                    result.stats["listing_prefiltered"] = result.stats.get("listing_prefiltered", 0) + 1
                    result.stats["lookback_filtered"] += 1
                    continue
                if listing_date > request.first_seen_at.astimezone(SHANGHAI).date():
                    result.stats["listing_prefiltered"] = result.stats.get("listing_prefiltered", 0) + 1
                    result.stats["lookback_filtered"] += 1
                    continue
                page_has_possible_recent_item = True
                if not title_matches_source(
                    item.title,
                    request.source,
                    include_keywords=request.listing_title_include_keywords,
                ):
                    result.stats["listing_prefiltered"] = result.stats.get("listing_prefiltered", 0) + 1
                    continue
                detail_date = _date_from_detail_url(item.url)
                if detail_date is not None and detail_date < cutoff_local_date:
                    result.stats["listing_prefiltered"] = result.stats.get("listing_prefiltered", 0) + 1
                    result.stats["lookback_filtered"] += 1
                    continue
                self._collect_detail(item, request, result, cutoff)

            # The list is newest-first in the audited page.  Once an entire
            # page is outside the one-day window there is no reason to walk
            # older pages, even if a caller requested a backfill job.
            if listing_items and not page_has_possible_recent_item:
                break

        result.stats["records"] = len(result.records)
        result.next_checkpoint = {
            "last_collected_at": request.first_seen_at.isoformat(),
            "lookback_days": 1,
        }
        return result

    def _collect_detail(
        self,
        item: Ppi100ListingItem,
        request: CollectRequest,
        result: CollectionResult,
        cutoff: datetime,
    ) -> None:
        try:
            response = self.transport.fetch(item.url, interval_seconds=request.source.rate_limit_seconds)
        except BrowserRenderUnavailable as exc:
            result.stats["browser_render_required"] += 1
            result.warnings.append(f"browser_render_required:{item.url}:{exc}")
            result.failed_urls.append(item.url)
            return
        except FetchError as exc:
            result.warnings.append(f"detail_fetch_failed:{item.url}:{exc}")
            result.failed_urls.append(item.url)
            return

        result.stats["detail_pages"] += 1
        identity_url = response.url if PPI100_DETAIL_URL.fullmatch(response.url) else item.url
        identity_key = canonicalise_url(identity_url)
        if response.restricted:
            result.stats["restricted_count"] += 1
            result.snapshots.append(
                _snapshot(
                    response,
                    snapshot_kind="detail",
                    identity_key=identity_key,
                    parse_status="restricted",
                    error_code="restricted",
                )
            )
            result.warnings.append(f"restricted:{response.url}")
            result.failed_urls.append(response.url)
            return
        if response.status_code >= 400:
            result.snapshots.append(
                _snapshot(response, snapshot_kind="detail", identity_key=identity_key)
            )
            result.warnings.append(f"detail_http_{response.status_code}:{response.url}")
            result.failed_urls.append(response.url)
            return

        title, body, published_text, summary = extract_ppi100_article(
            response.content,
            fallback_title=item.title,
            fallback_time=item.published_text,
        )
        published_at = _parse_ppi_datetime(published_text)
        if published_at is None or published_at < cutoff:
            result.stats["listing_prefiltered"] = result.stats.get("listing_prefiltered", 0) + 1
            result.stats["lookback_filtered"] += 1
            return
        if not body:
            result.warnings.append(f"detail_empty:{response.url}")
            result.failed_urls.append(response.url)
            result.snapshots.append(
                _snapshot(response, snapshot_kind="detail", identity_key=identity_key)
            )
            return

        result.snapshots.append(
            _snapshot(response, snapshot_kind="detail", identity_key=identity_key)
        )
        result.records.append(
            CollectedRecord(
                identity_key=identity_key,
                canonical_url=identity_key,
                title=title,
                body_text=body,
                summary=summary,
                published_at=published_at,
                content_type=infer_content_type(title, identity_key),
                source_sections=(item.section,) if item.section else (),
                raw_content_sha256=hashlib.sha256(response.content).hexdigest(),
            )
        )


def extract_ppi100_listing_items(content: bytes, base_url: str) -> list[Ppi100ListingItem]:
    """Extract only the main-list ``li`` detail links, not page navigation."""

    soup = BeautifulSoup(content, "lxml")
    items: list[Ppi100ListingItem] = []
    seen: set[str] = set()
    contexts: list[Tag] = list(soup.select("li"))
    if not contexts:
        contexts = [anchor for anchor in soup.select("a[href]") if isinstance(anchor, Tag)]

    for context in contexts:
        text_context = context
        section_context = context
        if context.name == "a" and isinstance(context.parent, Tag):
            text_context = context.parent
            section_context = context.parent
        anchors = [context] if context.name == "a" else list(context.select("a[href]"))
        detail_anchors: list[Tag] = []
        for anchor in anchors:
            href = str(anchor.get("href") or "").strip()
            if not href or href.startswith(("#", "javascript:", "mailto:")):
                continue
            url = canonicalise_url(urljoin(base_url, href))
            if PPI100_DETAIL_URL.fullmatch(url):
                detail_anchors.append(anchor)
        if not detail_anchors:
            continue

        context_text = normalise_text(text_context.get_text(" ", strip=True))
        published_match = _PPI100_DATE_PATTERN.search(context_text)
        published_text = published_match.group(1) if published_match else None
        section = _extract_section(section_context, base_url)
        for anchor in detail_anchors:
            url = canonicalise_url(urljoin(base_url, str(anchor.get("href") or "").strip()))
            if url in seen:
                continue
            title = normalise_text(anchor.get_text(" ", strip=True) or str(anchor.get("title") or ""))
            if len(title) < 2 or title in {"详情", "更多", "首页", "下一页"}:
                continue
            seen.add(url)
            items.append(
                Ppi100ListingItem(
                    url=url,
                    title=title,
                    published_text=published_text,
                    section=section,
                )
            )
    return items


def extract_ppi100_article(
    html: bytes,
    *,
    fallback_title: str,
    fallback_time: str | None,
) -> tuple[str, str, str | None, str | None]:
    """Extract 100ppi's article title, publication time, summary and body."""

    soup = BeautifulSoup(html, "lxml")
    title = ""
    for selector in (".news-detail h1", ".news-detail .nd-t", ".news-detail .title h1", "h1"):
        node = soup.select_one(selector)
        if node:
            title = normalise_text(node.get_text(" ", strip=True))
        if title:
            break
    title = title or normalise_text(fallback_title)

    time_text = _extract_ppi_time(soup) or fallback_time
    description = soup.select_one('meta[name="description"]')
    summary = normalise_text(str(description.get("content") or "")) if description else ""

    body_node = soup.select_one(".news-detail .nd-c, .nd-c")
    body = ""
    if isinstance(body_node, Tag):
        for selector in _PPI100_RELATED_SELECTORS:
            for node in body_node.select(selector):
                node.decompose()
        body = normalise_text(body_node.get_text(" ", strip=True))
        body = re.split(r"(?:版权声明|免责声明)\s*[:：]?", body, maxsplit=1)[0].strip()
        body = normalise_text(body)
    return title, body, time_text, summary or None


def _extract_ppi_time(soup: BeautifulSoup) -> str | None:
    for selector in ("meta[name]", "meta[property]"):
        for node in soup.select(selector):
            name = str(node.get("name") or node.get("property") or "").lower()
            if name not in {"publish", "publish_time", "publishtime", "article:published_time"}:
                continue
            match = _PPI100_DATE_PATTERN.search(str(node.get("content") or ""))
            if match:
                return match.group(1)

    for selector in (".news-detail .nd-hd", ".news-detail .nd-info", ".news-detail .info", ".news-detail"):
        node = soup.select_one(selector)
        if not isinstance(node, Tag):
            continue
        match = _PPI100_DATE_PATTERN.search(normalise_text(node.get_text(" ", strip=True))[:4000])
        if match:
            return match.group(1)

    match = _PPI100_DATE_PATTERN.search(normalise_text(soup.get_text(" ", strip=True))[:4000])
    return match.group(1) if match else None


def _extract_section(context: Tag, base_url: str) -> str | None:
    for anchor in context.select("a[href]"):
        href = str(anchor.get("href") or "").strip()
        if not href:
            continue
        url = canonicalise_url(urljoin(base_url, href))
        if urlsplit(url).path.lower().startswith(_PPI100_LISTING_PATH_PREFIX):
            section = normalise_text(anchor.get_text(" ", strip=True))
            section = section.strip("[]【】")
            if section:
                return section
    return None


def _snapshot(
    response: HttpResponse,
    *,
    snapshot_kind: str,
    identity_key: str | None = None,
    parse_status: str | None = None,
    error_code: str | None = None,
) -> RawPayload:
    return RawPayload(
        request_url=response.url,
        body=response.content,
        snapshot_kind=snapshot_kind,
        http_status=response.status_code,
        mime_type=response.headers.get("content-type"),
        response_headers=response.headers,
        parse_status=parse_status or ("restricted" if response.restricted else "fetched"),
        error_code=error_code or ("restricted" if response.restricted else None),
        identity_key=identity_key,
    )


def _lookback_cutoff(first_seen_at: datetime) -> datetime:
    return first_seen_at.astimezone(UTC) - timedelta(days=1)


def _parse_ppi_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    cleaned = normalise_text(value)
    match = _PPI100_DATE_PATTERN.search(cleaned)
    if not match:
        return None
    candidate = match.group(1)
    candidate = candidate.replace("年", "-").replace("月", "-").replace("日", "")
    return parse_published_at(candidate)


def _date_from_value(value: str | None) -> date | None:
    parsed = _parse_ppi_datetime(value)
    return parsed.astimezone(SHANGHAI).date() if parsed else None


def _date_from_detail_url(url: str) -> date | None:
    match = _PPI100_DETAIL_DATE_URL.search(urlsplit(url).path)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None
