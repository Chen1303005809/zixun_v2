from __future__ import annotations

from zixun_v2.catalog import list_sources
from zixun_v2.config import ConfigBundle, SourceConfig, load_config
from zixun_v2.config_sync import sync_config
from zixun_v2.models import Source


def test_sync_marks_removed_source_unconfigured_and_disabled(database, fixture_bundle) -> None:
    empty_bundle = ConfigBundle(
        commodities=fixture_bundle.commodities,
        sources=(),
        filters=fixture_bundle.filters,
        config_hash="empty",
    )
    sync_config(database, empty_bundle)
    database.commit()
    source = database.get(Source, "fixture_news")
    assert source is not None
    assert source.configured is False
    assert source.enabled is False
    assert list_sources(database) == []


def test_strict_source_schema_rejects_unknown_fields() -> None:
    try:
        SourceConfig.model_validate(
            {
                "id": "fixture_news",
                "adapter": "fixture",
                "profile": "test",
                "entry_url": "https://example.test/list",
                "default_commodities": ["rebar"],
                "report_type": "event",
                "unexpected": True,
            }
        )
    except Exception as exc:
        assert "unexpected" in str(exc)
    else:
        raise AssertionError("SourceConfig accepted an unknown field")


def test_sync_uses_initially_disabled_only_when_creating_a_source(database, fixture_bundle) -> None:
    source = SourceConfig(
        id="disabled_fixture",
        adapter="fixture",
        profile="test",
        entry_url="https://example.test/disabled",
        default_commodities=["rebar"],
        initially_enabled=False,
        report_type="event",
    )
    bundle = ConfigBundle(
        commodities=fixture_bundle.commodities,
        sources=(fixture_bundle.sources[0], source),
        filters=fixture_bundle.filters,
        config_hash="disabled-fixture",
    )

    sync_config(database, bundle)
    database.commit()
    row = database.get(Source, source.id)
    assert row is not None
    assert row.enabled is False

    row.enabled = True
    sync_config(database, bundle)
    database.commit()
    assert database.get(Source, source.id).enabled is True


def test_removed_sources_are_absent_from_production_config(test_settings) -> None:
    bundle = load_config(test_settings)
    source_ids = {item.id for item in bundle.sources}
    source_labels = {item.id: item.name for item in bundle.source_labels}
    assert source_ids == {
        "ppi100_spot_data",
        "eastmoney_futures_commodities",
        "eastmoney_futures_comprehensive",
    }
    assert set(source_labels) == source_ids
    assert source_labels["eastmoney_futures_commodities"] == "东方财富·期货商品资讯"
    assert not any(source_id.startswith(("mysteel_", "oilchem_")) for source_id in source_ids)


def test_eastmoney_comprehensive_source_is_enabled_and_uses_its_dynamic_column(test_settings) -> None:
    source = load_config(test_settings).source_by_id("eastmoney_futures_comprehensive")
    commodity_codes = {item.code for item in load_config(test_settings).commodities}

    assert source.initially_enabled is True
    assert source.profile == "futures_comprehensive"
    assert source.entry_url.endswith("/a/czhzx.html")
    assert source.max_pages == 3
    assert source.commodity_tagging == "keyword"
    assert source.listing_include_commodity_aliases is False
    assert source.require_commodity_match is True
    assert source.title_exclude_keywords == []
    assert set(source.default_commodities) == commodity_codes
    assert {"gold", "silver", "platinum", "palladium"}.issubset(source.default_commodities)


def test_ppi100_source_is_present_but_initially_disabled_and_windowed(test_settings) -> None:
    source = load_config(test_settings).source_by_id("ppi100_spot_data")

    assert source.adapter == "ppi100"
    assert source.initially_enabled is False
    assert source.entry_url == "https://www.100ppi.com/data/dlist--11--{page}.html"
    assert source.profile == "spot_data_listing"
    assert source.max_pages == 2
    assert source.commodity_tagging == "keyword"


def test_domestic_futures_catalog_matches_the_supported_exchange_universe(test_settings) -> None:
    bundle = load_config(test_settings)

    assert {commodity.code for commodity in bundle.commodities} == {
        "sugar",
        "cotton",
        "common_wheat",
        "strong_wheat",
        "early_indica_rice",
        "late_indica_rice",
        "japonica_paddy",
        "rapeseed_meal",
        "rapeseed",
        "rapeseed_oil",
        "cotton_yarn",
        "apple",
        "red_dates",
        "peanut",
        "thermal_coal",
        "pta",
        "methanol",
        "glass",
        "ferrosilicon",
        "silicomanganese",
        "urea",
        "soda_ash",
        "polyester_staple_fiber",
        "paraxylene",
        "caustic_soda",
        "bottle_chips",
        "propylene",
        "corn",
        "corn_starch",
        "soybeans",
        "soybean_no2",
        "soybean_meal",
        "soybean_oil",
        "palm_oil",
        "fiberboard",
        "plywood",
        "eggs",
        "japonica_rice",
        "live_hog",
        "logs",
        "linear_polyethylene",
        "pvc",
        "polypropylene",
        "coke",
        "coking_coal",
        "iron_ore",
        "ethylene_glycol",
        "styrene",
        "lpg",
        "pure_benzene",
        "copper",
        "aluminum",
        "zinc",
        "lead",
        "nickel",
        "tin",
        "alumina",
        "cast_aluminum_alloy",
        "gold",
        "silver",
        "rebar",
        "wire_rod",
        "hot_rolled_coil",
        "stainless_steel",
        "fuel_oil",
        "bitumen",
        "synthetic_rubber",
        "natural_rubber",
        "pulp",
        "offset_printing_paper",
        "csi_300",
        "csi_500",
        "csi_1000",
        "sse_50",
        "treasury_bond_2y",
        "treasury_bond_5y",
        "treasury_bond_10y",
        "treasury_bond_30y",
        "crude_oil",
        "low_sulfur_fuel_oil",
        "tsr20_rubber",
        "bonded_copper",
        "containerized_freight_index",
        "industrial_silicon",
        "lithium_carbonate",
        "polysilicon",
        "platinum",
        "palladium",
    }
