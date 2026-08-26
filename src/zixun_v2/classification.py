from __future__ import annotations

import re
from dataclasses import dataclass

from zixun_v2.adapters.base import CollectedRecord
from zixun_v2.config import CommodityConfig, ConfigBundle, SourceConfig


@dataclass(frozen=True)
class CommodityTag:
    code: str
    basis: str


class CommodityClassifier:
    def __init__(self, commodities: tuple[CommodityConfig, ...] | list[CommodityConfig]) -> None:
        self.commodities = {item.code: item for item in commodities}

    @classmethod
    def from_bundle(cls, bundle: ConfigBundle) -> CommodityClassifier:
        return cls(bundle.commodities)

    def classify(self, record: CollectedRecord, source: SourceConfig) -> list[CommodityTag]:
        tags: dict[str, str] = {}
        if source.commodity_tagging == "default":
            tags = {code: "source_default" for code in source.default_commodities if code in self.commodities}
        for code in record.suggested_commodities:
            if code in self.commodities:
                tags[code] = "keyword"
        text = f"{record.title} {record.summary or ''} {record.body_text}"
        candidate_codes = (
            source.default_commodities
            if source.commodity_tagging in {"keyword", "keyword_title"}
            else self.commodities
        )
        if source.commodity_tagging == "keyword_title":
            self._add_keyword_tags(tags, record.title, candidate_codes)
        elif source.profile == "futures_comprehensive" and source.commodity_tagging == "keyword":
            # A comprehensive-column article may be a multi-product report.  Its
            # compact headings identify the covered products much more reliably
            # than arbitrary prose, which can contain background references such
            # as a shipping "黄金周" or paper-grade "铜版纸".
            structured_text = " ".join((record.title, record.summary or "", *record.section_headings))
            self._add_keyword_tags(tags, structured_text, candidate_codes)
            self._add_comprehensive_sector_tags(tags, record.section_headings, candidate_codes)
        else:
            self._add_keyword_tags(tags, text, candidate_codes)
        return [CommodityTag(code=code, basis=basis) for code, basis in sorted(tags.items())]

    def _add_keyword_tags(self, tags: dict[str, str], text: str, candidate_codes) -> None:  # type: ignore[no-untyped-def]
        for code in candidate_codes:
            commodity = self.commodities[code]
            if any(
                _contains_alias(
                    text,
                    alias,
                    excluded_contexts=commodity.alias_exclusion_contexts.get(alias, ()),
                )
                for alias in commodity.aliases
            ):
                tags[commodity.code] = "keyword"

    def _add_comprehensive_sector_tags(
        self,
        tags: dict[str, str],
        section_headings: tuple[str, ...],
        candidate_codes,
    ) -> None:  # type: ignore[no-untyped-def]
        # This heading is used in this exact Eastmoney column for a section that
        # covers the mainstream domestic precious-metals contracts.  Platinum
        # and palladium still require an explicit name in the title, summary or
        # product heading, avoiding an unconditional four-product expansion.
        if not any("贵金属" in heading for heading in section_headings):
            return
        for code in ("gold", "silver"):
            if code in candidate_codes and code in self.commodities:
                tags[code] = "section_heading"


def _contains_alias(text: str, alias: str, *, excluded_contexts: tuple[str, ...] | list[str] = ()) -> bool:
    pattern = (
        re.compile(rf"(?<![A-Za-z0-9]){re.escape(alias)}(?![A-Za-z0-9])", re.IGNORECASE)
        if alias.isascii() and alias.isalnum()
        else re.compile(re.escape(alias))
    )
    for match in pattern.finditer(text):
        if not excluded_contexts:
            return True
        context = text[max(0, match.start() - 24) : min(len(text), match.end() + 24)]
        if not any(exclusion in context for exclusion in excluded_contexts):
            return True
    return False
