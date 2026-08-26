from __future__ import annotations

from zixun_v2.adapters.base import CollectedRecord
from zixun_v2.classification import CommodityClassifier
from zixun_v2.config import CommodityConfig, SourceConfig


def test_keyword_tagging_does_not_apply_every_source_candidate() -> None:
    commodities = (
        CommodityConfig(
            code="copper",
            name="铜",
            aliases=["铜", "沪铜"],
            sector="有色",
            futures_prefix="cu",
        ),
        CommodityConfig(
            code="lithium_carbonate",
            name="碳酸锂",
            aliases=["碳酸锂", "锂盐"],
            sector="新能源",
            futures_prefix="lc",
        ),
    )
    source = SourceConfig(
        id="mixed_listing",
        adapter="fixture",
        profile="test",
        entry_url="https://example.test/list",
        default_commodities=["copper", "lithium_carbonate"],
        commodity_tagging="keyword",
        report_type="analysis",
    )
    record = CollectedRecord(
        identity_key="one",
        canonical_url="https://example.test/a/one",
        title="碳酸锂主力合约日内走弱",
        body_text="碳酸锂现货库存和供给情况仍在变化。",
    )

    tags = CommodityClassifier(commodities).classify(record, source)

    assert [(tag.code, tag.basis) for tag in tags] == [("lithium_carbonate", "keyword")]


def test_keyword_title_tagging_ignores_other_commodities_mentioned_only_in_body() -> None:
    commodities = (
        CommodityConfig(
            code="copper",
            name="铜",
            aliases=["铜", "沪铜"],
            sector="有色",
            futures_prefix="cu",
        ),
        CommodityConfig(
            code="polysilicon",
            name="多晶硅",
            aliases=["多晶硅", "硅料"],
            sector="新能源",
            futures_prefix="ps",
        ),
    )
    source = SourceConfig(
        id="mixed_listing_title_only",
        adapter="fixture",
        profile="test",
        entry_url="https://example.test/list",
        default_commodities=["copper", "polysilicon"],
        commodity_tagging="keyword_title",
        report_type="analysis",
    )
    record = CollectedRecord(
        identity_key="two",
        canonical_url="https://example.test/a/two",
        title="多晶硅供应边际改善",
        body_text="正文同时引用了铜价作为其他市场的背景信息。",
    )

    tags = CommodityClassifier(commodities).classify(record, source)

    assert [(tag.code, tag.basis) for tag in tags] == [("polysilicon", "keyword")]


def test_alias_context_exclusions_distinguish_apple_stock_from_apple_futures() -> None:
    commodities = (
        CommodityConfig(
            code="apple",
            name="苹果",
            aliases=["苹果", "红富士苹果"],
            alias_exclusion_contexts={"苹果": ["谷歌", "亚马逊", "微软", "特斯拉", "iPhone"]},
            sector="农产品",
            futures_prefix="ap",
        ),
    )
    source = SourceConfig(
        id="eastmoney_comprehensive",
        adapter="fixture",
        profile="test",
        entry_url="https://example.test/list",
        default_commodities=["apple"],
        commodity_tagging="keyword",
        report_type="analysis",
    )
    classifier = CommodityClassifier(commodities)

    stock_record = CollectedRecord(
        identity_key="apple-stock",
        canonical_url="https://example.test/a/apple-stock",
        title="海外科技股盘点",
        body_text="苹果、谷歌和亚马逊小幅收跌。",
    )
    futures_record = CollectedRecord(
        identity_key="apple-futures",
        canonical_url="https://example.test/a/apple-futures",
        title="农产品板块盘点",
        body_text="红富士苹果现货报价上调，产区走货改善。",
    )

    assert classifier.classify(stock_record, source) == []
    assert [(tag.code, tag.basis) for tag in classifier.classify(futures_record, source)] == [
        ("apple", "keyword")
    ]


def test_comprehensive_tagging_uses_titles_summaries_and_section_headings() -> None:
    commodities = (
        CommodityConfig(
            code="containerized_freight_index",
            name="航运指数（欧线）",
            aliases=["集运", "欧线"],
            sector="航运",
            futures_prefix="ec",
        ),
        CommodityConfig(
            code="copper",
            name="铜",
            aliases=["铜", "沪铜"],
            alias_exclusion_contexts={"铜": ["铜版纸"]},
            sector="有色",
            futures_prefix="cu",
        ),
        CommodityConfig(
            code="crude_oil",
            name="原油",
            aliases=["原油"],
            sector="能源化工",
            futures_prefix="sc",
        ),
        CommodityConfig(
            code="gold",
            name="黄金",
            aliases=["黄金"],
            alias_exclusion_contexts={"黄金": ["黄金周"]},
            sector="贵金属",
            futures_prefix="au",
        ),
        CommodityConfig(
            code="silver",
            name="白银",
            aliases=["白银"],
            sector="贵金属",
            futures_prefix="ag",
        ),
        CommodityConfig(
            code="pulp",
            name="纸浆",
            aliases=["纸浆"],
            sector="林木纸业",
            futures_prefix="sp",
        ),
    )
    source = SourceConfig(
        id="eastmoney_comprehensive",
        adapter="fixture",
        profile="futures_comprehensive",
        entry_url="https://example.test/list",
        default_commodities=[item.code for item in commodities],
        commodity_tagging="keyword",
        report_type="analysis",
    )
    record = CollectedRecord(
        identity_key="structured",
        canonical_url="https://example.test/a/structured",
        title="集运 | 中东地缘局势未定",
        summary="航司推进谨慎，复航节奏不会过快。",
        section_headings=("贵金属：", "沪铜（2610）：", "▼纸浆"),
        body_text="原油回落，MSC公布黄金周空班计划，纸浆下游包括铜版纸。",
    )

    tags = CommodityClassifier(commodities).classify(record, source)

    assert [(tag.code, tag.basis) for tag in tags] == [
        ("containerized_freight_index", "keyword"),
        ("copper", "keyword"),
        ("gold", "section_heading"),
        ("pulp", "keyword"),
        ("silver", "section_heading"),
    ]
