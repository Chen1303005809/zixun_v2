from __future__ import annotations

from dataclasses import dataclass

from zixun_v2.adapters.base import CollectedRecord
from zixun_v2.config import FilterRules, FiltersFile, SourceConfig


@dataclass(frozen=True)
class FilterDecision:
    accepted: bool
    reason: str | None = None


class ContentFilter:
    def __init__(self, filters: FiltersFile) -> None:
        self.filters = filters

    def evaluate(self, record: CollectedRecord, source: SourceConfig) -> FilterDecision:
        title = record.title.strip()
        all_text = f"{title} {record.summary or ''} {record.body_text}"
        rules = self._merged_rules(source.id)

        if record.content_type in rules.excluded_content_types:
            return FilterDecision(False, f"content_type:{record.content_type}")
        if source.title_exclude_keywords and any(word in title for word in source.title_exclude_keywords):
            return FilterDecision(False, "source_title_exclude")
        if source.title_include_keywords and not any(word in title for word in source.title_include_keywords):
            return FilterDecision(False, "source_title_include_miss")
        for group in source.required_keyword_groups:
            if not any(word in title for word in group):
                return FilterDecision(False, "source_required_keyword_group_miss")
        if rules.include_keywords and not any(word in all_text for word in rules.include_keywords):
            return FilterDecision(False, "global_include_miss")
        if any(word in title for word in rules.exclude_keywords):
            return FilterDecision(False, "global_exclude")
        is_regional = any(word in title for word in rules.regional_keywords)
        has_national_context = any(word in title for word in rules.national_keywords)
        if is_regional and not has_national_context and not source.allow_regional:
            return FilterDecision(False, "regional")
        return FilterDecision(True)

    def _merged_rules(self, source_id: str) -> FilterRules:
        global_rules = self.filters.global_
        specific = self.filters.sources.get(source_id)
        if specific is None:
            return global_rules
        return FilterRules(
            include_keywords=[*global_rules.include_keywords, *specific.include_keywords],
            exclude_keywords=[*global_rules.exclude_keywords, *specific.exclude_keywords],
            regional_keywords=[*global_rules.regional_keywords, *specific.regional_keywords],
            national_keywords=[*global_rules.national_keywords, *specific.national_keywords],
            excluded_content_types=[
                *global_rules.excluded_content_types,
                *specific.excluded_content_types,
            ],
        )
