# 三个快速开始示例（一条命令）

本目录对应仓库内置的三题示例：从 `examples/quickstart/testset/smoke3.xlsx` 取原始题号 1、2、3，Codex 与 Claude 各作答一次，完整跑通：

```text
trace 采集 → 自动补跑 → 评分资产编译 → 双评委 LLM Judge
         → Layer 1B 盲比 → 过程质量与准入检查 → Excel / HTML 报告
```

题集与评分资产已经随仓库放在 `examples/quickstart/`，并已写入仓库根目录的 `harness_config.toml`。因此只需要配置 Python、Codex / Claude、Judge 网关和模型，然后一条命令即可出结果。

## 三条题目

| 示例 | task_id | 题目 | 题型 | 被测 Agent |
| --- | --- | --- | --- | --- |
| 示例 1 | `LEG-017` | 恒生电子最新股价 | 实时行情查询 | Codex + Claude |
| 示例 2 | `LEG-019` | 招商轮船 601872 分红历史 | 公司行动查询 | Codex + Claude |
| 示例 3 | `LEG-027` | A 股滚动 PE 筛选（PE > 0 且 < 20，剔除 ST / 停牌 / 缺失，说明截断） | 全市场筛选 | Codex + Claude |

结果共 3 题 × 2 平台 = 6 格。默认关闭动态 Gold，不会把 Claude 或任何其他 Agent 的回答当作金标准。

## 一、准备环境

### 1. Python

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -e .
```

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -e .
```

### 2. 被测 Agent

Codex CLI 与 Claude Code 已安装并登录，当前终端中可以直接执行：

```powershell
codex --version
claude --version
```

只安装了一个平台时，运行时用 `--agents Codex` 或 `--agents Claude` 缩到一个平台。

### 3. Judge 网关与模型

正式评分必须有可用的 Judge。在 `harness_config.toml`（或复制出的 `harness_config.local.toml`）中配置：

```toml
[llm]
# 填到 /chat/completions 之前，路径前缀可按网关实际服务自定义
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

- **网关路径可自定义**：`base_url` 指向兼容 OpenAI `chat/completions` 的网关即可，云端、内网或本地部署均可；也可用 `HARNESS_EVAL_BASE_URL` 覆盖。
- **模型名称可自定义**：`candidates` 必须填网关实际接受并可调用的模型 ID；J1 与 J2 需要不同模型家族。
- 密钥只从环境变量读取，不要写进配置文件。

```powershell
$env:HARNESS_EVAL_API_KEY = "your-api-key"
```

同时改过模型名后，记得同步 `[llm.model_timeouts]`、`[llm.comparison_timeouts]` 和 `[pricing.judge.*]`。

### 4. 自检

```powershell
python -m eval_suite selftest
```

确认 Judge 探针全部成功、输出 `healthy = True` 后再正式跑。没有 Judge 网关时，可先用 `--mock-judge` 验证链路（结果不可发布）。

## 二、运行

在仓库根目录执行：

```powershell
python -m eval_suite quickstart
```

也可以使用本目录的包装脚本（等价）：

```powershell
.\examples\full-pipeline\run-full-pipeline.ps1
```

```bash
./examples/full-pipeline/run-full-pipeline.sh
```

`quickstart` 默认等价于：

```text
all --select 1,2,3 --agents Codex,Claude --no-gold --gold-source none --timeout 1800
```

常用变体：

```powershell
python -m eval_suite quickstart --agents Codex     # 只跑 Codex
python -m eval_suite quickstart --mock-judge       # 不调用 Judge，只验证链路
python -m eval_suite quickstart --help             # 查看预设
```

需要动态 Gold 时显式指定生成平台，例如：

```powershell
python -m eval_suite quickstart --agents Claude --gold-harness Codex --gold-source auto
```

## 三、输入与输出

### 输入

| 输入 | 来源 |
| --- | --- |
| 题集 | `examples/quickstart/testset/smoke3.xlsx`（默认已配置） |
| 评分资产 | `examples/quickstart/scoring-assets/01_FROZEN_ASSET`（默认已配置） |
| Agent 作答 | 本机 Codex CLI 与 Claude Code 的实际运行结果 |
| Judge | 配置中的网关、模型与 `HARNESS_EVAL_API_KEY` |

### 输出

终端打印三题 × 两平台的 P1 分数表。每批产物位于 `eval_out/<批次>/`：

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

`eval_out/` 已被 `.gitignore` 忽略，不会误提交。

## 四、参数

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `--agents` | `Codex,Claude` | 被测平台，逗号分隔 |
| `--select` | `1,2,3` | 原始题号（1-based） |
| `--timeout` | `1800` | 单题作答窗口秒数；`0` 表示不设墙钟上限 |
| `--gold-harness` | 空 | 指定后启用动态 Gold 并作为生成平台 |
| `--gold-source` | `none` | `none` / `auto` / `dynamic` |
| `--mock-judge` | 关闭 | 占位 Judge，不调用网关；结果不可发布 |
| `--testset` | 配置值 | 覆盖 `[paths] test_set_xlsx` |
| `--scoring-root` | 配置值 | 覆盖 `[paths] scoring_assets_dir` |
| `--out` | `eval_out` | 输出根目录 |

换用自己的题集或评分资产：

```powershell
python -m eval_suite quickstart `
  --testset "D:\my-data\testset.xlsx" `
  --scoring-root "D:\my-data\01_FROZEN_ASSET"
```

所有路径都来自命令行、环境变量或 `[paths]` 配置，代码中没有硬编码本机路径。

## 五、示例结果

一次完整运行的脱敏结果见 [`results/summary.md`](results/summary.md)，机器可读版本见 [`results/summary.json`](results/summary.json)。结果只保留平台名、题号、运行状态与聚合分数，不包含题目原文、trace、报告或访问凭证。重新运行会因模型、题集与配置不同而得到不同措辞、耗时与分数。

更详细的三题资产说明见 [`../quickstart/README.md`](../quickstart/README.md)。
