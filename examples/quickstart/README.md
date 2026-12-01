# Quickstart：三条可直接跑通的示例

本目录是仓库内置的最小可运行示例，题目来自原始 Smoke12 测试集的**前三道题**。下载仓库、装好 Python 与 Codex / Claude、配置 Judge 网关和模型后，一条命令即可跑完整链路，不需要再额外准备题集或评分资产。

## 三条题目

| 示例 | task_id | 题目 | 题型 | 被测平台 |
| --- | --- | --- | --- | --- |
| 1 | `LEG-017` | 恒生电子最新股价 | 实时行情查询 | Codex + Claude |
| 2 | `LEG-019` | 招商轮船 601872 分红历史（现金分红、派息、历年） | 公司行动查询 | Codex + Claude |
| 3 | `LEG-027` | 按最近一个完整交易日收盘数据，筛选 A 股中滚动市盈率大于 0 且低于 20 倍的股票，剔除 ST、停牌及数据缺失标的，并说明结果是否截断 | 全市场筛选 | Codex + Claude |

三题合计 **3 题 × 2 平台 = 6 格**，每格都走完整流程：

```text
题集读取 → trace 采集 → 自动补跑 → 评分资产编译
        → 双评委 LLM Judge → Layer 1B 盲比
        → 过程质量与准入检查 → Excel / HTML 报告
```

## 需要哪些文件

不需要把原始 12 题 Excel 整个放进仓库。本目录只保留三题所需的两个部分：

| 路径 | 作用 |
| --- | --- |
| `testset/smoke3.xlsx` | 裁剪后的三题工作簿：3 题总览、通用评分规则、3 题技术指标、三张题卡 |
| `scoring-assets/01_FROZEN_ASSET/` | 三题最小冻结评分资产：`config/`、`assets/LEG-017`、`assets/LEG-019`、`assets/LEG-027`、`runtime/` 规则引擎 |

- 题面、题型与交付要求在 `smoke3.xlsx` 的题卡页。
- 正式评分规则、Gold 对照与 HardGate 在 `01_FROZEN_ASSET`。
- 评测引擎只读这两处，因此下载仓库即可复现，不需要原始完整测试集。

### 这些文件是怎么生成的

由 `examples/build_quickstart_assets.py` 从原始测试集和完整评分资产裁剪生成。源路径全部通过命令行传入，脚本里没有任何本机绝对路径：

```powershell
python examples/build_quickstart_assets.py `
  --source-workbook "path\to\Smoke12.xlsx" `
  --source-assets "path\to\01_FROZEN_ASSET" `
  --out examples\quickstart
```

## 一条命令跑出三条结果

前置条件：

1. Python 3.11+，已在仓库根目录执行 `pip install -e .`；
2. `codex` 与 `claude` 已安装并登录，当前终端可直接执行；
3. Judge 网关、模型与 API Key 已配置（见下一节）。

```powershell
$env:HARNESS_EVAL_API_KEY = "your-api-key"
python -m eval_suite quickstart
```

`quickstart` 默认等价于：

```text
all --select 1,2,3 --agents Codex,Claude --no-gold --gold-source none --timeout 1800
```

仓库根目录的 `harness_config.toml` 已把题集和评分资产指向本目录，无需再改路径。只安装了一个平台时：

```powershell
python -m eval_suite quickstart --agents Codex
python -m eval_suite quickstart --agents Claude
```

没有 Judge 凭证、只想先验证链路时，可以加 `--mock-judge`；此时结果不可用于正式发布。

## 输入

| 输入 | 来源 |
| --- | --- |
| 题集 | `examples/quickstart/testset/smoke3.xlsx`（默认已配置） |
| 评分资产 | `examples/quickstart/scoring-assets/01_FROZEN_ASSET`（默认已配置） |
| Agent 作答 | 本机 Codex CLI 与 Claude Code 实际运行结果 |
| Judge | `[llm] base_url` + `[[judge.models]]` / `[[comparison.models]]` + `HARNESS_EVAL_API_KEY` |

## 输出

终端会直接打印三题 × Codex / Claude 的 P1 分数表。每批产物位于 `eval_out/<批次>/`：

```text
eval_out/<批次>/
├── 01_traces/                        # 各平台 trace
├── 03_compiled_assets/               # 评分包与过程合同
├── 04_runlogs/                       # 统一运行记录
├── 05_evaluation/
│   ├── quickstart_summary.md         # 三题 × 两平台 P1 摘要
│   └── platform_summary.json         # 平台汇总
├── 06_reports/
│   ├── *_evaluation_results.xlsx     # Excel 明细
│   └── *_main_report.html            # HTML 主报告
└── logs/                             # 全链路日志
```

优先查看：

1. `05_evaluation/quickstart_summary.md`：三题 × 两平台并排摘要；
2. `06_reports/*_main_report.html`：浏览器直接打开的主报告；
3. `06_reports/*_evaluation_results.xlsx`：逐题、逐维度明细。

`eval_out/` 已被 `.gitignore` 忽略，不会误提交。

## Judge 配置（重要）

正式评分必须配置 Judge 大模型。**网关路径和模型名称都可以自定义**，默认配置里的模型名只是示例，必须换成你的网关实际可用的模型 ID。

```toml
[llm]
# 填到 /chat/completions 之前；也可用 HARNESS_EVAL_BASE_URL 覆盖
base_url = 'https://your-gateway/v1'

[[judge.models]]
judge_id = 'J1'
family = 'your-family-a'
candidates = ['your-model-a']

[[judge.models]]
judge_id = 'J2'
family = 'your-family-b'
candidates = ['your-model-b']

[[comparison.models]]
judge_id = 'C1'
family = 'your-family-b'
candidates = ['your-model-b']
```

- `base_url`：兼容 OpenAI `chat/completions` 协议的网关基础地址，云端、内网或本地部署均可；不要重复写 `/chat/completions`。
- `candidates`：网关实际接受并可调用的模型 ID；J1 与 J2 应来自不同模型家族。
- API Key 只从 `HARNESS_EVAL_API_KEY`（回退 `OPENAI_API_KEY`）读取，不要写进配置文件。
- 改模型名后，同步检查 `[llm.model_timeouts]`、`[llm.comparison_timeouts]`、`[pricing.judge.*]`。
- 配置完成后先运行 `python -m eval_suite selftest`，确认 `healthy = True`。

### 默认不把 Claude 当作 Gold 生成器

`[gold] enabled = false`、`source = 'none'` 是默认值：Claude 在这里只是被测平台，不会被自动当作金标准。需要动态 Gold 时必须显式指定，例如：

```powershell
python -m eval_suite quickstart --agents Claude --gold-harness Codex --gold-source auto
```

关闭动态 Gold 时仍会正常出 P1 分数，但部分 HardGate 会按协议进入人工裁决，发布门禁可能显示 `HOLD`；这是门禁口径，不是运行失败。需要正式发布口径时，再显式启用动态 Gold 并完成人工裁决。

## 换用自己的题集和评分资产

默认路径都来自仓库根目录的 `harness_config.toml`，也可以直接用命令行覆盖：

```powershell
python -m eval_suite quickstart `
  --testset "D:\my-data\testset.xlsx" `
  --scoring-root "D:\my-data\01_FROZEN_ASSET"
```

代码中没有硬编码本机路径：所有路径都来自命令行、环境变量或 `[paths]` 配置，示例内的相对路径按仓库根目录解析。
