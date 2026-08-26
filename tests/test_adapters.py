from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from zixun_v2.adapters.base import CollectRequest
from zixun_v2.adapters.eastmoney import (
    EastmoneyAdapter,
    _comprehensive_listing_url,
    extract_eastmoney_section_headings,
)
from zixun_v2.adapters.http import HttpResponse, is_restricted_response
from zixun_v2.adapters.mysteel import MysteelAdapter
from zixun_v2.adapters.ppi100 import Ppi100Adapter
from zixun_v2.config import FiltersFile, SourceConfig
from zixun_v2.filtering import ContentFilter


class MappingTransport:
    def __init__(self, responses: dict[str, bytes], *, restricted_urls: set[str] | None = None) -> None:
        self.responses = responses
        self.restricted_urls = restricted_urls or set()

    def fetch(self, url: str, *, interval_seconds: float | None = None) -> HttpResponse:
        del interval_seconds
        return HttpResponse(
            url=url,
            status_code=451 if url in self.restricted_urls else 200,
            content=self.responses[url],
            headers={"content-type": "text/html"},
            restricted=url in self.restricted_urls,
        )


class RestrictedTransport:
    def fetch(self, url: str, *, interval_seconds: float | None = None) -> HttpResponse:
        del interval_seconds
        return HttpResponse(
            url=url,
            status_code=403,
            content=b"<html><title>\xe5\xae\x89\xe5\x85\xa8\xe9\xaa\x8c\xe8\xaf\x81</title></html>",
            headers={"content-type": "text/html"},
            restricted=True,
        )


def test_membership_wall_is_restricted_content() -> None:
    page = """
        <div id="content">免费开通 会员登录 手机号码：短信验证码：
        注册为会员，可获得相关产品15天的免费浏览权。若需浏览此条信息，请您致电资讯热线。</div>
    """

    assert is_restricted_response(200, page.encode())


def test_captcha_and_451_responses_are_restricted_content() -> None:
    captcha_page = "<html><title>安全验证</title><body>请完成验证后继续访问</body></html>"

    assert is_restricted_response(200, captcha_page.encode())
    assert is_restricted_response(200, "正在进行安全检查，请稍候...".encode())
    assert is_restricted_response(451, b"request blocked")


def test_ppi100_listing_detail_and_rolling_one_day_cutoff() -> None:
    listing_url = "https://www.100ppi.com/data/dlist--11--1.html"
    second_listing_url = "https://www.100ppi.com/data/dlist--11--2.html"
    current_url = "https://www.100ppi.com/data/detail-20260826-1001.html"
    yesterday_url = "https://www.100ppi.com/data/detail-20260825-1002.html"
    stale_url = "https://www.100ppi.com/data/detail-20260825-1003.html"
    old_url = "https://www.100ppi.com/data/detail-20260824-1004.html"
    detail_template = """
        <html><head><meta name="description" content="详情摘要"></head><body>
          <div class="news-detail">
            <h1>{title}</h1>
            <div class="nd-info">{published} 来源：生意社</div>
            <div class="nd-c">
              <p>1. 这是正文内容，包含价格、库存和产业链信息。</p>
              <p>版权声明：转载前请获得授权。</p>
            </div>
            <div class="related">不应进入正文的相关资讯</div>
          </div>
        </body></html>
    """
    transport = MappingTransport(
        {
            listing_url: f"""
                <ul>
                  <li><a href="/data/dlist-13-11--1.html">钢铁</a>
                    <a href="{current_url}">今天钢铁产业链情报</a><span>2026-08-26</span></li>
                  <li><a href="/data/dlist-13-11--1.html">钢铁</a>
                    <a href="{yesterday_url}">昨日钢铁库存变化</a><span>2026-08-25</span></li>
                  <li><a href="/data/dlist-13-11--1.html">钢铁</a>
                    <a href="{stale_url}">昨日窗口外的旧情报</a><span>2026-08-25</span></li>
                  <li><a href="/data/dlist-13-11--1.html">钢铁</a>
                    <a href="{old_url}">更早的情报</a><span>2026-08-24</span></li>
                </ul>
            """.encode(),
            second_listing_url: f'<ul><li><a href="{old_url}">更早的情报</a>2026-08-24</li></ul>'.encode(),
            current_url: detail_template.format(
                title="今天钢铁产业链情报", published="2026年08月26日 09:00"
            ).encode(),
            yesterday_url: detail_template.format(
                title="昨日钢铁库存变化", published="2026年08月25日 21:00"
            ).encode(),
            stale_url: detail_template.format(
                title="昨日窗口外的旧情报", published="2026年08月25日 19:00"
            ).encode(),
        }
    )
    source = SourceConfig(
        id="ppi100_fixture",
        adapter="ppi100",
        profile="spot_data_listing",
        entry_url="https://www.100ppi.com/data/dlist--11--{page}.html",
        default_commodities=["rebar"],
        commodity_tagging="keyword",
        report_type="data",
    )

    result = Ppi100Adapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=3,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 26, 12, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert result.stats["listing_pages"] == 2
    assert result.stats["listing_items"] == 5
    assert result.stats["detail_pages"] == 3
    assert result.stats["lookback_filtered"] >= 2
    assert [record.title for record in result.records] == ["今天钢铁产业链情报", "昨日钢铁库存变化"]
    assert result.records[0].source_sections == ("钢铁",)
    assert result.records[0].body_text == "1. 这是正文内容，包含价格、库存和产业链信息。"
    assert result.records[0].summary == "详情摘要"
    assert result.records[1].published_at == datetime(2026, 8, 25, 13, tzinfo=UTC)
    assert [snapshot.snapshot_kind for snapshot in result.snapshots] == [
        "listing",
        "detail",
        "detail",
        "listing",
    ]


def test_ppi100_restricted_listing_is_reported() -> None:
    source = SourceConfig(
        id="ppi100_fixture",
        adapter="ppi100",
        profile="spot_data_listing",
        entry_url="https://www.100ppi.com/data/dlist--11--{page}.html",
        default_commodities=["rebar"],
        commodity_tagging="keyword",
        report_type="data",
    )

    result = Ppi100Adapter(RestrictedTransport()).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 26, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert result.records == []
    assert result.stats["restricted_count"] == 1
    assert result.snapshots[0].parse_status == "restricted"


def test_eastmoney_list_detail_and_title_prefilter() -> None:
    listing_url = "https://futures.eastmoney.com/"
    lithium_url = "https://finance.eastmoney.com/a/202608253852525990.html"
    macro_url = "https://finance.eastmoney.com/a/202608253852525722.html"
    lithium_detail = """
        <html><body>
          <span class="title">行情中心</span>
          <div class="contentwrap"><div class="topbox">
            <div class="title">碳酸锂主力合约日内跌幅达4.00%</div>
            <div class="infos"><span class="item">2026年08月25日 10:45</span></div>
          </div><div id="ContentBody">
            碳酸锂主力合约日内跌幅达4.00%，现报153580元/吨。
          </div></div>
        </body></html>
    """.encode()
    transport = MappingTransport(
        {
            listing_url: f"""
                <ul>
                  <li><a href="{macro_url}">国管公积金新政</a></li>
                  <li><a href="{lithium_url}">碳酸锂主力合约日内跌幅达4.00%</a></li>
                </ul>
            """.encode(),
            lithium_url: lithium_detail,
        }
    )
    source = SourceConfig(
        id="eastmoney_fixture",
        adapter="eastmoney",
        profile="futures_homepage",
        entry_url=listing_url,
        default_commodities=["lithium_carbonate"],
        commodity_tagging="keyword",
        report_type="analysis",
        title_include_keywords=["碳酸锂"],
    )

    result = EastmoneyAdapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert result.stats["listing_items"] == 2
    assert result.stats["listing_prefiltered"] == 1
    assert result.stats["detail_pages"] == 1
    assert len(result.records) == 1
    assert result.records[0].title == "碳酸锂主力合约日内跌幅达4.00%"
    assert result.records[0].published_at == datetime(2026, 8, 25, 2, 45, tzinfo=UTC)
    assert result.records[0].body_text.startswith("碳酸锂主力合约")


def test_eastmoney_comprehensive_uses_its_column_api_and_deduplicates_links() -> None:
    entry_url = "https://futures.eastmoney.com/a/czhzx.html"
    first_url = "https://finance.eastmoney.com/a/202608253852525990.html"
    second_url = "https://finance.eastmoney.com/a/202608253852525722.html"
    first_seen_at = datetime(2026, 8, 25, tzinfo=UTC)
    trace = str(int(first_seen_at.timestamp() * 1000))
    page_one = _comprehensive_listing_url(
        column_id="516",
        page_index=1,
        page_size=20,
        trace=trace,
    )
    page_two = _comprehensive_listing_url(
        column_id="516",
        page_index=2,
        page_size=20,
        trace=trace,
    )
    detail = """
        <html><body><div class="contentwrap"><div class="topbox">
          <div class="title">有色/贵金属 | 隔夜内外铜价震荡走高</div>
          <div class="infos"><span class="item">2026年08月25日 10:45</span></div>
        </div><div id="ContentBody"><p>沪 铜 （2610）：</p>综合资讯正文，包含公开市场信息。</div></div></body></html>
    """.encode()
    second_detail = """
        <html><body><div class="contentwrap"><div class="topbox">
          <div class="title">能化 | 成本下滑叠加止盈离场</div>
          <div class="infos"><span class="item">2026年08月25日 11:45</span></div>
        </div><div id="ContentBody"><p>▼PTA</p>综合资讯正文，包含公开市场信息。</div></div></body></html>
    """.encode()
    transport = MappingTransport(
        {
            entry_url: b"<script>var __ColumnId = 516; var __PageSize = 20;</script>",
            page_one: json.dumps(
                {
                    "code": "1",
                    "data": {
                        "list": [
                            {
                                "code": "202608253852525990",
                                "showTime": "2026-08-25 10:45:00",
                                "title": "有色/贵金属 | 隔夜内外铜价震荡走高",
                                "summary": "【沪铜】市场信息与投资逻辑。",
                            }
                        ]
                    },
                },
                ensure_ascii=False,
            ).encode(),
            page_two: json.dumps(
                {
                    "code": "1",
                    "data": {
                        "list": [
                            {
                                "code": "202608253852525990",
                                "showTime": "2026-08-25 10:45:00",
                                "title": "有色/贵金属 | 隔夜内外铜价震荡走高",
                                "summary": "【沪铜】市场信息与投资逻辑。",
                            },
                            {
                                "code": "202608253852525722",
                                "showTime": "2026-08-25 11:45:00",
                                "title": "能化 | 成本下滑叠加止盈离场",
                                "summary": "【PTA】期货市场概览。",
                            },
                        ]
                    },
                },
                ensure_ascii=False,
            ).encode(),
            first_url: detail,
            second_url: second_detail,
        }
    )
    source = SourceConfig(
        id="eastmoney_comprehensive_fixture",
        adapter="eastmoney",
        profile="futures_comprehensive",
        entry_url=entry_url,
        default_commodities=["lithium_carbonate", "copper"],
        commodity_tagging="keyword",
        report_type="analysis",
        max_pages=3,
        require_commodity_match=True,
    )

    result = EastmoneyAdapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=2,
            checkpoint=None,
            first_seen_at=first_seen_at,
            config_hash="test",
        )
    )

    assert result.stats["listing_bootstrap_pages"] == 1
    assert result.stats["listing_pages"] == 2
    assert result.stats["listing_items"] == 3
    assert result.stats.get("listing_prefiltered", 0) == 0
    assert result.stats["detail_pages"] == 2
    assert len(result.records) == 2
    assert {record.title for record in result.records} == {
        "有色/贵金属 | 隔夜内外铜价震荡走高",
        "能化 | 成本下滑叠加止盈离场",
    }
    assert {record.summary for record in result.records} == {"【沪铜】市场信息与投资逻辑。", "【PTA】期货市场概览。"}
    assert result.records[0].section_headings == ("沪铜（2610）：",)
    assert result.records[1].section_headings == ("▼PTA",)
    assert [snapshot.snapshot_kind for snapshot in result.snapshots] == [
        "listing_bootstrap",
        "listing",
        "detail",
        "listing",
        "detail",
    ]


def test_eastmoney_section_headings_exclude_ordinary_prose() -> None:
    html = """
        <div id="ContentBody">
          <p>贵金属：</p>
          <p>沪 铜 （2610）：</p>
          <p>▼PTA</p>
          <p>MSC公布的黄金周空班计划略低于去年水平，纸浆下游包括铜版纸。</p>
        </div>
    """.encode()

    assert extract_eastmoney_section_headings(html) == ("贵金属：", "沪铜（2610）：", "▼PTA")


def test_eastmoney_records_restricted_listing() -> None:
    source = SourceConfig(
        id="eastmoney_fixture",
        adapter="eastmoney",
        profile="futures_homepage",
        entry_url="https://futures.eastmoney.com/",
        default_commodities=["copper"],
        commodity_tagging="keyword",
        report_type="analysis",
    )

    result = EastmoneyAdapter(RestrictedTransport()).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert result.records == []
    assert result.stats["restricted_count"] == 1
    assert result.snapshots[0].parse_status == "restricted"


def test_mysteel_list_and_ai_summary_detail_parsing() -> None:
    listing_url = "https://tks.mysteel.com/datas/article/fixture1.html"
    detail_url = "https://tks.mysteel.com/datas/a/26082512/ABCDEF12.html"
    transport = MappingTransport(
        {
            listing_url: (
                f'<ul><li><a href="{detail_url}">Mysteel铁矿石发运测试</a>2026-08-25 12:06</li></ul>'
            ).encode(),
            detail_url: """
                <html><head><meta name="publish" content="2026-08-25 12:06:00"></head>
                <body><h1 class="article-title">Mysteel铁矿石发运测试</h1>
                <pre class="ai-summary__text">公开 AI 摘要内容</pre>
                <div id="article-content">公开正文内容，包含港口和发运等有效信息。</div></body></html>
            """.encode(),
        }
    )
    source = SourceConfig(
        id="mysteel_fixture",
        adapter="mysteel",
        profile="article_listing",
        entry_url=listing_url,
        default_commodities=["iron_ore"],
        report_type="data",
    )
    result = MysteelAdapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
            config_hash="test",
        )
    )
    assert len(result.records) == 1
    assert result.records[0].summary == "公开 AI 摘要内容"
    assert result.records[0].body_text.startswith("公开正文内容")
    assert result.records[0].published_at == datetime(2026, 8, 25, 4, 6, tzinfo=UTC)


def test_mysteel_restricted_allow_page_uses_complete_ai_summary_as_body() -> None:
    listing_url = "https://tks.mysteel.com/datas/article/fixture1.html"
    detail_url = "https://tks.mysteel.com/datas/a/26082512/ABCDEF12.html"
    summary = "8月25日铁矿石发运量环比增加，澳洲发运回升，巴西发运下降，整体市场运行平稳。"
    transport = MappingTransport(
        {
            listing_url: f'<a href="{detail_url}">Mysteel铁矿石发运测试</a>2026-08-25 12:06'.encode(),
            detail_url: f"""
                <html><head>
                  <meta name="publish" content="2026-08-25 12:06:00">
                  <meta name="allow" content="0">
                </head><body>
                  <h1 class="article-title">Mysteel铁矿石发运测试</h1>
                  <div id="article-content">
                    <div class="ai-summary" id="articleAiSummary" data-ai-content-summary="{summary}">
                      <span class="ai-summary__title">智能摘要</span>
                      <span class="ai-summary__tips">内容由AI生成</span>
                      <pre class="ai-summary__text">{summary}</pre>
                    </div>
                    智能摘要 内容由AI生成
                  </div>
                </body></html>
            """.encode(),
        }
    )
    source = SourceConfig(
        id="mysteel_fixture",
        adapter="mysteel",
        profile="article_listing",
        entry_url=listing_url,
        default_commodities=["iron_ore"],
        report_type="data",
    )

    result = MysteelAdapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert len(result.records) == 1
    assert result.records[0].body_text == summary
    assert result.records[0].summary == summary
    assert result.stats["restricted_count"] == 1
    assert result.stats["restricted_summary_count"] == 1
    assert result.failed_urls == []
    assert result.snapshots[1].parse_status == "restricted"


def test_mysteel_restricted_detail_drops_hard_truncated_ai_summary() -> None:
    listing_url = "https://tks.mysteel.com/datas/article/fixture1.html"
    detail_url = "https://tks.mysteel.com/datas/a/26082512/ABCDEF12.html"
    transport = MappingTransport(
        {
            listing_url: f'<a href="{detail_url}">Mysteel铁矿石发运测试</a>2026-08-25 12:06'.encode(),
            detail_url: """
                <html><head><meta name="allow" content="0"></head><body>
                  <h1 class="article-title">Mysteel铁矿石发运测试</h1>
                  <pre class="ai-summary__text">铁矿石市场运行偏强，预计后续价格或将...</pre>
                  <div id="article-content">智能摘要 内容由AI生成</div>
                </body></html>
            """.encode(),
        }
    )
    source = SourceConfig(
        id="mysteel_fixture",
        adapter="mysteel",
        profile="article_listing",
        entry_url=listing_url,
        default_commodities=["iron_ore"],
        report_type="data",
    )

    result = MysteelAdapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert result.records == []
    assert result.stats["restricted_count"] == 1
    assert any("restricted_summary_unusable" in warning for warning in result.warnings)
    assert result.failed_urls == [detail_url]


def test_mysteel_prefers_content_title_over_navigation_h1_for_source_filtering() -> None:
    listing_url = "https://tks.mysteel.com/datas/article/fixture1.html"
    detail_url = "https://tks.mysteel.com/datas/a/26082512/ABCDEF12.html"
    transport = MappingTransport(
        {
            listing_url: (
                f'<ul><li><a href="{detail_url}">Mysteel铁矿石发运测试</a>2026-08-25 12:06</li></ul>'
            ).encode(),
            detail_url: """
                <html><head><meta name="publish" content="2026-08-25 12:06:00"></head>
                <body><h1 class="logo">铁矿石</h1>
                <h2 class="content-title">Mysteel铁矿石发运测试</h2>
                <pre class="ai-summary__text">公开 AI 摘要内容</pre>
                <div id="article-content">公开正文内容，包含港口和发运等有效信息。</div></body></html>
            """.encode(),
        }
    )
    source = SourceConfig(
        id="mysteel_fixture",
        adapter="mysteel",
        profile="article_listing",
        entry_url=listing_url,
        default_commodities=["iron_ore"],
        report_type="data",
        title_include_keywords=["发运"],
    )
    result = MysteelAdapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert result.records[0].title == "Mysteel铁矿石发运测试"
    filters = FiltersFile.model_validate({"global": {}})
    assert ContentFilter(filters).evaluate(result.records[0], source).accepted


@pytest.mark.parametrize(
    ("source_id", "listing_url", "detail_url", "title", "commodity", "title_keyword"),
    [
        (
            "mysteel_agri_fixture",
            "https://ncp.mysteel.com/article/p-4118-------------1.html",
            "https://ncp.mysteel.com/a/26082516/ABCDEF1234567890.html",
            "Mysteel数据：全国玉米库存统计",
            "corn",
            "玉米",
        ),
        (
            "mysteel_nonferrous_fixture",
            "https://list1.mysteel.com/article/p-4434----0201---------1.html",
            "https://youse.mysteel.com/a/26082516/ABCDEF1234567890.html",
            "Mysteel数据：国内市场电解铜库存统计",
            "copper",
            "铜",
        ),
        (
            "mysteel_newenergy_fixture",
            "https://xny.mysteel.com/article/pa3771aaaaaa1.html",
            "https://xny.mysteel.com/a/26082516/ABCDEF1234567890.html",
            "Mysteel数据：工业硅周度开工率统计",
            "industrial_silicon",
            "工业硅",
        ),
    ],
)
def test_mysteel_module_listing_detail_fixture_and_title_prefilter(
    source_id: str,
    listing_url: str,
    detail_url: str,
    title: str,
    commodity: str,
    title_keyword: str,
) -> None:
    ignored_url = detail_url.replace("ABCDEF1234567890", "1234567890ABCDEF")
    transport = MappingTransport(
        {
            listing_url: f"""
                <ul>
                  <li><a href="{ignored_url}">Mysteel市场宏观资讯</a>2026-08-25 12:06</li>
                  <li><a href="{detail_url}">{title}</a>2026-08-25 12:06</li>
                </ul>
            """.encode(),
            detail_url: f"""
                <html><head><meta name="publish" content="2026-08-25 12:06:00"></head>
                <body><h1 class="article-title">{title}</h1>
                <div id="article-content">公开正文内容，包含库存、产量或开工率等有效信息。</div></body></html>
            """.encode(),
        }
    )
    source = SourceConfig(
        id=source_id,
        adapter="mysteel",
        profile="article_listing",
        entry_url=listing_url,
        default_commodities=[commodity],
        commodity_tagging="keyword",
        report_type="data",
        title_include_keywords=[title_keyword],
    )

    result = MysteelAdapter(transport).collect(
        CollectRequest(
            source=source,
            mode="latest",
            pages=1,
            checkpoint=None,
            first_seen_at=datetime(2026, 8, 25, tzinfo=UTC),
            config_hash="test",
        )
    )

    assert result.stats["listing_items"] == 2
    assert result.stats["listing_prefiltered"] == 1
    assert len(result.records) == 1
    assert result.records[0].title == title
    assert result.records[0].published_at == datetime(2026, 8, 25, 4, 6, tzinfo=UTC)
