# 历史交接记录：来源审计与东方财富异站

> 本文记录历史实施过程。2026-08-26 已从生产配置和数据库中移除 Mysteel、隆众（Oilchem）来源及其资讯、原始快照；下文涉及 Mysteel 的内容仅作历史记录。

## 已完成

- 已从结构配置、来源标签、运行时数据库和原始快照中移除 Mysteel 与隆众（Oilchem）来源及其资讯。
- 相关来源专属任务记录也已清理；保留来源的资讯、任务和快照未受影响。

## 预测与校准接入（2026-08-25）

- `jobs` 增加 `kind=forecast`，与抓取任务共用单并发 Worker、心跳、恢复和事件日志；API 和
  React 研判台均只通过该队列提交、观察任务。
- Worker 以只读方式调用相邻 v1 项目的 `kronos.prediction_3day_json`，Kronos 产物写入
  v2 的 `data/forecasts/<job-id>/`，不会写入 v1 的 `outputs/`、数据库或配置。
- 校准模块只查询 v2 的 `Article` / `ArticleCommodity`，强制 `published_at` 存在且
  `available_at <= forecast_origin`；用预测产物的真实 `target_close_at` 而非自然日做影响映射。
- `config/calibration.yaml` 保存默认回溯窗口和裁剪边界；LLM 用 `OPENAI_API_KEY` + OpenAI
  兼容接口，失败时写出透传原预测的 `calibration.json` 并将任务标为 `partial`。
- v1 的图表渲染器只在成功校准后读取两个 JSON 产物以覆盖同一任务的预测图；图表失败不遮蔽
  校准 JSON。

## 本阶段实施记录（2026-08-25）

- 品种目录已扩展为农产品（大豆、豆粕、豆油、棕榈油、玉米、生猪）、有色（铜、铝、锌、
  铅、镍、锡）和新能源（工业硅、多晶硅、碳酸锂）；新候选来源使用 `keyword_title`，只按
  标题为该来源声明的候选品种打标。
- 新增独立 `EastmoneyAdapter`，只接收
  `finance.eastmoney.com/a/<18位数字>.html`，并从 `.contentwrap .topbox .title`、
  `.infos .item`、`#ContentBody` 分别提取标题、时间和正文。
- 新增 `eastmoney_futures_comprehensive` 来源，入口为用户指定的
  `https://futures.eastmoney.com/a/czhzx.html`。该页的列表由自身栏目接口动态加载；适配器读取
  `__ColumnId` / `__PageSize` 后请求该接口，再跟随其返回的东方财富详情链接，与原有期货首页来源并行，
  初次同步即启用。
- Mysteel 的候选来源仍以 `initially_enabled: false` 同步；本次综合资讯来源已按公开页面审计结果
  以启用状态同步。该标记只影响首次创建，不能覆盖运行时的 UI 启停选择。
- 东方财富期货首页实测发现 75 个合规详情链接，按当前严格标题规则预过滤 64 个；剩余
  11 个详情页均成功解析，标题、发布时间和正文有效率均为 100%。端到端任务
  `d600768c-109e-4e4d-bb3b-a8dbe8c87cb0` 成功更新 11 篇文章和 12 个原始快照，因此
  `eastmoney_futures_commodities` 已启用。
- Mysteel 农产品、两条新能源栏目以及从有色首页“更多”取得的有色列表目前会返回安全
  验证，均保持禁用。新能源开工率栏目曾完成 4/4 的直接解析，但端到端任务
  `5268cf17-7e75-4a2b-a33f-a3adc67d7e18` 随后返回 `restricted`，因此同样保持禁用。
- 有色首页公开可读，已从可见“更多”取得稳定候选列表：
  `https://list1.mysteel.com/article/p-1947----02---------{page}.html`（市场分析）和
  `https://list1.mysteel.com/article/p-4434----0201---------{page}.html`（铜库存）；二者
  已配置为禁用候选，待其列表页在实际 Worker 中稳定公开后再启用。

## 品种主表扩展（2026-08-26）

- `commodities.yaml` 已按国内六家期货交易所的上市期货范围扩展为 88 个品种；每个条目保留
  合约前缀，并在 `aliases` 中加入资讯标题可出现的现货或标的名称。
- `eastmoney_futures_comprehensive` 的 `default_commodities` 与主品种目录一一对应。实际栏目样本中，标题常只写
  “有色/贵金属”“能化”等板块，而同一详情正文可按“沪铜（2610）”“沪铝（2610）”或“▼PTA”“▼MEG”等多个
  品种小标题分段；因此不对列表标题预筛。详情抓取后以 `commodity_tagging: keyword` 从正文、列表摘要和标题归类，
  且 `require_commodity_match: true` 会丢弃无品种命中的泛宏观资讯。
- 苹果期货的别名增加了 Apple/美股语境排除，避免“苹果、谷歌、亚马逊”等股票报道误标为 `AP`；视频、
  营销、区域性噪声和来源排除词仍受全局/来源过滤规则约束。

## 100ppi 现货数据来源（2026-08-26）

- 新增 `ppi100` 适配器和 `ppi100_spot_data` 来源，只读取现货主列表及其
  `/data/detail-YYYYMMDD-ID.html` 详情链接；列表导航、商品导航、相关资讯和正文内商品链接不会递归抓取。
- 详情发布时间强制执行滚动 24 小时窗口，旧页在列表层停止遍历；列表项中的观察行业保存到文章的 `source_sections`，并通过
  `0003_article_source_sections` 迁移写入 SQLite。
- 100ppi 来源默认禁用，因安全检查、授权和正文质量尚未完成生产验收。适配器使用可选的无凭据 Playwright 公共页面渲染器，
  不登录、不提交验证码、不绕过安全检查；缺少浏览器依赖或仍返回检查页时会记录 `browser_render_required` / `restricted`。

## 确定的下一阶段范围

1. 扩展 Mysteel 的三个公开模块：农产品、有色、新能源。
2. 选择 `https://futures.eastmoney.com/` 与其“综合资讯”动态栏目为异站补充来源；不要引入登录、Cookie、代理、验证码或反爬绕过。
3. 其他新来源先以禁用状态同步，完成真实栏目质量审计后再启用；综合资讯来源沿用已验证的
   东方财富详情解析链。

## 已核验的页面线索

- 农产品库存列表：`https://ncp.mysteel.com/article/p-4118-------------{page}.html`
- 新能源供应、库存、开工率列表：
  - `https://xny.mysteel.com/article/pa6973aaaaaa{page}.html`
  - `https://xny.mysteel.com/article/pa6978aaaaaa{page}.html`
  - `https://xny.mysteel.com/article/pa3771aaaaaa{page}.html`
- 有色首页已公开展示铜、铝、铅、锌、锡等库存和产量条目：`https://youse.mysteel.com/`。实施时先从页面可见的“更多”链接取得稳定的列表 URL，不要只靠首页泛抓。
- 东方财富期货首页的资讯链接落到 `https://finance.eastmoney.com/a/<18位数字>.html`。已对一篇公开详情页做过 HTTP 审计：标题在 `.title`，发布时间在 `.infos .item`，正文在 `#ContentBody`。现有通用解析器尚未覆盖这些选择器，因此需要专用 `EastmoneyAdapter` 或有严格回归测试的通用解析器扩展。

## 建议实施顺序

1. 补齐品种目录，再增加来源：不要把整个板块塞进一个虚构的通用期货前缀。农产品至少按豆粕/豆油/棕榈油/玉米/生猪等真实合约划分；有色按铜/铝/锌/铅/镍/锡；新能源至少按工业硅/多晶硅/碳酸锂。
2. 为每个 Mysteel 栏目创建单独 source ID 和精确标题规则。现有 `MysteelAdapter` 已支持 `/a/<日期>/<哈希>.html` 详情 URL，优先复用它。
3. 新建 `EastmoneyAdapter`，只接受 `finance.eastmoney.com/a/<18位数字>.html` 详情链接，解析 `.title`、`.infos .item` 和 `#ContentBody`，并为列表页的非期货宏观新闻设置严格标题关键词。
4. 为 Mysteel 三个模块和东方财富各保留真实的列表、详情、空页/受限页 fixture，覆盖标题、发布时间、正文、去重和 title prefilter。
5. 逐栏目执行 `config validate`、测试和真实抓取审计。仅当列表非空、详情成功率 >= 90%、标题和发布时间有效率 >= 95%、正文或摘要有效率 >= 90% 时才启用。

## 回归命令

```bash
.venv/bin/zixun-v2 config validate
.venv/bin/pytest
.venv/bin/ruff check src tests
.venv/bin/zixun-v2 init
```

运行时验证新来源时，先单独入队并处理一个任务：

```bash
.venv/bin/zixun-v2 crawl enqueue --source <source_id>
.venv/bin/zixun-v2 worker --once
```
