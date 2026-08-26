from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from zixun_v2.settings import Settings, get_settings


class ConfigurationError(ValueError):
    """Raised when a structural YAML configuration is invalid."""


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class CommodityConfig(StrictModel):
    code: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(min_length=1)
    aliases: list[str] = Field(min_length=1)
    alias_exclusion_contexts: dict[str, list[str]] = Field(default_factory=dict)
    sector: str = Field(min_length=1)
    futures_prefix: str = Field(pattern=r"^[a-z]+$")

    @field_validator("aliases")
    @classmethod
    def aliases_must_not_repeat(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("aliases must be unique")
        return value

    @model_validator(mode="after")
    def exclusion_contexts_must_reference_aliases(self) -> Self:
        unknown_aliases = sorted(set(self.alias_exclusion_contexts) - set(self.aliases))
        if unknown_aliases:
            raise ValueError(
                "alias_exclusion_contexts references unknown aliases: " + ", ".join(unknown_aliases)
            )
        empty_contexts = sorted(alias for alias, contexts in self.alias_exclusion_contexts.items() if not contexts)
        if empty_contexts:
            raise ValueError("alias_exclusion_contexts must not be empty: " + ", ".join(empty_contexts))
        return self


class CommoditiesFile(StrictModel):
    commodities: list[CommodityConfig] = Field(min_length=1)


class SourceConfig(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    adapter: str = Field(min_length=1)
    profile: str = Field(min_length=1)
    entry_url: str = Field(min_length=8)
    default_commodities: list[str] = Field(min_length=1)
    initially_enabled: bool = True
    commodity_tagging: Literal["default", "keyword", "keyword_title"] = "default"
    report_type: Literal["daily", "weekly", "monthly", "data", "analysis", "event"]
    max_pages: int = Field(default=1, ge=1, le=20)
    rate_limit_seconds: float = Field(default=2.0, ge=0.0, le=120.0)
    health_failure_threshold: int = Field(default=3, ge=1, le=100)
    empty_ok: bool = False
    allow_regional: bool = False
    title_include_keywords: list[str] = Field(default_factory=list)
    listing_include_commodity_aliases: bool = False
    require_commodity_match: bool = False
    title_exclude_keywords: list[str] = Field(default_factory=list)
    required_keyword_groups: list[list[str]] = Field(default_factory=list)

    @field_validator("entry_url")
    @classmethod
    def entry_url_must_be_http(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("entry_url must use http or https")
        return value

    @field_validator("default_commodities")
    @classmethod
    def source_commodities_must_not_repeat(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("default_commodities must be unique")
        return value

    @model_validator(mode="after")
    def required_commodity_match_needs_keyword_tagging(self) -> Self:
        if self.require_commodity_match and self.commodity_tagging == "default":
            raise ValueError("require_commodity_match requires keyword or keyword_title commodity_tagging")
        return self


class SourcesFile(StrictModel):
    sources: list[SourceConfig] = Field(min_length=1)


class SourceLabelConfig(StrictModel):
    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    name: str = Field(min_length=1)


class SourceLabelsFile(StrictModel):
    source_labels: list[SourceLabelConfig] = Field(default_factory=list)


class FilterRules(StrictModel):
    include_keywords: list[str] = Field(default_factory=list)
    exclude_keywords: list[str] = Field(default_factory=list)
    regional_keywords: list[str] = Field(default_factory=list)
    national_keywords: list[str] = Field(default_factory=list)
    excluded_content_types: list[str] = Field(default_factory=list)


class FiltersFile(StrictModel):
    global_: FilterRules = Field(alias="global")
    sources: dict[str, FilterRules] = Field(default_factory=dict)


class ConfigBundle(StrictModel):
    commodities: tuple[CommodityConfig, ...]
    sources: tuple[SourceConfig, ...]
    filters: FiltersFile
    config_hash: str
    source_labels: tuple[SourceLabelConfig, ...] = ()

    def source_by_id(self, source_id: str) -> SourceConfig:
        for source in self.sources:
            if source.id == source_id:
                return source
        raise KeyError(source_id)

    @property
    def commodity_codes(self) -> set[str]:
        return {commodity.code for commodity in self.commodities}


def _load_yaml(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigurationError(f"cannot read {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ConfigurationError(f"invalid YAML in {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigurationError(f"{path} must contain a mapping")
    return raw


def _validate_unique(values: list[str], label: str) -> None:
    duplicates = sorted({value for value in values if values.count(value) > 1})
    if duplicates:
        raise ConfigurationError(f"duplicate {label}: {', '.join(duplicates)}")


def load_config(
    settings: Settings | None = None,
    *,
    known_adapters: set[str] | None = None,
) -> ConfigBundle:
    """Load, strictly validate, and content-hash all structural configuration."""

    settings = settings or get_settings()
    config_dir = settings.resolved_config_dir()
    source_labels_path = config_dir / "source_labels.yaml"
    try:
        commodity_file = CommoditiesFile.model_validate(_load_yaml(config_dir / "commodities.yaml"))
        source_file = SourcesFile.model_validate(_load_yaml(config_dir / "sources.yaml"))
        filters = FiltersFile.model_validate(_load_yaml(config_dir / "filters.yaml"))
        source_labels_file = (
            SourceLabelsFile.model_validate(_load_yaml(source_labels_path))
            if source_labels_path.exists()
            else SourceLabelsFile()
        )
    except ValidationError as exc:
        raise ConfigurationError(str(exc)) from exc

    _validate_unique([item.code for item in commodity_file.commodities], "commodity code")
    _validate_unique([item.futures_prefix for item in commodity_file.commodities], "futures prefix")
    _validate_unique([item.id for item in source_file.sources], "source id")
    _validate_unique([item.id for item in source_labels_file.source_labels], "source label id")

    commodity_codes = {item.code for item in commodity_file.commodities}
    source_ids = {item.id for item in source_file.sources}
    source_label_ids = {item.id for item in source_labels_file.source_labels}
    unknown_source_labels = sorted(source_label_ids - source_ids)
    if unknown_source_labels:
        raise ConfigurationError(f"source_labels references unknown sources: {', '.join(unknown_source_labels)}")
    if source_labels_path.exists():
        missing_source_labels = sorted(source_ids - source_label_ids)
        if missing_source_labels:
            raise ConfigurationError(f"source_labels is missing sources: {', '.join(missing_source_labels)}")
    permitted_adapters = known_adapters or {"eastmoney", "fixture", "mysteel", "ppi100"}
    for source in source_file.sources:
        unknown = sorted(set(source.default_commodities) - commodity_codes)
        if unknown:
            raise ConfigurationError(f"source {source.id} references unknown commodities: {', '.join(unknown)}")
        if source.adapter not in permitted_adapters:
            raise ConfigurationError(f"source {source.id} references unknown adapter: {source.adapter}")
    unknown_filter_sources = sorted(set(filters.sources) - {item.id for item in source_file.sources})
    if unknown_filter_sources:
        raise ConfigurationError(f"filters references unknown sources: {', '.join(unknown_filter_sources)}")

    canonical = {
        "commodities": [item.model_dump(mode="json") for item in commodity_file.commodities],
        "sources": [item.model_dump(mode="json") for item in source_file.sources],
        "source_labels": [item.model_dump(mode="json") for item in source_labels_file.source_labels],
        "filters": filters.model_dump(mode="json", by_alias=True),
    }
    config_hash = hashlib.sha256(
        json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return ConfigBundle(
        commodities=tuple(commodity_file.commodities),
        sources=tuple(source_file.sources),
        filters=filters,
        config_hash=config_hash,
        source_labels=tuple(source_labels_file.source_labels),
    )
