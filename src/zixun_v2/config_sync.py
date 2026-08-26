from __future__ import annotations

import hashlib
import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from zixun_v2.config import ConfigBundle, SourceConfig
from zixun_v2.models import Commodity, Source


def _hash(value: dict[str, Any]) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _source_snapshot(source: SourceConfig, name: str) -> dict[str, Any]:
    snapshot = source.model_dump(mode="json")
    snapshot["name"] = name
    return snapshot


def sync_config(session: Session, bundle: ConfigBundle) -> dict[str, int]:
    """Synchronise YAML structure without overwriting runtime source state."""

    source_rows = {row.id: row for row in session.scalars(select(Source)).all()}
    commodity_rows = {row.code: row for row in session.scalars(select(Commodity)).all()}
    counts = {
        "sources_created": 0,
        "sources_updated": 0,
        "sources_disabled": 0,
        "commodities_created": 0,
        "commodities_updated": 0,
    }

    current_source_ids = set()
    source_names = {item.id: item.name for item in bundle.source_labels}
    for source in bundle.sources:
        current_source_ids.add(source.id)
        snapshot = _source_snapshot(source, source_names.get(source.id, source.id))
        source_hash = _hash(snapshot)
        row = source_rows.get(source.id)
        if row is None:
            session.add(
                Source(
                    id=source.id,
                    adapter=source.adapter,
                    profile=source.profile,
                    config_json=snapshot,
                    config_hash=source_hash,
                    configured=True,
                    enabled=source.initially_enabled,
                )
            )
            counts["sources_created"] += 1
            continue
        row.adapter = source.adapter
        row.profile = source.profile
        row.config_json = snapshot
        row.config_hash = source_hash
        row.configured = True
        counts["sources_updated"] += 1

    for source_id, row in source_rows.items():
        if source_id not in current_source_ids and row.configured:
            row.configured = False
            row.enabled = False
            counts["sources_disabled"] += 1

    current_commodity_codes = set()
    for commodity in bundle.commodities:
        current_commodity_codes.add(commodity.code)
        snapshot = commodity.model_dump(mode="json")
        config_hash = _hash(snapshot)
        row = commodity_rows.get(commodity.code)
        if row is None:
            session.add(
                Commodity(
                    code=commodity.code,
                    name=commodity.name,
                    aliases=commodity.aliases,
                    sector=commodity.sector,
                    futures_prefix=commodity.futures_prefix,
                    config_hash=config_hash,
                    configured=True,
                )
            )
            counts["commodities_created"] += 1
            continue
        row.name = commodity.name
        row.aliases = commodity.aliases
        row.sector = commodity.sector
        row.futures_prefix = commodity.futures_prefix
        row.config_hash = config_hash
        row.configured = True
        counts["commodities_updated"] += 1

    for code, row in commodity_rows.items():
        if code not in current_commodity_codes:
            row.configured = False
    return counts
