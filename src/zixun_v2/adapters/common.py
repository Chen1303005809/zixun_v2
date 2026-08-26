from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag

from zixun_v2.config import SourceConfig
from zixun_v2.normalization import canonicalise_url, normalise_text, parse_published_at

_TIME_PATTERN = re.compile(r"(20\d{2}(?:[-/]\d{1,2}){2}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?)")
_SUMMARY_TRUNCATION_SUFFIX = re.compile(r"(?:\.{2,}|…+|⋯+|[，、；：:])$")
_SUMMARY_TERMINAL_CHARACTERS = "。！？!?"


@dataclass(frozen=True)
class ListingItem:
    url: str
    title: str
    published_text: str | None
    summary: str | None = None


def extract_listing_items(html: bytes, base_url: str, *, limit: int = 80) -> list[ListingItem]:
    soup = BeautifulSoup(html, "lxml")
    seen: set[str] = set()
    items: list[ListingItem] = []
    for anchor in soup.select("a[href]"):
        href = str(anchor.get("href") or "").strip()
        if not href or href.startswith(("#", "javascript:", "mailto:")):
            continue
        url = canonicalise_url(urljoin(base_url, href))
        if not _looks_like_article_url(url):
            continue
        title = normalise_text(anchor.get_text(" ", strip=True) or str(anchor.get("title") or ""))
        if len(title) < 6 or len(title) > 300 or title in {"详情", "更多", "首页", "下一页"}:
            continue
        if url in seen:
            continue
        context = _closest_context(anchor)
        context_text = normalise_text(context.get_text(" ", strip=True)) if context else ""
        match = _TIME_PATTERN.search(context_text)
        items.append(ListingItem(url=url, title=title, published_text=match.group(1) if match else None))
        seen.add(url)
        if len(items) >= limit:
            break
    return items


def _closest_context(anchor: Tag) -> Tag | None:
    current: Tag | None = anchor
    for _ in range(4):
        if current is None:
            return None
        if current.name in {"li", "article", "tr"}:
            return current
        parent = current.parent
        current = parent if isinstance(parent, Tag) else None
    return current


def _looks_like_article_url(url: str) -> bool:
    path = url.lower().split("?", 1)[0]
    return "/a/" in path or "/article/" in path or path.endswith((".html", ".htm", ".shtml"))


def extract_article(
    html: bytes,
    url: str,
    fallback_title: str,
    fallback_time: str | None,
) -> tuple[str, str, str | None, str | None]:
    soup = BeautifulSoup(html, "lxml")
    # Mysteel's navigation/logo <h1> is often earlier in the document than
    # the article's <h2 class="content-title">.  CSS selector unions return
    # in document order, so test article-specific selectors one at a time.
    title = ""
    for selector in (".article-title", ".content-title", ".title h1"):
        title_node = soup.select_one(selector)
        if title_node:
            title = normalise_text(title_node.get_text(" ", strip=True))
        if title:
            break
    if not title:
        og_title = soup.select_one('meta[property="og:title"]')
        title = normalise_text(str(og_title.get("content") or "")) if og_title else ""
    if not title:
        title = normalise_text(fallback_title)
    if not title:
        title_node = soup.select_one("h1")
        title = normalise_text(title_node.get_text(" ", strip=True)) if title_node else ""
    time_text = _extract_time(soup) or fallback_time
    summary = _extract_ai_summary_from_soup(soup)
    description = soup.select_one('meta[name="description"]')
    if not summary and description:
        summary = normalise_text(str(description.get("content") or "")) or None
    body_node = _find_body_node(soup)
    body = normalise_text(body_node.get_text(" ", strip=True)) if body_node else ""
    if len(body) < 20:
        body = summary or ""
    return title, body, time_text, summary


def extract_ai_summary(html: bytes) -> str | None:
    """Extract Mysteel's server-rendered AI summary without page boilerplate."""

    return _extract_ai_summary_from_soup(BeautifulSoup(html, "lxml"))


def is_complete_ai_summary(value: str | None) -> bool:
    """Return whether an AI summary is safe to use as substitute page content."""

    text = normalise_text(value or "")
    if len(text) < 10 or _SUMMARY_TRUNCATION_SUFFIX.search(text):
        return False

    # A long summary without a sentence-ending mark is usually cut at the
    # site's preview boundary (for example, ending in "偏强运" rather than
    # "偏强运行态势。").  Short fixture summaries may legitimately omit it.
    if len(text) >= 80 and text[-1] not in _SUMMARY_TERMINAL_CHARACTERS:
        return False
    return True


def _extract_ai_summary_from_soup(soup: BeautifulSoup) -> str | None:
    candidates: list[str] = []

    for node in soup.select(".ai-summary__text"):
        text = normalise_text(node.get_text(" ", strip=True))
        if text:
            candidates.append(text)

    for node in soup.select("[data-ai-content-summary]"):
        text = normalise_text(str(node.get("data-ai-content-summary") or ""))
        if text:
            candidates.append(text)

    # Older pages may have the summary container but no dedicated text node.
    if not candidates:
        for node in soup.select(".ai-summary__body"):
            text = normalise_text(node.get_text(" ", strip=True))
            text = re.sub(r"^(?:智能摘要|AI摘要)\s*(?:内容由AI生成)?\s*", "", text)
            if text:
                candidates.append(text)

    return max(candidates, key=len) if candidates else None


def _find_body_node(soup: BeautifulSoup) -> Tag | None:
    selectors = (
        "#article-content",
        ".article-content",
        ".article_content",
        ".article-detail",
        ".article_detail",
        ".content-text",
        ".detail-content",
        ".content-detail",
        "article",
        ".content",
    )
    for selector in selectors:
        node = soup.select_one(selector)
        if isinstance(node, Tag) and len(node.get_text(strip=True)) >= 20:
            return node
    return None


def _extract_time(soup: BeautifulSoup) -> str | None:
    for node in soup.select("meta[name], meta[property]"):
        name = str(node.get("name") or node.get("property") or "").lower()
        if name not in {"publish", "publish_time", "publishtime", "article:published_time"}:
            continue
        match = _TIME_PATTERN.search(str(node.get("content") or ""))
        if match:
            return match.group(1)
    candidates = soup.select("time, .time, .publish-time, .publish_time, .article-time, .date")
    for node in candidates:
        match = _TIME_PATTERN.search(normalise_text(node.get_text(" ", strip=True)))
        if match:
            return match.group(1)
    text = soup.get_text(" ", strip=True)[:20_000]
    match = _TIME_PATTERN.search(text)
    return match.group(1) if match else None


def parsed_listing_time(item: ListingItem):  # type: ignore[no-untyped-def]
    return parse_published_at(item.published_text)


def title_matches_source(
    title: str,
    source: SourceConfig,
    *,
    include_keywords: Sequence[str] | None = None,
) -> bool:
    """Apply source-only title rules before an expensive detail request."""

    if source.title_exclude_keywords and any(word in title for word in source.title_exclude_keywords):
        return False
    keywords = source.title_include_keywords if include_keywords is None else include_keywords
    if keywords and not any(word in title for word in keywords):
        return False
    return all(any(word in title for word in group) for group in source.required_keyword_groups)


def infer_content_type(title: str, url: str) -> str:
    lowered_url = url.lower()
    if "视频" in title or "video." in lowered_url or "/video/" in lowered_url:
        return "video"
    if any(marker in title for marker in ("价格行情", "价格快讯", "报价一览", "价格统计表")):
        return "price"
    if any(marker in title for marker in ("会议", "培训", "招聘")):
        return "marketing"
    return "article"
