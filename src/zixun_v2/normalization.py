from __future__ import annotations

import hashlib
import re
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from zixun_v2.settings import SHANGHAI, utcnow

TRACKING_PARAMETERS = {"fbclid", "gclid", "spm", "from", "source"}


def normalise_text(value: str) -> str:
    return re.sub(r"\s+", " ", value or "").strip()


def canonicalise_url(value: str) -> str:
    parts = urlsplit(value)
    query = sorted(
        (key, item)
        for key, item in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_") and key.lower() not in TRACKING_PARAMETERS
    )
    path = re.sub(r"/{2,}", "/", parts.path) or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, urlencode(query), ""))


def content_digest(title: str, body_text: str, summary: str | None = None) -> str:
    value = "\n".join((normalise_text(title), normalise_text(summary or ""), normalise_text(body_text)))
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def available_at(published_at: datetime | None, first_seen_at: datetime) -> datetime:
    return max(published_at, first_seen_at) if published_at else first_seen_at


_DATETIME_PATTERNS = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M:%S",
    "%Y/%m/%d %H:%M",
    "%Y年%m月%d日 %H:%M:%S",
    "%Y年%m月%d日 %H:%M",
    "%Y-%m-%d",
)


def parse_published_at(value: str | None) -> datetime | None:
    if not value:
        return None
    cleaned = normalise_text(value).replace("发布时间：", "").replace("发布时间:", "")
    iso_value = cleaned.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(iso_value)
    except ValueError:
        parsed = None
    if parsed is not None:
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=SHANGHAI).astimezone(utcnow().tzinfo)
        return parsed.astimezone(utcnow().tzinfo)
    for pattern in _DATETIME_PATTERNS:
        try:
            return datetime.strptime(cleaned, pattern).replace(tzinfo=SHANGHAI).astimezone(utcnow().tzinfo)
        except ValueError:
            continue
    return None


def derive_event_type(title: str, body_text: str) -> str | None:
    text = f"{title} {body_text}"
    rules = (
        ("shutdown", ("停产", "停运", "关闭")),
        ("restart", ("复产", "复工", "恢复", "复通")),
        ("maintenance", ("检修", "检修")),
        ("supply", ("发运", "到港", "产量", "产能", "库存")),
        ("auction", ("竞拍", "挂牌", "流拍")),
        ("price_adjustment", ("提涨", "提降", "调价", "结算价")),
        ("policy", ("政策", "限产", "环保")),
    )
    for event_type, keywords in rules:
        if any(keyword in text for keyword in keywords):
            return event_type
    return None


def is_price_echo(title: str, body_text: str) -> bool:
    text = f"{title} {body_text}"
    price_words = ("期货", "收盘", "上涨", "下跌", "行情", "报价")
    fact_words = ("产量", "库存", "发运", "到港", "停产", "复产", "检修", "政策")
    return any(word in text for word in price_words) and not any(word in text for word in fact_words)
