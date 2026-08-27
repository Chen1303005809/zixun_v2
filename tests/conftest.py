from __future__ import annotations

from pathlib import Path

import pytest

from zixun_v2.config import ConfigBundle, SourceConfig, load_config
from zixun_v2.config_sync import sync_config
from zixun_v2.db import create_schema, get_session_factory
from zixun_v2.settings import Settings


@pytest.fixture
def test_settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'zixun.db'}",
        data_dir=tmp_path / "data",
        config_dir=Path(__file__).resolve().parents[1] / "config",
    )


@pytest.fixture
def fixture_bundle(test_settings: Settings) -> ConfigBundle:
    baseline = load_config(test_settings)
    source = SourceConfig(
        id="fixture_news",
        adapter="fixture",
        profile="test",
        entry_url="https://example.test/list",
        default_commodities=["rebar"],
        report_type="event",
        max_pages=1,
        empty_ok=False,
    )
    return ConfigBundle(
        commodities=baseline.commodities,
        sources=(source,),
        filters=baseline.filters,
        config_hash="fixture-config",
    )


@pytest.fixture
def database(test_settings: Settings, fixture_bundle: ConfigBundle):
    create_schema(test_settings)
    factory = get_session_factory(test_settings.resolved_database_url())
    session = factory()
    try:
        sync_config(session, fixture_bundle)
        session.commit()
        yield session
    finally:
        session.close()
