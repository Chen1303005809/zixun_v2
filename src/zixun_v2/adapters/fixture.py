from __future__ import annotations

import hashlib
from datetime import datetime

from zixun_v2.adapters.base import CollectedRecord, CollectionResult, CollectRequest
from zixun_v2.normalization import canonicalise_url, parse_published_at
from zixun_v2.raw import RawPayload


class FixtureAdapter:
    """Deterministic adapter used by tests and local ingestion fixtures."""

    def collect(self, request: CollectRequest) -> CollectionResult:
        records: list[CollectedRecord] = []
        snapshots: list[RawPayload] = []
        for item in request.options.get("records", []):
            item = dict(item)
            url = canonicalise_url(str(item["canonical_url"]))
            published = item.get("published_at")
            if isinstance(published, str):
                published = parse_published_at(published)
            if published is not None and not isinstance(published, datetime):
                raise TypeError("fixture published_at must be a datetime or string")
            body = str(item.get("body_text", ""))
            raw = body.encode("utf-8")
            digest = hashlib.sha256(raw).hexdigest()
            identity_key = str(item.get("identity_key") or url)
            snapshots.append(
                RawPayload(
                    request_url=url,
                    body=raw,
                    snapshot_kind="detail",
                    http_status=200,
                    mime_type="text/html",
                    response_headers={},
                    parse_status="fetched",
                    identity_key=identity_key,
                )
            )
            records.append(
                CollectedRecord(
                    identity_key=identity_key,
                    canonical_url=url,
                    title=str(item["title"]),
                    body_text=body,
                    summary=item.get("summary"),
                    published_at=published,
                    content_type=str(item.get("content_type", "article")),
                    suggested_commodities=tuple(item.get("suggested_commodities", ())),
                    source_sections=tuple(item.get("source_sections", ())),
                    raw_content_sha256=digest,
                )
            )
        return CollectionResult(
            records=records,
            next_checkpoint={"last_collected_at": request.first_seen_at.isoformat()},
            stats={"records": len(records), "fixture": 1},
            snapshots=snapshots,
        )
