from __future__ import annotations

import gzip
import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from zixun_v2.models import RawSnapshot
from zixun_v2.settings import Settings, get_settings, utcnow


@dataclass(frozen=True)
class RawPayload:
    request_url: str
    body: bytes
    snapshot_kind: str
    http_status: int | None
    mime_type: str | None
    response_headers: dict[str, str] | None
    parse_status: str
    error_code: str | None = None
    identity_key: str | None = None


class RawStore:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.root = self.settings.resolved_data_dir() / "raw"

    def _path_for(self, digest: str) -> Path:
        return self.root / digest[:2] / digest[2:4] / f"{digest}.gz"

    def save(
        self,
        session: Session,
        payload: RawPayload,
        *,
        source_id: str | None,
        article_id: int | None = None,
        seen_at: datetime | None = None,
    ) -> RawSnapshot:
        seen_at = seen_at or utcnow()
        digest = hashlib.sha256(payload.body).hexdigest()
        snapshot = session.scalar(select(RawSnapshot).where(RawSnapshot.content_sha256 == digest))
        if snapshot is not None:
            snapshot.fetch_count += 1
            snapshot.last_seen_at = seen_at
            if snapshot.article_id is None and article_id is not None:
                snapshot.article_id = article_id
            return snapshot

        path = self._path_for(digest)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            with gzip.open(path, "wb") as handle:
                handle.write(payload.body)
        snapshot = RawSnapshot(
            source_id=source_id,
            article_id=article_id,
            request_url=payload.request_url,
            content_sha256=digest,
            snapshot_kind=payload.snapshot_kind,
            mime_type=payload.mime_type,
            http_status=payload.http_status,
            response_headers=payload.response_headers,
            storage_path=str(path.relative_to(self.settings.resolved_data_dir())),
            parse_status=payload.parse_status,
            error_code=payload.error_code,
            fetch_count=1,
            first_seen_at=seen_at,
            last_seen_at=seen_at,
        )
        session.add(snapshot)
        return snapshot

    def prune(self, session: Session, before: datetime) -> int:
        """Delete raw files and metadata older than `before`; never run automatically."""

        snapshots = session.scalars(select(RawSnapshot).where(RawSnapshot.last_seen_at < before)).all()
        removed = 0
        for snapshot in snapshots:
            if snapshot.storage_path:
                path = self.settings.resolved_data_dir() / snapshot.storage_path
                if path.exists():
                    path.unlink()
            session.delete(snapshot)
            removed += 1
        return removed
