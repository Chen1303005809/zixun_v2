# 境内上市期货品种主表

更新日期：2026-08-26

## 范围与口径

本项目的资讯识别主表覆盖境内六家期货交易所的 **88 个期货品种**：郑商所（27）、大商所（23）、上期所（20）、中金所（8）、上期能源（5）、广期所（5）。期权不另行建模；保留休眠、限交和已公告的新上市品种，以便历史资讯与复市/规则调整资讯仍能正确归类。

“对应现货品种”不是另建一张可交易合约表，而是写入每个期货品种的 `aliases`：既含期货简称，也含常用现货、标的物和产业链称呼。这样一篇只写“现货黄金”或“铁矿到港”的资讯，仍能关联到 `gold` 或 `iron_ore`；同义词并不表示交割标的的法律定义。少数有歧义的别名可通过 `alias_exclusion_contexts` 排除特定邻近语境，例如将 Apple 公司股票与苹果期货区分开。

配置的唯一业务来源是 [`config/commodities.yaml`](../config/commodities.yaml)。`eastmoney_futures_comprehensive` 的范围必须与该文件的全部 `code` 完全相同，测试会阻止两者重新偏离。

## 交易所范围

| 交易所 | 数量 | 纳入的期货代码 |
| --- | ---: | --- |
| 郑州商品交易所（CZCE） | 27 | `sr`, `cf`, `pm`, `wh`, `ri`, `lr`, `jr`, `rm`, `rs`, `oi`, `cy`, `ap`, `cj`, `pk`, `zc`, `ta`, `ma`, `fg`, `sf`, `sm`, `ur`, `sa`, `pf`, `px`, `sh`, `pr`, `pl` |
| 大连商品交易所（DCE） | 23 | `c`, `cs`, `a`, `b`, `m`, `y`, `p`, `fb`, `bb`, `jd`, `rr`, `lh`, `lg`, `l`, `v`, `pp`, `j`, `jm`, `i`, `eg`, `eb`, `pg`, `bz` |
| 上海期货交易所（SHFE） | 20 | `cu`, `al`, `zn`, `pb`, `ni`, `sn`, `ao`, `ad`, `au`, `ag`, `rb`, `wr`, `hc`, `ss`, `fu`, `bu`, `br`, `ru`, `sp`, `op` |
| 中国金融期货交易所（CFFEX） | 8 | `if`, `ic`, `im`, `ih`, `ts`, `tf`, `t`, `tl` |
| 上海国际能源交易中心（INE） | 5 | `sc`, `lu`, `nr`, `bc`, `ec` |
| 广州期货交易所（GFEX） | 5 | `si`, `lc`, `ps`, `pt`, `pd` |

## 官方交叉核验

- [郑商所高质量发展报告](https://www.czce.com.cn/cn/content_file/gyjys/qhscyjcs/cgxc/2026/4/077939e9d8fc4ad088cd76a52ed8d3a0.pdf)列出了其品种体系，并覆盖瓶片、丙烯等新增品种。
- [大商所纯苯期货和期权上市报道](https://www.dce.com.cn/qhxy/file/2025-08-05/17543892971982c9a882b9879b789653019879c0382e003d.pdf)确认纯苯期货于 2025-07-08 挂牌，代码为 `BZ`。
- [上期所产品规则页面](https://www.shfe.com.cn/regulation/exchangerules/productrules/)与[上期所主页产品列表](https://www.shfe.com.cn/)用于核对有色、贵金属、黑色和能源品种。
- [中金所产品页面](https://www.cffex.com.cn/cp/)列出四个股指期货与 2、5、10、30 年期国债期货。
- [上期能源简介](https://www.ine.cn/about/simintro/)列出原油、低硫燃料油、20 号胶、国际铜和集运指数（欧线）五个期货品种。
- [广期所商品页面](https://www.gfex.com.cn/gfex/sspzb/sspz.shtml)列出工业硅、碳酸锂、多晶硅、铂和钯期货。

## 抓取规则

东方财富“综合资讯”来源不再维护一份容易遗漏的静态标题关键词副本。它以
[`czhzx.html`](https://futures.eastmoney.com/a/czhzx.html) 的动态栏目接口为唯一列表来源。页面实测表明，列表标题常只写事件或板块；而详情正文会按“沪铜（2610）”“沪铝（2610）”或“▼PTA”等品种小标题分段。因此它会抓取该栏目返回的全部详情页，再从标题、列表摘要和这些正文小标题按主表 `aliases` 归类，不把普通正文里的背景词直接作为品种证据。

全品种覆盖不取消质量门槛：营销、课程、直播等全局排除词照常生效；`require_commodity_match: true` 会拒绝标题、栏目摘要和正文品种小标题完全没有任何品种/现货别名的泛宏观文章。这样保留正文中的品种小标题，也不会把无关资讯强行归属到某个品种。

## 维护规则

交易所新增、暂停或恢复某品种时，先更新 `config/commodities.yaml` 中的品种和别名，再同步更新本文档的代码清单，并运行：

```bash
.venv/bin/zixun-v2 config validate
.venv/bin/pytest
```

`tests/test_config_sync.py` 会验证 88 个代码的完整集合，以及东方财富综合资讯的配置范围与主表一致。
