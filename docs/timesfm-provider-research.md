# TimesFM 接入预测模型 Provider 调研

调研日期：2026-09-07。

## 结论

**技术上可以接入，但不能作为现有实现的即插即用替换；并且 TimesFM 3.0 的默认
预训练权重不能用于商业或生产环境。**

建议把接入分成两个选项：

1. `timesfm-3.0` 仅作为受控的研究/离线回测 provider，默认禁用且不得进入生产任务；
2. 若需要生产候选，先验证权重许可证为 Apache-2.0 的 TimesFM 2.5，并以“单一
   close 序列”方案和 Kronos 做同一批滚动回测，再决定是否上线。

不要直接把 TimesFM 3.0 的默认 Hugging Face checkpoint 接到正式预测服务。Google
明确说明：代码是 Apache-2.0，但 3.0 权重采用独立的非商业许可证，只允许非商业、
非生产使用；2.5 及以前的权重才仍为 Apache-2.0。

来源：[TimesFM 官方 README](https://github.com/google-research/timesfm#license-notice-for-pretrained-weights)、[TimesFM 3.0 官方模型卡](https://huggingface.co/google/timesfm-3.0-pytorch)。

## TimesFM 的当前状态

| 项目 | TimesFM 3.0 | 对本项目的含义 |
| --- | --- | --- |
| 当前开源模型 | PyTorch、约 0.3B 参数、F32 权重 | 单份权重的理论下限约 1.2 GiB；应在目标 CPU/GPU 上实测冷启动、峰值内存和 21 根 K 线延迟。 |
| 推理 API | `timesfm3.TimesFM3Evaluator` / `TimesFM3Forecaster`；输入可为一维或多变量 NumPy 数组，`horizon` 可直接设为 21 | 现有固定 21 根 K 线视界可直接映射。实现会将内部 64 步 patch 推理结果裁回请求视界。 |
| 不确定性输出 | 中位数点预测和 0.1 到 0.9 的九个分位数 | 可以直接提供 p10/p50/p90；不能把它误称为 Kronos 的 100 条采样路径。 |
| 输入能力 | 原生单变量、多变量，以及过去/过去加未来协变量 | 可把 close 作为最小可行输入；若利用日历等“已知未来”特征，需单独生成未来协变量，不能填入未来 OHLCV。 |
| 运行依赖 | Python >= 3.10，`numpy>=1.26.4`，`timesfm[torch]` 需要 `torch>=2.0` | 当前 v2 的 Python 3.12、Torch 2.13、NumPy 2.5 满足声明的版本范围。 |
| 设备与缓存 | `ModelConfig` 支持 `device`、`cache_dir`、`revision`、`local_files_only` | 可以沿用本地缓存和离线启动模式；但当前项目的 `kronos_device="auto"` 不能原样传入，应解析为实际的 `cuda`、`cpu`（MPS 需单独冒烟验证）。 |
| 许可证 | 默认 3.0 权重为 `timesfm-non-commercial-license-v1.0` | 是生产接入的阻断项，不是纯技术风险。 |

官方资料：

- [README：3.0 的多变量/协变量、调用示例和 2.5 能力](https://github.com/google-research/timesfm#timesfm)
- [PyPI：3.0.1、Python 版本和 Torch extra](https://pypi.org/project/timesfm/)
- [3.0 Forecaster 源码：设备、缓存、上下文与预测输出](https://github.com/google-research/timesfm/blob/master/src/timesfm3/timesfm3_forecaster.py)
- [3.0 模型卡：参数量、F32 与量化信息](https://huggingface.co/google/timesfm-3.0-pytorch)

## 当前 v2 的接入面

仓库中没有 `ForecastProvider`、`ModelProvider` 或等价的通用模型抽象；“provider”目前
指行情 K 线来源，而预测模型是 Kronos 专用实现。

具体耦合点如下：

- `forecast.run_prediction()` 固定启动 `kronos_live_forecast.py`，并传入
  `settings.kronos_device`；
- Worker 的状态事件和完成消息也固定写为 Kronos；
- Kronos bridge 把 OHLCVA 六维采样路径、p10/p50/p90 和由样本计算的三日上涨概率写入
  顶层 `kronos` JSON 节点；
- 校准读取器硬性要求这个 `kronos` 节点和三个 `dayN_up_probability` 字段。

相关本地代码：

- [`src/zixun_v2/forecast.py`](../src/zixun_v2/forecast.py) 的 `run_prediction`
- [`src/zixun_v2/jobs.py`](../src/zixun_v2/jobs.py) 的 `_execute_forecast`
- [`src/zixun_v2/kronos_live_forecast.py`](../src/zixun_v2/kronos_live_forecast.py) 的产物生成
- [`src/zixun_v2/calibration.py`](../src/zixun_v2/calibration.py) 的 `load_forecast`
- [`src/zixun_v2/settings.py`](../src/zixun_v2/settings.py) 的 Kronos 专属配置

因此，直接新增一个脚本并替换桥接文件会让校准、图表、历史产物读取和任务观测出现隐性
不兼容；正确做法是先抽出模型输入和产物契约。

## 数据与语义的适配判断

现有 Kronos 模型使用 256 根上下文、OHLCVA 六维特征、时间特征和 100 条随机采样路径；
TimesFM 的最小可行接入应首先只预测 `close`：

```text
K 线 payload
  -> 已验证、按时间排序的 bars
  -> close[过去 N 根] + 既有的 21 个 target 时间槽
  -> TimesFM(horizon=21, return_quantiles=True)
  -> close 的 p10 / p50 / p90 + 21 个时间槽 + 三个校准端点
```

这有几个不可省略的差异：

1. **OHLCVA 不是已知未来协变量。** 不能把未来的 open/high/low/volume/amount 当作
   TimesFM 的 past-and-future covariate 传入，否则会造成未来信息泄漏。对于 3.0，可研究
   加入由交易日历生成的小时、星期等未来已知协变量；对于生产候选 2.5，应先采用 close
   单变量基线。README 将 3.0 的“原生多变量 + 协变量”列为新能力，而 2.5 的协变量是
   XReg 路线；把二者当作相同接口并不安全。
2. **上涨概率需要新定义。** 当前值来自采样路径中收益率大于零的频率。TimesFM 的公开
   API 给出的是分位数，不是样本。可基于分位数 CDF 插值得到 `P(close > origin_close)`，
   但产物必须标注 `probability_source=quantile_interpolation`，并对 Brier score 单独回测；
   不应伪装成模型原生概率。
3. **交易时段仍由 v2 负责。** TimesFM 的输入按等间隔步骤处理；现有的 21 个目标 K 线
   时间槽、夜盘和节假日边界仍应继续由本项目生成，再将预测值按索引对齐。这是避免时段
   偏移的关键。
4. **量化分位数可直接复用。** 使用 0.1、0.5、0.9 三个输出构造图表和区间；不生成
   虚假的 OHLCVA 六维路径。

## 推荐的改造顺序

### 1. 先建立通用契约（不改变现有默认行为）

新增例如 `forecast_providers/`，定义：

```python
class ForecastModelProvider(Protocol):
    provider_id: str
    model_version: str

    def predict(self, request: ForecastRequest) -> ForecastResult: ...
```

`ForecastRequest` 包含已验证的历史 bars、contract、预测起点、21 个 target 时间槽和
artifact 目录；`ForecastResult` 至少包含：模型标识和版本、origin close、预测 close 的
p10/p50/p90、各 target timestamp、三段校准端点、概率及其来源、可审计的配置/缓存信息。

将当前 Kronos bridge 包装成 `KronosProvider`，使默认 `provider_id=kronos` 时得到与当前
产物等价的结果。先用现有测试锁住它，避免此次重构改变线上输出。

### 2. 泛化产物与读取器

产物中新增版本化的通用节点，例如 `model` 和 `prediction`；读取器先读新节点，再兼容
旧的 `kronos` 节点。图表标题、CSV 列名和 Worker 事件应读取 `provider_id`，而非硬编码
Kronos。这样历史任务仍可回放，TimesFM 也无需伪造 Kronos JSON。

### 3. 添加 TimesFM provider

- 生产候选的依赖、checkpoint、revision 和 cache 目录必须明确 pin 住；不要使用无版本
  默认下载。
- 为研究版 3.0 增加显式 `research_only` 开关，并在启动/任务事件中拒绝 production 模式。
- 先实现单 close 序列 + 21 步 + quantiles；在不使用未来未知数据的前提下，再实验 3.0
  的日历协变量或多变量设计。
- 延续当前子进程桥接模式可保留超时、日志隔离和 GPU 内存回收边界；也可在 provider
  抽象完成后再评估进程内常驻模型的冷启动优化。

### 4. 通过滚动回测决定是否启用

按品种、合约、日盘/夜盘和市场阶段做 point-in-time 滚动回测，两个 provider 使用完全
相同的 K 线截点、21 根视界和 target 时间槽。最低比较指标：

- 第 7、14、21 根端点的 close MAE/SMAPE 与方向准确率；
- p10--p90 区间覆盖率和区间宽度；
- 上涨概率的 Brier score（TimesFM 为插值概率时必须单列）；
- 冷/热缓存延迟、峰值内存、失败率和权重下载/离线启动行为。

只有在每个关键品种、尤其回测留出期都不显著劣于 Kronos，并且许可证与资源约束均满足时，
才让它成为可选生产 provider。

## 最终决策建议

- **想马上做生产接入：暂缓 TimesFM 3.0。** 它的默认权重许可证不允许。
- **想验证预测效果：可以。** 先做 provider 抽象和不出生产的 TimesFM 3.0 回测 adapter；
  这也会为未来合法模型留出接入点。
- **想找可上线的本地候选：优先核验并 pin TimesFM 2.5 的 Apache-2.0 checkpoint，先做
  close 单变量对照实验。** 不要因为 3.0 的基准成绩就假设它在中国商品小时 K 线上优于
  已有的金融 OHLCVA 模型。

本次调研未安装新依赖、未下载模型权重，也未改动预测运行逻辑。
