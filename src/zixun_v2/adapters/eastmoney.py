from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import urlencode

from bs4 import BeautifulSoup, Tag

from zixun_v2.adapters.base import CollectedRecord, CollectionResult, CollectRequest
from zixun_v2.adapters.common import ListingItem, extract_listing_items, infer_content_type, title_matches_source
from zixun_v2.adapters.http import FetchError, HttpTransport
from zixun_v2.normalization import canonicalise_url, normalise_text, parse_published_at
from zixun_v2.raw import RawPayload

EASTMONEY_ARTICLE_URL = re.compile(
    r"https?://finance\.eastmoney\.com/a/\d{18}\.html$",
    re.IGNORECASE,
)
_EASTMONEY_TIME_PATTERN = re.compile(r"20\d{2}年\d{1,2}月\d{1,2}日\s+\d{1,2}:\d{2}(?::\d{2})?")
_EASTMONEY_COMPREHENSIVE_COLUMN_PATTERN = re.compile(r"var\s+__ColumnId\s*=\s*(\d+)\s*;")
_EASTMONEY_COMPREHENSIVE_PAGE_SIZE_PATTERN = re.compile(r"var\s+__PageSize\s*=\s*(\d+)\s*;")
_EASTMONEY_COMPREHENSIVE_LISTING_ENDPOINT = "https://np-listapi.eastmoney.com/comm/web/getNewsByColumns"
_SECTION_HEADING_TEXT = re.compile(r"^[\u4e00-\u9fffA-Za-z0-9/（）()\-]+$")


class EastmoneyAdapter:
    """Parser for public commodity-news links exposed by Eastmoney Futures."""

    parser_version = "eastmoney-2"

    def __init__(self, transport: HttpTransport) -> None:
        self.transport = transport

    def collect(self, request: CollectRequest) -> CollectionResult:
        result = CollectionResult(
            stats={"listing_pages": 0, "listing_items": 0, "detail_pages": 0, "restricted_count": 0}
        )
        if request.source.profile == "futures_comprehensive":
            self._collect_futures_comprehensive(request, result)
        else:
            self._collect_html_listings(request, result)
        result.stats["records"] = len(result.records)
        result.next_checkpoint = {"last_collected_at": request.first_seen_at.isoformat()}
        return result

    def _collect_html_listings(self, request: CollectRequest, result: CollectionResult) -> None:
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
            result.snapshots.append(
                RawPayload(
                    request_url=response.url,
                    body=response.content,
                    snapshot_kind="listing",
                    http_status=response.status_code,
                    mime_type=response.headers.get("content-type"),
                    response_headers=response.headers,
                    parse_status="restricted" if response.restricted else "fetched",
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
                self._collect_detail(item, request, result)

    def _collect_futures_comprehensive(self, request: CollectRequest, result: CollectionResult) -> None:
        """Collect the client-rendered ``czhzx.html`` column through its own API.

        The outer HTML only carries the column configuration.  The visible news
        list is loaded from Eastmoney's ``getNewsByColumns`` endpoint, whose
        items lead to the corresponding Eastmoney detail pages.  We deliberately
        do not apply commodity aliases to the list title: the title normally
        names a sector, while a single detail page can contain several product
        sections.
        """

        bootstrap_url = request.source.entry_url
        try:
            bootstrap = self.transport.fetch(
                bootstrap_url,
                interval_seconds=request.source.rate_limit_seconds,
            )
        except FetchError as exc:
            result.warnings.append(f"listing_bootstrap_fetch_failed:{bootstrap_url}:{exc}")
            result.failed_urls.append(bootstrap_url)
            return
        result.stats["listing_bootstrap_pages"] = result.stats.get("listing_bootstrap_pages", 0) + 1
        result.snapshots.append(
            RawPayload(
                request_url=bootstrap.url,
                body=bootstrap.content,
                snapshot_kind="listing_bootstrap",
                http_status=bootstrap.status_code,
                mime_type=bootstrap.headers.get("content-type"),
                response_headers=bootstrap.headers,
                parse_status="restricted" if bootstrap.restricted else "fetched",
                error_code="restricted" if bootstrap.restricted else None,
            )
        )
        if bootstrap.restricted:
            result.stats["restricted_count"] += 1
            result.warnings.append(f"restricted:{bootstrap.url}")
            result.failed_urls.append(bootstrap.url)
            return
        if bootstrap.status_code >= 400:
            result.warnings.append(f"listing_bootstrap_http_{bootstrap.status_code}:{bootstrap.url}")
            result.failed_urls.append(bootstrap.url)
            return

        column = _extract_comprehensive_column(bootstrap.content)
        if column is None:
            result.warnings.append(f"listing_column_missing:{bootstrap.url}")
            result.failed_urls.append(bootstrap.url)
            return
        column_id, page_size = column
        trace = str(int(request.first_seen_at.timestamp() * 1000))
        visited: set[str] = set()
        for page in range(1, request.pages + 1):
            listing_url = _comprehensive_listing_url(
                column_id=column_id,
                page_index=page,
                page_size=page_size,
                trace=trace,
            )
            try:
                response = self.transport.fetch(
                    listing_url,
                    interval_seconds=request.source.rate_limit_seconds,
                )
            except FetchError as exc:
                result.warnings.append(f"listing_fetch_failed:{listing_url}:{exc}")
                result.failed_urls.append(listing_url)
                continue
            result.stats["listing_pages"] += 1
            result.snapshots.append(
                RawPayload(
                    request_url=response.url,
                    body=response.content,
                    snapshot_kind="listing",
                    http_status=response.status_code,
                    mime_type=response.headers.get("content-type"),
                    response_headers=response.headers,
                    parse_status="restricted" if response.restricted else "fetched",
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
            listing_items = _extract_comprehensive_listing_items(response.content)
            result.stats["listing_items"] += len(listing_items)
            for item in listing_items:
                if item.url in visited:
                    continue
                visited.add(item.url)
                self._collect_detail(item, request, result)

    @staticmethod
    def _extract_listing_items(content: bytes, base_url: str) -> list[ListingItem]:
        return [
            item
            for item in extract_listing_items(content, base_url)
            if EASTMONEY_ARTICLE_URL.fullmatch(item.url)
        ]

    def _collect_detail(self, item: ListingItem, request: CollectRequest, result: CollectionResult) -> None:
        try:
            response = self.transport.fetch(item.url, interval_seconds=request.source.rate_limit_seconds)
        except FetchError as exc:
            result.warnings.append(f"detail_fetch_failed:{item.url}:{exc}")
            result.failed_urls.append(item.url)
            return
        result.stats["detail_pages"] += 1
        identity_key = canonicalise_url(response.url)
        result.snapshots.append(
            RawPayload(
                request_url=response.url,
                body=response.content,
                snapshot_kind="detail",
                http_status=response.status_code,
                mime_type=response.headers.get("content-type"),
                response_headers=response.headers,
                parse_status="restricted" if response.restricted else "fetched",
                error_code="restricted" if response.restricted else None,
                identity_key=identity_key,
            )
        )
        if response.restricted:
            result.stats["restricted_count"] += 1
            result.warnings.append(f"restricted:{response.url}")
            result.failed_urls.append(response.url)
            return
        if response.status_code >= 400:
            result.warnings.append(f"detail_http_{response.status_code}:{response.url}")
            result.failed_urls.append(response.url)
            return
        title, body, published_text, summary = extract_eastmoney_article(
            response.content,
            fallback_title=item.title,
            fallback_time=item.published_text,
        )
        if not body:
            result.warnings.append(f"detail_empty:{response.url}")
            result.failed_urls.append(response.url)
            return
        result.records.append(
            CollectedRecord(
                identity_key=identity_key,
                canonical_url=identity_key,
                title=title,
                body_text=body,
                summary=item.summary or summary,
                published_at=parse_published_at(published_text),
                content_type=infer_content_type(title, response.url),
                section_headings=extract_eastmoney_section_headings(response.content),
                raw_content_sha256=hashlib.sha256(response.content).hexdigest(),
            )
        )


def _extract_comprehensive_column(content: bytes) -> tuple[str, int] | None:
    text = content.decode("utf-8", errors="replace")
    column_match = _EASTMONEY_COMPREHENSIVE_COLUMN_PATTERN.search(text)
    if column_match is None:
        return None
    page_size_match = _EASTMONEY_COMPREHENSIVE_PAGE_SIZE_PATTERN.search(text)
    page_size = int(page_size_match.group(1)) if page_size_match else 20
    return column_match.group(1), page_size


def _comprehensive_listing_url(
    *,
    column_id: str,
    page_index: int,
    page_size: int,
    trace: str,
) -> str:
    query = urlencode(
        {
            "client": "web",
            "biz": "web_news_col",
            "column": column_id,
            "order": "1",
            "needInteractData": "0",
            "page_index": page_index,
            "page_size": page_size,
            "req_trace": trace,
            "fields": "code,showTime,title,mediaName,summary,image,url,uniqueUrl,Np_dst",
            "types": "1,20",
        }
    )
    return f"{_EASTMONEY_COMPREHENSIVE_LISTING_ENDPOINT}?{query}"


def _extract_comprehensive_listing_items(content: bytes) -> list[ListingItem]:
    """Turn the exact ``czhzx.html`` column response into article links."""

    try:
        payload = json.loads(content.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return []
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    raw_items = data.get("list")
    if not isinstance(raw_items, list):
        return []

    items: list[ListingItem] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, dict):
            continue
        code = normalise_text(str(raw_item.get("code") or ""))
        title = normalise_text(str(raw_item.get("title") or ""))
        if not re.fullmatch(r"\d{18}", code) or not title:
            continue
        items.append(
            ListingItem(
                # This is the exact detail URL constructed by czhzx.html's own
                # list renderer from the returned article code.
                url=f"https://finance.eastmoney.com/a/{code}.html",
                title=title,
                published_text=normalise_text(str(raw_item.get("showTime") or "")) or None,
                summary=normalise_text(str(raw_item.get("summary") or "")) or None,
            )
        )
    return items


def extract_eastmoney_article(
    html: bytes,
    *,
    fallback_title: str,
    fallback_time: str | None,
) -> tuple[str, str, str | None, str | None]:
    """Extract Eastmoney's article node without confusing navigation labels for a title."""

    soup = BeautifulSoup(html, "lxml")
    title = _first_text(soup, (".contentwrap .topbox .title", ".contentwrap .title", "h1")) or fallback_title
    body_node = soup.select_one("#ContentBody")
    body = normalise_text(body_node.get_text(" ", strip=True)) if isinstance(body_node, Tag) else ""
    published_text = _eastmoney_time(soup) or fallback_time
    description = soup.select_one('meta[name="description"]')
    summary = normalise_text(str(description.get("content") or "")) if description else None
    return normalise_text(title), body, published_text, summary or None


def extract_eastmoney_section_headings(html: bytes) -> tuple[str, ...]:
    """Extract compact product-section labels from a comprehensive article body.

    Examples from the live column include ``沪铜（2610）：`` and ``▼PTA``.
    Long ordinary paragraphs are intentionally excluded so a background mention
    such as ``黄金周`` or ``铜版纸`` cannot act like a product section.
    """

    soup = BeautifulSoup(html, "lxml")
    body_node = soup.select_one("#ContentBody")
    if not isinstance(body_node, Tag):
        return ()
    headings: list[str] = []
    for node in body_node.select("h1, h2, h3, h4, h5, h6, strong, b, p"):
        if not isinstance(node, Tag):
            continue
        heading = _normalise_section_heading(node.get_text(" ", strip=True))
        if heading and _looks_like_section_heading(heading):
            headings.append(heading)
    return tuple(dict.fromkeys(headings))


def _normalise_section_heading(value: str) -> str:
    text = normalise_text(value)
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff（(])", "", text)
    text = re.sub(r"(?<=[）)])\s+(?=[：:])", "", text)
    text = re.sub(r"\s+([：:])", r"\1", text)
    return text


def _looks_like_section_heading(value: str) -> bool:
    if len(value) > 80:
        return False
    if value.startswith(("▼", "▲")):
        return True
    if value.startswith(("【", "[")):
        closing = "】" if value.startswith("【") else "]"
        return value.endswith(closing)
    if value.endswith(("：", ":")):
        return True
    return bool(_SECTION_HEADING_TEXT.fullmatch(value))


def _first_text(soup: BeautifulSoup, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        node = soup.select_one(selector)
        if isinstance(node, Tag):
            text = normalise_text(node.get_text(" ", strip=True))
            if text:
                return text
    return ""


def _eastmoney_time(soup: BeautifulSoup) -> str | None:
    for node in soup.select(".contentwrap .infos .item, .infos .item"):
        if not isinstance(node, Tag):
            continue
        match = _EASTMONEY_TIME_PATTERN.search(normalise_text(node.get_text(" ", strip=True)))
        if match:
            return match.group(0)
    return None
