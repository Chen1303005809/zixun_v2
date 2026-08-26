# zixun_v2

本项目从空 SQLite 数据库开始，采集公开的大宗商品资讯，并通过 FastAPI、单并发 Worker
和 React 研判台提供本机浏览与调度。v2 不迁移或修改 v1 数据库；预测任务会以只读方式调用
v1 已验证的 Kronos 入口与 K 线文件，而资讯检索、LLM 校准和所有新产物均归 v2 管理。

## 快速开始

要求：Python 3.12。

```bash
cd /Users/eurus/Code/zixun_v2
python3.12 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
cd frontend && npm install && npm run build && cd ..
.venv/bin/zixun-v2 config validate
.venv/bin/zixun-v2 init
./scripts/dev.sh
```

启动后：

- 研判台（开发）：<http://127.0.0.1:5173/overview>
- 研判台（构建后由 FastAPI 同源托管）：<http://127.0.0.1:8000/overview>
- API 文档：<http://127.0.0.1:8000/docs>

`scripts/dev.sh` 在 `127.0.0.1` 上启动 API、Worker 和 Vite；按 Ctrl-C 会停止这三个进程。
首次安装不会启用任何调度。

## 架构

```text
YAML  ──同步──> SQLite (WAL) <──HTTP── React 研判台
                      ▲
                      │
                  FastAPI
                      ▲
                      │
                单并发 Worker
                      ▲
                      │
      东方财富 / 100ppi / Fixture SourceAdapter
                      │
                      └── v1 Kronos（只读 K 线 + 预测运行环境）
```

`React` 只调用 `/api/v1`，不读取 SQLite、YAML，也不启动子进程。所有站点细节被
封装在 `SourceAdapter.collect()` 后：列表、分页、详情、受限页检测、重试和限速都不会泄漏
到入库、任务或 UI 层。预测也由同一个 Worker 执行，页面只负责入队和查看结果。

## 常用命令

```bash
# 严格检查 YAML（重复 ID、未知字段、未知 Adapter / 品种都会失败）
.venv/bin/zixun-v2 config validate

# 应用 Alembic 迁移
.venv/bin/zixun-v2 db upgrade

# 同步结构配置并初始化数据库
.venv/bin/zixun-v2 init

# 入队。省略 --source 会针对所有已启用来源创建一个任务。
.venv/bin/zixun-v2 crawl enqueue --source eastmoney_futures_commodities
.venv/bin/zixun-v2 crawl enqueue --source eastmoney_futures_comprehensive
.venv/bin/zixun-v2 crawl enqueue

# 处理一个任务或保持运行
.venv/bin/zixun-v2 worker --once
.venv/bin/zixun-v2 worker

# 列出可预测合约，并入队“预测 + v2 资讯校准”任务
.venv/bin/zixun-v2 forecast contracts
.venv/bin/zixun-v2 forecast enqueue --contract rb2609
# 只执行 Kronos 预测，不调用 LLM 校准
.venv/bin/zixun-v2 forecast enqueue --contract rb2609 --without-calibration

# 仅在明确要求时清理原始页面
.venv/bin/zixun-v2 raw prune --before 2026-01-01T00:00:00+00:00
```

## 配置与运行时状态

- `config/commodities.yaml`：标准品种、现货/标的别名、板块和期货前缀。当前覆盖六家境内交易所的 88 个上市期货品种。
- `config/sources.yaml`：来源、Adapter、入口、默认品种、栏目过滤、限速和最大页数。
- `config/source_labels.yaml`：来源代码与中文显示名称的对照表；代码用于接口、筛选和任务，名称用于界面展示。
- `config/filters.yaml`：全局与来源级过滤规则。
- `config/calibration.yaml`：资讯回溯窗口、LLM 接口与温和校准边界。

YAML 是结构配置的唯一真源。同步时会更新配置快照及 `config_hash`，但保留来源的
`enabled`、检查点、调度和健康状态。YAML 中移除的来源会被标为未配置并自动禁用，历史
文章不会删除。`initially_enabled: false` 只影响首次同步新来源时的默认启停状态，之后 UI
对 `enabled` 的修改仍会保留。

混合栏目可设置 `commodity_tagging: keyword_title`：只在标题中匹配该来源声明的候选品种，
避免正文的背景引用把一篇文章误标为多个不相关品种。

`eastmoney_futures_comprehensive` 直接以
[`czhzx.html`](https://futures.eastmoney.com/a/czhzx.html) 为入口。该页面的可见列表由自身的动态栏目接口加载：
适配器先读取栏目 ID 与页大小，再请求该栏目返回的真实列表和它给出的东方财富详情页。列表标题常只写事件或
板块，因此不会按标题预筛；所有列表详情会用 `commodity_tagging: keyword` 从正文品种小标题、列表摘要和标题中识别主表
别名。`require_commodity_match: true` 只在详情解析后丢弃标题、栏目摘要和正文品种小标题均无期货/现货命中的泛宏观文章。该来源的
品种范围必须与主品种目录完全一致；新增品种不需要在第二份东方财富关键词清单中手工补录。

在 UI 的“任务”页，点击“立即运行全部启用来源”会入队一轮最新抓取；它等同于不带
`--source` 的 `crawl enqueue` 命令。任务页只局部刷新任务列表，不会跳回首页。

当前结构配置保留 100ppi 与东方财富期货来源；东方财富同时保留期货首页流与“综合资讯”动态栏目流，后者从
`https://futures.eastmoney.com/a/czhzx.html` 读取栏目配置和真实列表，并覆盖完整主品种目录。来源经过真实任务
验证后才会启用，详情见 [HANDOFF.md](HANDOFF.md)。

100ppi 的 `ppi100_spot_data` 适配器只跟随
`https://www.100ppi.com/data/dlist--11--{page}.html` 主列表中的
`/data/detail-YYYYMMDD-ID.html` 链接，并在详情发布时间上强制滚动 24 小时窗口；行业栏目会作为文章的
`source_sections` 保存。该来源初始禁用，且使用可选的公开页面 Playwright 渲染器处理站点安全检查：启用前需完成授权、
真实网络质量验收，并安装 `.[browser]` 及 Chromium。适配器不使用登录、验证码或任何绕过逻辑。

每个新栏目都必须先完成公开可访问与解析质量审计，再写入运行配置；不满足质量门槛的来源保持移除或禁用状态。

## 数据语义

所有时间以 UTC 存库、接口带时区输出，UI 按 Asia/Shanghai 呈现：

- `published_at`：网页声明的发布时间。
- `first_seen_at`：系统实际第一次看到文章的时间。
- `available_at = max(published_at, first_seen_at)`；无发布时间时等于 `first_seen_at`。
- 回填文章仍以真实 `first_seen_at` 为可用时间，绝不伪造历史可用性。

来源内按 identity key 去重；跨来源相同的精确内容指纹会归入 `duplicate_of_id`。默认查询
隐藏跨来源精确重复项。每次列表页和详情页响应都会以 SHA-256 内容寻址、gzip 保存至
`data/raw/`；相同内容只保留一份并累计抓取次数，内容变化保留新版本。

SQLite 启用 WAL、foreign keys、busy timeout 和 FTS5 `trigram` 全文检索。

## 三日预测与资讯校准

在 UI 的“预测”页选择合约后，或用 `forecast enqueue` 命令入队。Worker 会按顺序完成：

1. 在配置的 v1 Kronos 环境中，从本地 provider JSON 生成三日预测产物；
2. 读取 v2 SQLite 中与合约品种匹配的资讯；
3. 只保留 `published_at` 存在且 `available_at <= forecast_origin` 的资讯，并按真实
   `target_close_at` 判断每条资讯可影响的端点；
4. 调用 OpenAI 兼容 LLM 进行研判，再将单日概率偏移裁剪到 ±10pp、收益率偏移裁剪到 ±1.5%；
5. 写入 `data/forecasts/<任务 ID>/forecast_result.json`、`calibration.json` 和图表。

没有可用资讯是成功但跳过校准的结果；LLM 未配置、网络失败或返回非法结构时保留并写出原始
预测值，任务标为 `partial`，不会伪造校准。校准从不读取 v1 的资讯库。

默认桥接路径是相邻的 `/Users/eurus/Code/zixun`：其 `.venv/bin/python` 和 `kline_data/`
仅被读取。其他机器可在 `.env` 中设置 `ZIXUN_FORECAST_PROJECT_DIR`、
`ZIXUN_FORECAST_PYTHON` 与 `ZIXUN_KLINE_DIR`；LLM 密钥只通过 `OPENAI_API_KEY` 提供。
`CALIBRATION_*`（例如 `CALIBRATION_MODEL`、`CALIBRATION_LOOKBACK_DAYS`）可覆盖
`config/calibration.yaml` 的运行参数。

## API 摘要

根路径为 `/api/v1`：

- `GET /health`、`GET /overview`、`GET /commodities`、`GET /sources`
- `PATCH /sources/{id}`（仅 `enabled`）
- `POST /crawl-runs`、`GET /jobs`、`GET /jobs/{id}`、`GET /jobs/{id}/events`
- `GET /forecast-contracts`、`GET/POST /forecast-runs`、
  `GET /forecast-runs/{id}`、`GET /forecast-runs/{id}/result`、`GET /forecast-runs/{id}/plot`
- `GET /articles`、`GET /articles/facets`、`GET /articles/{id}`
- `GET/POST/PATCH/DELETE /schedules`

分页统一返回 `items/page/page_size/total`。错误统一为：

```json
{"error": {"code": "job_conflict", "message": "…", "details": {}}}
```

Worker 每 10 秒写心跳，启动时会将超过 90 秒无心跳的任务重排一次；第二次中断才标记
`worker_lost`。每域请求间隔至少两秒，20 秒超时，网络请求最多三次重试，任务级瞬时错误
额外重试一次。调度使用 cron + `Asia/Shanghai`，每 30 秒检查并以唯一调度时点防重。

## 添加来源或品种

1. 在 `commodities.yaml` 添加品种（代码、中文名、别名、板块、期货前缀）。
2. 在 `sources.yaml` 添加具有唯一 ID 的来源，并引用现有 Adapter 与品种代码。
3. 若站点结构不同，实现 `src/zixun_v2/adapters/` 中的 `SourceAdapter`，再在
   `AdapterRegistry` 注册它。
4. 为列表页、详情页、空页面和受限页面增加 fixture 及测试。
5. 运行 `config validate`、测试和真实栏目审计，再启用来源。

上线某个新栏目之前，需确认公开可访问、列表非空、详情成功率不低于 90%、标题与发布时间
有效率不低于 95%、正文或摘要有效率不低于 90%。不满足时应保持禁用并修复 Adapter，而
不是把零解析当作成功。

## 备份与排障

先停止 API/Worker，再复制 `data/zixun_v2.db`、`data/zixun_v2.db-wal`（若存在）和
`data/raw/`。若研判台显示“后端离线”，检查 API 的 `/api/v1/health` 与 Worker 的任务事件。
`parse_empty`、`restricted`、超时和 DOM 变化都会在任务和来源健康状态中可见，不能作为
绿色成功处理。`no_matching_articles` 表示列表和解析正常，但当前页面没有命中该来源的
栏目级标题规则，不是解析故障。
