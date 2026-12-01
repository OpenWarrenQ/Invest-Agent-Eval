# Invest-Agent-Eval

[English](README.md) | **简体中文**

> **Invest-Agent-Eval** — Reliable Evaluation of AI Agents for Investment Research: A Framework for Performance and Validity Assessment
>
> 面向投资研究 Agent 的可靠评测全链路工具——把同一套题同时派发给多个 Agent / Agent Runtime，采集 trace，做确定性校验 + 双评委评分，经过过程质量与发布门禁，最终产出可审计的 Excel / HTML 报告。

[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/)

仓库包含评测引擎，并内置 **LEG-017、LEG-019、LEG-027 三题的最小可运行示例**：题集工作簿与冻结评分资产都放在 [`examples/quickstart/`](examples/quickstart/README.md)。下载代码、装好 Python 与 Codex / Claude、配置 Judge 网关和模型后，一条命令即可跑完 trace → LLM Judge → Excel / HTML 报告。生产题集、完整评分资产、trace、报告与凭证仍需自行准备。

---

## 目录

- [项目简介](#项目简介)
- [论文与引用](#论文与引用)
- [核心能力](#核心能力)
- [评测体系](#评测体系)
- [环境要求](#环境要求)
- [安装](#安装)
- [五分钟快速开始](#五分钟快速开始)
- [三个快速开始示例](#三个快速开始示例)
- [仓库结构](#仓库结构)
- [输入资产](#输入资产)
  - [题集工作簿](#题集工作簿)
  - [评分资产包](#评分资产包)
- [配置](#配置)
  - [优先级](#优先级)
  - [配置文件](#配置文件)
  - [Judge 大模型配置（必读）](#judge-大模型配置必读)
  - [环境变量](#环境变量)
- [命令行](#命令行)
  - [命令总览](#命令总览)
  - [公共参数](#公共参数)
- [使用方式](#使用方式)
  - [全链路运行](#全链路运行)
  - [分阶段运行](#分阶段运行)
  - [跑批、补跑与合并](#跑批补跑与合并)
  - [评测、比较、一致性与门禁](#评测比较一致性与门禁)
  - [人工裁决与人工修正报告](#人工裁决与人工修正报告)
  - [独立运行 runner](#独立运行-runner)
- [输出目录与产物](#输出目录与产物)
- [新增 Agent / Harness 适配器](#新增-agent--harness-适配器)
- [开发、自检与故障排查](#开发自检与故障排查)
- [安全与合规](#安全与合规)
- [许可证](#许可证)
- [贡献](#贡献)

---

## 项目简介

`Invest-Agent-Eval` 是一个面向投资研究 Agent 的可复现对比评测框架。它解决的是同一批题目在不同 Agent 之间**公平比较**的问题：

1. **同题同步派发**：同一道题在同一时间窗口发给所有被测平台，避免「谁先跑谁拿到更新鲜的行情」。
2. **统一评测口径**：所有平台走同一份题集、同一套评分资产、同一位/同一组评委。
3. **分层评测**：结果质量（Layer 1）、过程质量（Layer 2）、准入与可信性门禁（Layer 3）分层判定。
4. **可复现**：冻结批次输入、固定随机种子、Judge 输出可缓存复用。
5. **可审计**：批次目录冻结配置来源、版本与审计页、全链路日志。
6. **可离线重出报告**：报告阶段只读已落盘的中间产物，不再次调用模型。

仓库内置三题示例的题集与最小评分资产，但**不提供 Judge 网关、API Key 或被测平台的登录凭证**。运行示例前只需配置 Judge 网关、模型与 Agent；使用自己的题集时，再替换 `[paths]` 下的题集和评分资产路径。

> 详细的流水线阶段、数据契约与模块职责见 [docs/evaluation-pipeline.md](docs/evaluation-pipeline.md)。

## 论文与引用

**Invest-Agent-Eval** 是论文 **Reliable Evaluation of AI Agents for Investment Research: A Framework for Performance and Validity Assessment** 的配套代码实现。论文提出面向投资研究任务的 Agent 评测框架，将结果质量与执行过程质量分开评估，并结合任务特定评分标准、确定性校验器、独立 LLM Judge 与评测有效性检查，识别评测输入、参考信息、支撑证据和评分输出中的可靠性问题。

- 论文页面：[https://arxiv.org/abs/2611.22338](https://arxiv.org/abs/2611.22338)
- PDF：[https://arxiv.org/pdf/2611.22338](https://arxiv.org/pdf/2611.22338)
- 作者：Dongnuan Tian, Yan Yu, Yangfan Liu, Wenjun Tang, Junting Kan, Xiang Wang, Sicong Liu, Yangyang Zhang, Shuanghong Li

如果在本项目或相关研究中使用本框架，请引用：

```bibtex
@misc{tian2026reliableevaluation,
  title         = {Reliable Evaluation of AI Agents for Investment Research: A Framework for Performance and Validity Assessment},
  author        = {Dongnuan Tian and Yan Yu and Yangfan Liu and Wenjun Tang and Junting Kan and Xiang Wang and Sicong Liu and Yangyang Zhang and Shuanghong Li},
  year          = {2026},
  eprint        = {2611.22338},
  archivePrefix = {arXiv},
  primaryClass  = {cs.AI},
  url           = {https://arxiv.org/abs/2611.22338}
}
```

## 核心能力

| 能力         | 说明                                                       |
| ------------ | ---------------------------------------------------------- |
| 多平台编排   | 同一题集可同时派发给多个已注册平台，也支持单平台、单题冒烟 |
| 多题集合并   | 多份 `.xlsx` 题集按顺序合并为一个批次、一套排名          |
| 题集抽取     | 支持前 N 题、按原始题号挑选、按种子随机抽题                |
| 动态 Gold    | 派发一个 Gold 生成者同步作答，为「正确性」维度提供同批对照 |
| 双评委共识   | Layer 1A 默认双 LLM 评委匿名评分，并做一致性合成           |
| 多答案盲比   | Layer 1B 匿名单盲比较，只看相对优劣、不产出绝对分          |
| 一致性复核   | Layer 1C 在不改分的前提下发现评分异常                      |
| 过程质量     | Layer 2 评估功能路径、失败恢复与执行效率                   |
| 发布门禁     | Layer 3A 准入、Layer 3B 可信性与发布门禁                   |
| 人工裁决     | 生成待裁决清单，人工确认后由评分层读取                     |
| 人工修正报告 | 回读人工修正工作簿，重算并生成独立 HTML，不动原始结果      |
| 可复现缓存   | Judge 输出跨批次缓存，`--refresh-judge` 可强制重算       |
| 独立 runner  | 每个平台的 trace 采集脚本都可单独运行                      |

## 评测体系

### Layer 1 — 结果质量

| 维度 ID            | 中文名       | 说明                                                 |
| ------------------ | ------------ | ---------------------------------------------------- |
| `L1_CORRECTNESS` | 正确性       | 实体、事实、数值、期间、单位、集合与计算是否正确     |
| `L1_COVERAGE`    | 覆盖度       | 是否实质完成用户要求与关键交付范围                   |
| `L1_EVIDENCE`    | 证据质量     | 关键主张是否有可靠、可定位、时间合规且内容支持的证据 |
| `L1_RESEARCH`    | 研究分析质量 | 比较、机制解释、推理、反例与不确定性处理             |
| `L1_DELIVERABLE` | 交付物质量   | 正文、表格、文档与文件是否完整、可读、可用           |
| `L1_MULTITURN`   | 多轮交互     | 多轮上下文、修正要求与持续约束的继承与完成           |

### Layer 1B — 多答案匿名盲比

把同一道题的多个候选答案匿名化为 `C01` / `C02` / …，由比较评委只判断相对优劣，不读取绝对分，也不把名次折算成分数。

### Layer 1C — 评分一致性复核

在首轮比较结论封存之后，回读绝对分与比较结论，检查两者是否使用同一把尺子。该层**只发现异常、不修改任何分数**。

### Layer 2 — 过程质量

| 维度 ID                | 中文名   | 说明                                         |
| ---------------------- | -------- | -------------------------------------------- |
| `L2_FUNCTIONAL_PATH` | 功能路径 | 工具、参数、必要结果节点与事件链是否有效完成 |
| `L2_RECOVERY`        | 失败恢复 | 验证、异常识别、重试、重规划、恢复与缺口披露 |
| `L2_EFFICIENCY`      | 执行效率 | 可比条件下的时延、Token、成本与资源使用      |

Layer 2 是**过程维度**，不直接进入用户结果排序（见 `eval_suite/core/layers.py`）。

### Layer 3 — 门禁

- **Layer 3A 准入**：判断这一批是否具备被评分与比较的基本条件（资产、合同、runlog 等）。
- **Layer 3B 可信性**：判断评分本身是否可信，并给出发布门禁状态。

### 人工裁决与三视角

- **人工裁决（`adjudicate`）**：生成待裁决清单，把 HardGate 候选交给人工确认；裁决记录是评分层的输入，而不是事后打补丁。
- **三视角报告（P0 / P1 / P2）**：`tri-report` 回读两份人工修正表，按 P0/P1/P2 三套视角重算并生成独立 HTML。

## 环境要求

- **Python 3.11+**（3.12 已实测可用）
- 操作系统：Windows / Linux / macOS。部分 runner 依赖本机安装的客户端（见各 runner 说明）。
- 题集工作簿与评分资产：三题示例已内置，结构见 [输入资产](#输入资产)；使用自己的数据时按相同结构替换即可。
- Judge 网关：兼容 OpenAI `chat/completions` 协议的服务。
- 各被测平台：按其自身方式提供访问凭证（环境变量或参数）。

核心运行依赖只有 `openpyxl`；Office 文档解析、YAML、zstd 等为可选依赖。

## 安装

推荐使用虚拟环境：

```bash
python -m venv .venv
# Windows
.\.venv\Scripts\Activate.ps1
# Linux / macOS
source .venv/bin/activate

python -m pip install --upgrade pip
pip install -e .
```

也可以只安装运行依赖：

```bash
pip install -r requirements.txt
```

按需安装可选依赖：

```bash
pip install -e ".[office]"   # python-docx / python-pptx / pypdf
pip install -e ".[yaml,zstd]" # PyYAML / zstandard
pip install -e ".[dev]"       # pytest / ruff
```

安装后提供两个等价入口：

```bash
python -m eval_suite <command>
invest-agent-eval <command>
```

在仓库根目录还可以直接使用兼容入口（无需安装）：

```bash
python run_harness_eval.py <command>
```

## 五分钟快速开始

仓库已经内置三题示例的题集与评分资产，默认路径写在 `harness_config.toml`。只需要三步：装好环境、配置 Judge 与 Agent、跑一条命令。下面这条命令会把题号 1、2、3 同时发给 Codex 与 Claude，完整跑完 trace → LLM Judge → Excel / HTML 报告。

### 1. 安装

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

还需要安装并登录被测 Agent：Codex CLI 和 Claude Code，两者都要能在当前终端直接执行：

```powershell
codex --version
claude --version
```

只装了其中一个时，用 `--agents Codex` 或 `--agents Claude` 缩到一个平台。

### 2. 配置 Judge 与 API Key

题集和评分资产已经指向 `examples/quickstart/`，通常不需要改。需要配置的是 Judge 网关、模型和 API Key：

```powershell
$env:HARNESS_EVAL_API_KEY = "your-api-key"
```

在 `harness_config.toml` 中至少填好下面几项（也可以复制为 `harness_config.local.toml` 后修改，本地配置已被 `.gitignore` 忽略）：

| 配置项                               | 填写内容                                                      |
| ------------------------------------ | ------------------------------------------------------------- |
| `[llm] base_url`                   | Judge 网关地址，填到 `/chat/completions` 之前；路径可自定义 |
| `[[judge.models]] candidates`      | 网关实际可用的模型 ID，J1、J2 使用不同模型家族                |
| `[[comparison.models]] candidates` | Layer 1B 盲比评委的模型 ID                                    |

**网关路径和模型名称都可以自定义**：`base_url` 支持云端、内网或本地部署；`candidates` 里的模型名必须换成网关实际接受的 ID。改模型名后，同步检查 `[llm.model_timeouts]`、`[llm.comparison_timeouts]`、`[pricing.judge.*]` 和 `[llm.model_extra_body.*]`。密钥只从 `HARNESS_EVAL_API_KEY`（回退 `OPENAI_API_KEY`）读取，不要写进配置文件。

网关地址也可以直接用环境变量覆盖：

```powershell
$env:HARNESS_EVAL_BASE_URL = "https://your-gateway.example.com/custom/openai/v1"
```

```bash
export HARNESS_EVAL_BASE_URL="https://your-gateway.example.com/custom/openai/v1"
```

### 3. 自检

```powershell
python -m eval_suite selftest
```

看到所有 Judge 探针成功、输出 `healthy = True` 后再继续。没有 Judge 网关时可以先跳过，用 `--mock-judge` 只验证链路（结果不可发布）。

### 4. 一条命令跑完三条示例

```powershell
python -m eval_suite quickstart
```

`quickstart` 等价于：

```text
python -m eval_suite all --select 1,2,3 --agents Codex,Claude \
  --no-gold --gold-source none --timeout 1800
```

也可以使用包装脚本，效果完全相同：

```powershell
.\examples\full-pipeline\run-full-pipeline.ps1
```

```bash
./examples/full-pipeline/run-full-pipeline.sh
```

常用变体：

```powershell
python -m eval_suite quickstart --agents Codex     # 只跑 Codex
python -m eval_suite quickstart --mock-judge       # 不调用 Judge，只验证链路
python -m eval_suite quickstart --help             # 查看预设
```

`quickstart` 默认关闭动态 Gold，不会把 Claude 或任何其他 Agent 的回答自动当成金标准。需要动态 Gold 时显式指定生成平台，例如 `--gold-harness Codex --gold-source auto`。

关闭动态 Gold 时仍会正常出 P1 分数，但部分 HardGate 会按协议进入人工裁决，发布门禁可能显示 `HOLD`；这是门禁口径，不是运行失败。需要可正式发布的分数时，再显式启用动态 Gold 并完成人工裁决。

## 三个快速开始示例

三个示例是原始 Smoke12 测试集的**前三道题**。仓库已内置裁剪后的三题工作簿和最小评分资产，不需要上传完整的 12 题 Excel：

| 示例   | task_id     | 题目                                                                | 题型         | 被测 Agent     |
| ------ | ----------- | ------------------------------------------------------------------- | ------------ | -------------- |
| 示例 1 | `LEG-017` | 恒生电子最新股价                                                    | 实时行情查询 | Codex + Claude |
| 示例 2 | `LEG-019` | 招商轮船 601872 分红历史                                            | 公司行动查询 | Codex + Claude |
| 示例 3 | `LEG-027` | A 股滚动 PE 筛选（PE > 0 且 < 20，剔除 ST / 停牌 / 缺失，说明截断） | 全市场筛选   | Codex + Claude |

`quickstart` 会一次全部跑完，每道题都由 Codex 与 Claude 各作答一次，共 6 格。每个示例都走完整流程：

```text
题集读取 → 同步跑批采集 trace → 自动补跑 → 编译评分资产
        → 双评委 LLM Judge → Layer 1B 盲比 → 过程质量与准入检查 → Excel / HTML 报告
```

### 输入

- Python 3.11+，已执行 `pip install -e .`；
- Codex CLI 与 Claude Code 已安装并登录（只跑一个平台时用 `--agents` 指定）；
- 题集：`examples/quickstart/testset/smoke3.xlsx`（默认已配置）；
- 评分资产：`examples/quickstart/scoring-assets/01_FROZEN_ASSET`（默认已配置）；
- Judge 网关、Judge 模型与盲比模型已写入配置，`HARNESS_EVAL_API_KEY` 已设置。

> 为什么只需要三题：题面与题卡在 `smoke3.xlsx`，评分规则、Gold 对照与 HardGate 在 `01_FROZEN_ASSET`，评测引擎只读这两处。完整 12 题原始测试集无需进入仓库；换自己的题集时用 `--testset` / `--scoring-root` 覆盖即可。

### 输出

在仓库根目录执行 `python -m eval_suite quickstart` 后，每批产物位于 `eval_out/<批次>/`：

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

终端会同时打印三题 × 两平台的 P1 分数，并给出摘要文件路径。`eval_out/` 已被 `.gitignore` 忽略。详细的参数、配置优先级与分阶段用法见 [命令行](#命令行) 与 [配置](#配置)。

参考实测结果见 [`examples/full-pipeline/results/summary.md`](examples/full-pipeline/results/summary.md)，机器可读版本见 [`summary.json`](examples/full-pipeline/results/summary.json)。

## 仓库结构

```text
invest-agent-eval/
├── eval_suite/                       # 评测引擎（按流水线阶段分组的 Python 包）
│   ├── cli.py                        # 命令行入口与全部子命令
│   ├── pipeline.py                   # 跨阶段的编排器（跑批/编译/评测/报告）
│   ├── core/                         # 配置、指标词汇、LLM 客户端、审计日志、成本
│   ├── ingest/                       # 题集解析、资产导入、评分包编译、runlog 归一化
│   ├── gold/                         # 动态 Gold、独立重拓、字段级 Gold 对照
│   ├── layer1/                       # 双评委、确定性校验、指标、盲比、一致性
│   ├── layer2/                       # 过程合同、过程质量、失败画像
│   ├── layer3/                       # 准入、可信性、人工裁决
│   ├── scoring/                      # 合成、权重、HardGate、视角
│   └── report/                       # Excel / HTML / 三视角 / 人工修正报告
├── runners/                          # 各被测平台的独立 trace 采集脚本
├── examples/                         # 可直接运行的完整流水线示例（trace → Judge → 报告）
│   ├── quickstart/                   # 三题工作簿 + 最小评分资产（LEG-017/019/027）
│   └── full-pipeline/                # 一条命令跑完三题 Codex/Claude 的包装脚本
├── tools/                            # 从完整测试集裁剪 quickstart 资产的工具
├── docs/                             # 架构与流程文档
├── harness_config.toml               # 配置模板（不含任何凭证）
├── requirements.txt
├── pyproject.toml
├── CONTRIBUTING.md
├── SECURITY.md
├── LICENSE
├── README.md                         # 英文 README（默认）
└── README.zh-CN.md                   # 中文 README
```

## 输入资产

> 仓库只在 `examples/quickstart/` 附带三题示例的题集和最小评分资产；生产题集、完整评分资产、Gold 材料、trace、Judge 缓存与生成报告不随仓库发布。

### 题集工作簿

题集是一个 `.xlsx` 工作簿，**按表头名解析**，不依赖固定列号。一个典型结构：

```text
01_<N>题资产总览
02_通用评分与守门规则
03_<N>题技术指标          # 可选；缺少效率预算时相关维度会降级
Q01_<任务ID>
Q02_<任务ID>
...
```

要求：

- 每道题一张 `Q<序号>_<任务ID>` 题卡页，任务 ID 是**全局主键**。
- 题卡页中的题面必须与冻结的 `task.json` 中 `query` 一致。
- 题卡应包含题型、Direct/Dynamic 模式、交付要求与评分维度。
- 多份题集用逗号或分号分隔传入，会按顺序合并为一个批次。
- 重复任务 ID 以**先传入**的题集为准，后续重复项跳过并留痕。

### 评分资产包

评分资产是一个目录，至少包含：

```text
<scoring-root>/
├── config/
│   ├── scorecards*.json
│   └── validator-judge-contract*.json
├── runtime/
│   └── smoke12_validator_engine.py
└── assets/
    └── <task_id>/
        └── ...
```

- `config/scorecards*.json`：各题打分卡。
- `config/validator-judge-contract*.json`：双评委与规则引擎的合同。
- `runtime/smoke12_validator_engine.py`：静态规则引擎，用于确定性校验。
- `assets/<task_id>/`：每道题的评分素材。

使用 `--scoring-root` 显式指定资产包目录；未指定时会在 `[paths] scoring_assets_dir` 下按内容自动探测，同族多版本共存时取版本号最大的一份。

未配置 `[paths] scoring_assets_dir` 时，默认资产根为 `scoring_assets/`；仅当只存在历史中文目录名时才回退到它。

## 配置

### 优先级

```text
命令行参数  >  环境变量（HARNESS_EVAL_*）  >  配置文件  >  内置默认
```

配置文件查找顺序（只取第一个存在的）：

1. `--config` / `HARNESS_EVAL_CONFIG` 显式指定的路径。**显式指定却读不到会直接报错**，不会静默回退。
2. 当前工作目录下的 `harness_config.toml`。
3. 仓库根目录下的 `harness_config.toml`。
4. `HARNESS_EVAL_ROOT` 下的 `harness_config.toml`。

### 配置文件

`harness_config.toml` 是配置模板，**不包含任何真实地址或密钥**。建议复制为 `harness_config.local.toml` 后修改，并通过 `--config ./harness_config.local.toml` 或 `HARNESS_EVAL_CONFIG` 指向它；本地配置已被 `.gitignore` 忽略。

主要段落：

| 段落               | 作用                                                              |
| ------------------ | ----------------------------------------------------------------- |
| `[paths]`        | 运行根、题集、评分资产、输出目录、Judge 缓存目录                  |
| `[llm]`          | Judge 网关地址（可自定义）、流式开关、超时、重试、输出 token 上限 |
| `[judge]`        | 解析重试、是否强制要求理由、双评委配对与模型名（可自定义）        |
| `[runners.*]`    | 各平台是否进入默认批次，以及脚本/路径/模型等覆盖项                |
| `[trace]`        | 单题窗口、无进展判定、在途静默上限、补跑次数                      |
| `[hardgate]`     | HardGate 封顶值                                                   |
| `[layer2]`       | 过程维度合成权重与工具别名                                        |
| `[dynamic_gold]` | 动态 Gold 产物注入 Judge 的截断上限                               |
| `[pricing]`      | 跑批侧与评测侧单价、汇率                                          |

关键项说明：

- `[paths] test_set_xlsx`：题集路径；默认指向 `examples/quickstart/testset/smoke3.xlsx`，支持逗号/分号分隔的多份。
- `[paths] scoring_assets_dir`：评分资产根目录；默认指向 `examples/quickstart/scoring-assets`。
- `[llm] base_url`：Judge 网关基础地址；**默认空值，必须自行填写或由环境变量提供**。路径前缀可按实际服务自定义，程序会自动拼接 `/chat/completions`。
- `[[judge.models]] candidates`：Judge 模型名，**可自定义**；填写网关实际接受并可调用的模型 ID，J1/J2 使用不同模型家族。
- 密钥只从环境变量读取，**不要写进配置文件**。

### Judge 大模型配置（必读）

正式评测必须有可用的 Judge 大模型。未配置网关，或候选模型全部无法应答时，正式跑批会在模型探测阶段停止并给出错误，不会静默出分。

**1. 网关路径可自定义**

`[llm] base_url` 填兼容 OpenAI `chat/completions` 协议的网关基础地址。云端网关、内网网关和本地部署均可，路径前缀可以按实际服务调整。程序会自动拼接 `/chat/completions`，并尝试访问可选的 `/models`：

```toml
[llm]
# 例如：https://your-gateway/custom/openai/v1
base_url = 'https://your-gateway/v1'
```

也可以用环境变量覆盖，优先级高于配置文件：

```powershell
$env:HARNESS_EVAL_BASE_URL = "https://your-gateway/v1"
$env:HARNESS_EVAL_API_KEY  = "your-key"
```

```bash
export HARNESS_EVAL_BASE_URL="https://your-gateway/v1"
export HARNESS_EVAL_API_KEY="your-key"
```

密钥只从 `HARNESS_EVAL_API_KEY`（回退 `OPENAI_API_KEY`）读取，不要写进配置文件。

> `base_url` 应填到 `/chat/completions` 之前，不要重复写 `/chat/completions`。

**2. 模型名称可自定义**

编辑 `[[judge.models]]` 的 `candidates`，填入该网关实际接受并可调用的模型 ID。每个评委可以配置多个候选，按顺序探测和回退：

```toml
[[judge.models]]
judge_id = 'J1'
family = 'claude'
candidates = ['claude-opus-5-5']

[[judge.models]]
judge_id = 'J2'
family = 'qwen'
candidates = ['qwen3.8-max']

# Layer 1B 盲比评委，同样填网关实际可用的模型 ID
[[comparison.models]]
judge_id = 'C1'
family = 'qwen'
candidates = ['qwen3.8-max']
```

要求：

- J1 与 J2 必须来自两个不同模型家族的模型（`family` 不同），避免同源评审；
- `candidates` 中的名称需与网关实际模型 ID 一致；网关实现 `GET /models` 时可据此确认，大小写以实际调用成功为准；
- `[[comparison.models]]` 是 Layer 1B 盲比用的评委，也需要配置。
- 默认 `[gold] enabled = false`、`source = 'none'`：Claude 仅作为被测平台，不会被自动当作 Gold 生成器；需要动态 Gold 时用 `--gold-harness` 显式指定。

**3. 改模型名后同步配套项**

`[llm.model_timeouts]`、`[llm.comparison_timeouts]` 和 `[pricing.judge.*]` 都按模型名索引。换了模型名后要同步修改这些键，否则该模型会退回全局超时与兜底价格；不再适用的模型专属配置（如 `[llm.model_extra_body.*]`）可以删除。

**4. 配置后先自检**

```powershell
python -m eval_suite selftest
```

自检会打印网关 `/models` 响应（若接口实现）、J1/J2 探针与 JSON 回环结果。确认每个 Judge 探针均成功且 `healthy = True` 后，再正式跑批。没有 Judge 网关时，只能先用 `--mock-judge` 验证链路，结果不可发布。

### 环境变量

Judge 与框架：

| 变量                              | 用途                                      |
| --------------------------------- | ----------------------------------------- |
| `HARNESS_EVAL_BASE_URL`         | Judge 网关基础地址（优先级高于配置文件）  |
| `HARNESS_EVAL_API_KEY`          | Judge 网关密钥（回退 `OPENAI_API_KEY`） |
| `HARNESS_EVAL_CONFIG`           | 配置文件路径                              |
| `HARNESS_EVAL_TESTSET`          | 题集路径（可多份）                        |
| `HARNESS_EVAL_ROOT`             | 运行/数据根目录                           |
| `HARNESS_EVAL_SCORING_ASSETS`   | 评分资产根目录                            |
| `HARNESS_EVAL_SCORING_ENGINE`   | 评分引擎包目录（钉死某一版）              |
| `HARNESS_EVAL_REFERENCE_GOLD`   | Judge 参考材料工作簿                      |
| `HARNESS_EVAL_HEADERS`          | 追加到 Judge 请求的 HTTP 头               |
| `HARNESS_EVAL_MODEL_EXTRA_BODY` | 追加到 Judge 请求体的字段                 |
| `HARNESS_EVAL_STREAM`           | 是否流式调用 Judge                        |

平台与工具（按需设置，均不应写入版本库）：

| 变量                                                                                            | 用途                                    |
| ----------------------------------------------------------------------------------------------- | --------------------------------------- |
| `OPENAI_API_KEY`                                                                              | OpenAI / 兼容网关密钥                   |
| `ANTHROPIC_API_KEY` / `ANTHROPIC_AUTH_TOKEN` / `ANTHROPIC_BASE_URL` / `ANTHROPIC_MODEL` | Claude 相关访问                         |
| `CLAUDE_BIN`                                                                                  | Claude Code 可执行文件路径              |
| `CODEX_BIN` / `CODEX_HOME`                                                                  | Codex CLI 路径与家目录                  |
| `DSH_BIN` / `DSH_HOME` / `DSH_PERMISSION_MODE`                                            | DSH 相关                                |
| `GILDATA_MCP_URL`                                                                             | 外部金融数据 MCP（Gold 重拓等需要）     |
| `WORKBUDDY_*`                                                                                 | WorkBuddy 相关（CLI、Home、Gateway 等） |

> 未配置 `GILDATA_MCP_URL` 时，依赖外部 MCP 的 Gold 重拓会明确失败，而不是静默降级。

## 命令行

### 命令总览

| 命令              | 作用                                                            |
| ----------------- | --------------------------------------------------------------- |
| `quickstart`    | 一键跑完三条示例（题号 1、2、3，Codex + Claude，关闭动态 Gold） |
| `selftest`      | 网关与题集自检                                                  |
| `compile`       | 仅编译评分资产                                                  |
| `batch`         | 仅跑批                                                          |
| `repair`        | 补跑没跑好的格子（需 `--run-dir`）                            |
| `merge`         | 仅重新合并分片出 trace（需 `--run-dir`）                      |
| `eval`          | 仅评测（需已有 trace）                                          |
| `admission`     | Layer 3A 准入门禁                                               |
| `process`       | Layer 2 过程质量                                                |
| `validity`      | Layer 3B 可信性检查与发布门禁                                   |
| `compare`       | Layer 1B 多答案匿名单盲比较                                     |
| `consistency`   | Layer 1C 评分一致性复核                                         |
| `adjudicate`    | 生成待裁决清单（本身不改分）                                    |
| `report`        | 仅生成报告（需已有评测中间结果）                                |
| `manual-report` | 回读人工修正工作簿，生成人工修正版 HTML                         |
| `tri-report`    | 按 P0/P1/P2 三视角重算并生成独立 HTML                           |
| `all`           | 全链路：跑批 → 编译 → 评测 → 报告                            |

查看帮助：

```bash
python -m eval_suite --help
python -m eval_suite all --help
```

### 公共参数

以下参数在任意子命令前后均可使用：

| 参数                           | 说明                                                                                |
| ------------------------------ | ----------------------------------------------------------------------------------- |
| `--out`                      | 输出根目录（默认 `eval_out`）                                                     |
| `--config`                   | 配置文件路径                                                                        |
| `--testset`                  | 题集路径；可多份，逗号/分号分隔                                                     |
| `--max-attempts`             | 每格最多派发次数                                                                    |
| `--timeout-hardgate-level`   | 跑满次数仍无作答时的定级：`P0` 或 `P1`                                          |
| `--exclude-dimensions`       | 本批不进分的维度（短名或 metric_id）                                                |
| `--run-dir`                  | 复用已有批次目录，跳过其之前的阶段                                                  |
| `--batch-id`                 | 批次 ID（默认按时间戳生成）                                                         |
| `--sample`                   | 抽取前 N 题；`0` 表示全量（默认）                                                 |
| `--select`                   | 按原始题号收窄（1-based，逗号分隔）                                                 |
| `--sample-random`            | 再随机抽 N 题（冒烟用）                                                             |
| `--sample-seed`              | 随机抽题种子（可复现）                                                              |
| `--harnesses` / `--agents` | 被测平台子集，逗号分隔                                                              |
| `--no-gold`                  | 不派发动态 Gold 生成者                                                              |
| `--gold-source`              | 动态 Gold 来源：`none`（默认，不启用）/ `auto` / `dynamic`                    |
| `--gold-harness`             | 动态 Gold 生成平台；不指定则不启用，指定后需配合 `--gold-source auto` 使用该 Gold |
| `--reference-gold`           | Judge 参考材料工作簿（可多份）                                                      |
| `--no-reference-gold`        | 不注入任何参考材料                                                                  |
| `--scoring-root`             | 评分引擎包目录                                                                      |
| `--correctness-ownership`    | `judge_only`（默认）/ `validator_only`                                          |
| `--mock-judge`               | 占位 Judge，不调用网关（结果不可发布）                                              |
| `--allow-degraded-judge`     | 某 Judge 无可用模型时继续（结果标记降级）                                           |
| `--judge-cache`              | Judge 缓存文件路径                                                                  |
| `--refresh-judge`            | 忽略已有缓存，重新调用网关                                                          |
| `--json`                     | `selftest` 输出 JSON                                                              |

已注册平台：`Codex`、`Claude`、`DSH`、`OpenClaw-Codex`、`WorkBuddy`。其中前四个默认启用；`WorkBuddy` 需用 `--agents` 显式点名，或在配置中把 `[runners.workbuddy] enabled` 设为 `true`。

动态 Gold 默认关闭，不会把任何 Agent（包括 Claude）的回答自动当作金标准。需要时显式传 `--gold-harness <平台> --gold-source auto` 才会启用，该生成者不进入排名。

## 使用方式

### 全链路运行

```powershell
# 三条内置示例：题号 1、2、3，Codex + Claude，一条命令跑完
python -m eval_suite quickstart

# 前 3 题全链路
python -m eval_suite all --testset .\data\testset.xlsx --sample 3

# 全量
python -m eval_suite all --testset .\data\testset.xlsx

# 可复现随机抽 3 题
python -m eval_suite all --testset .\data\testset.xlsx `
  --sample-random 3 --sample-seed 42

# 指定原始题号（1-based）
python -m eval_suite all --testset .\data\testset.xlsx --select 1,8,12

# 指定被测平台，并换一个 Gold 生成者
python -m eval_suite all --testset .\data\testset.xlsx `
  --agents Codex,OpenClaw-Codex --gold-harness Codex --gold-source auto

# 多题集合并成一个批次
python -m eval_suite all --testset ".\data\a.xlsx,.\data\b.xlsx"

# 复用已有 trace，只重出评测与报告
python -m eval_suite all --run-dir .\eval_out\<批次> --skip-batch

# 跳过过程层与门禁，快速看结果
python -m eval_suite all --testset .\data\testset.xlsx `
  --sample 3 --skip-layers --skip-compare
```

`all` 的默认流程：

1. 冻结本批输入（题集、选择结果、配置来源）。
2. 同步跑批（被测平台；显式启用动态 Gold 时再加上 Gold 生成者）。
3. 自动补跑一次不合格的格子（可用 `--no-repair` 关闭）。
4. 编译评分资产。
5. Layer 1A 双评委评测。
6. Layer 3A 准入。
7. Layer 1B 盲比与 Layer 1C 一致性复核（可用 `--skip-compare` 跳过）。
8. Layer 2 过程质量与 Layer 3B 可信性门禁（可用 `--skip-layers` 跳过）。
9. 生成报告。

### 分阶段运行

每一步只做一件事，适合排查或局部重跑：

```powershell
# 1) 只跑批
python -m eval_suite batch --testset .\data\testset.xlsx

# 2) 只评测（需已有 trace）
python -m eval_suite eval --run-dir .\eval_out\<批次>

# 3) 过程质量 / 准入门禁 / 可信性
python -m eval_suite process   --run-dir .\eval_out\<批次>
python -m eval_suite admission --run-dir .\eval_out\<批次>
python -m eval_suite validity  --run-dir .\eval_out\<批次>

# 4) 盲比与一致性
python -m eval_suite compare     --run-dir .\eval_out\<批次>
python -m eval_suite consistency --run-dir .\eval_out\<批次>

# 5) 只出报告
python -m eval_suite report --run-dir .\eval_out\<批次>
```

`compile` 只编译评分资产：

```powershell
python -m eval_suite compile --verbose 3
```

### 跑批、补跑与合并

跑批支持多项派发控制：

| 参数                     | 说明                                     |
| ------------------------ | ---------------------------------------- |
| `--timeout`            | 单题固定作答窗口秒数（`0` = 不限墙钟） |
| `--deadline`           | 同题统一截止秒数（`0` = 不启用）       |
| `--idle-stall`         | 事件流静默多少秒判「无进展」             |
| `--inflight-stall`     | 一步已起步但未走完时的静默上限           |
| `--dsh-approval-stall` | DSH 审批挂起的静默上限                   |
| `--no-sync`            | 退回顺序派发（默认同步）                 |
| `--dry-run`            | 只打印派发计划，不实际派发               |

补跑：

```powershell
# 补跑没有跑好的格子（默认连状态失败/无实质回答的也补）
python -m eval_suite repair --run-dir .\eval_out\<批次>

# 只补分片缺失的格子
python -m eval_suite repair --run-dir .\eval_out\<批次> --missing-only

# 点名强制重发指定题号（1-based），并写明理由
python -m eval_suite repair --run-dir .\eval_out\<批次> `
  --force-questions 3,7 --force-reason "口径调整后重跑"
```

补跑范围：

- `--repair-scope group`（默认）：同一题的所有平台一起重发，保证同题时间对齐。
- `--repair-scope cell`：只补不合格的那几家（省钱，但补回来的答案会脱离同题时间线）。

合并分片：

```powershell
python -m eval_suite merge --run-dir .\eval_out\<批次>
```

### 评测、比较、一致性与门禁

```powershell
# Layer 1A 评测
python -m eval_suite eval --run-dir .\eval_out\<批次> --workers 3 --judge-workers 2

# Layer 1B 匿名单盲比较
python -m eval_suite compare --run-dir .\eval_out\<批次>

# Layer 1C 一致性复核（只发现异常，不改分）
python -m eval_suite consistency --run-dir .\eval_out\<批次>

# Layer 2 过程质量
python -m eval_suite process --run-dir .\eval_out\<批次>

# Layer 3A 准入
python -m eval_suite admission --run-dir .\eval_out\<批次> --verbose

# Layer 3B 可信性与发布门禁
python -m eval_suite validity --run-dir .\eval_out\<批次>
```

- `eval` 的 `--workers` 控制并行评测条数，`--judge-workers` 控制单条运行内并行评委数。
- `process` 的 `--cost-comparable` 表示三平台计价口径已统一，才把成本纳入效率计分。
- `admission` / `validity` 的检查结果写入 `05_evaluation`。
- `--exclude-dimensions` 可让某些维度在本批不进分，例如 `--exclude-dimensions L2_FUNCTIONAL_PATH,L2_RECOVERY`。

### 人工裁决与人工修正报告

```powershell
# 生成待裁决清单（不改任何分数）
python -m eval_suite adjudicate --run-dir .\eval_out\<批次>

# 重建待裁决清单
python -m eval_suite adjudicate --run-dir .\eval_out\<批次> --overwrite

# 回读人工修正工作簿，生成人工修正版 HTML
python -m eval_suite manual-report --run-dir .\eval_out\<批次> `
  --perspective-one .\corrections\P1-review.xlsx `
  --perspective-two .\corrections\P2-review.xlsx

# 同时写出修正版 Excel
python -m eval_suite manual-report --run-dir .\eval_out\<批次> --workbooks

# 三视角报告
python -m eval_suite tri-report `
  --perspective-one .\corrections\P1-review.xlsx `
  --perspective-two .\corrections\P2-review.xlsx
```

`manual-report` / `tri-report` 只读取人工修正表并重算输出，**不会修改原始 `eval_results.json`**。

### 独立运行 runner

每个平台都可以脱离编排器单独运行，便于调试或采集单条 trace：

```bash
python runners/codex_trace_eval.py --help
python runners/claude_trace_eval.py --help
python runners/dsh_trace_eval.py --help
python runners/openclaw_codex_trace_eval.py --help
python runners/workbuddy_trace_eval.py --help
```

独立 runner 的最小用法（以 OpenClaw-Codex 为例）：

```powershell
python runners/openclaw_codex_trace_eval.py `
  --questions-xlsx .\data\testset.xlsx `
  --only 1,2,3 `
  --out .\eval_out\manual\openclaw_codex_trace.xlsx
```

说明：

- runner 可独立运行，也可由 `batch` / `all` 编排。
- **横向评测建议走编排器**，以保证同题同步、统一截止与统一评分。
- 各平台的认证通过平台自身的环境变量或 runner 参数提供。
- 未经编排器直接产出的 trace，格式需与编排器期望的列契约一致，才能被 `eval` 复用。

## 输出目录与产物

每个批次在 `eval_out/<批次>/` 下生成：

```text
eval_out/<批次>/
├── 01_traces/                        # 各平台原始 trace 与批次报告
├── 02_artifacts/                     # 按平台/题号归档的附件与交付物
├── 03_compiled_assets/               # 评分包、过程合同、动态 Gold
├── 04_runlogs/                       # 归一化 runlog（runlogs.jsonl）
├── 05_evaluation/                    # 各层评测结果与门禁结论
├── 06_reports/                       # 最终报告
└── logs/                             # 全链路运行日志
```

报告文件命名规则：

```text
Agent_Harness_Eval_<题集标签>_<批次>_main_report.html
Agent_Harness_Eval_<题集标签>_<批次>_three_perspective_report.html
Agent_Harness_Eval_<题集标签>_<批次>_evaluation_results.xlsx
```

- **主报告**：自包含 HTML（内联 SVG），无需外部资源即可打开。
- **三视角报告**：P0 / P1 / P2 三套视角的独立 HTML。
- **评测结果**：单份工作簿，P0/P1/P2 全部包含在内。

> 所有生成的目录与文件名均为纯 ASCII。题集标签含中文时会被归一为 ASCII slug（如 `smoke3`），批次时间戳保证不同运行的文件不会重名。

默认输入同样优先使用 `testset.xlsx` 与 `scoring_assets/`；历史中文名仅作为兼容回退，以便已有部署继续可用。

## 新增 Agent / Harness 适配器

新增一个被测平台的步骤：

1. **实现 trace 采集脚本**：在 `runners/` 下新增 `runners/<name>_trace_eval.py`，按现有 runner 的列契约输出 trace 工作簿与产物目录。
2. **注册平台**：在 `eval_suite/core/config.py` 的 `RUNNER_FILES` 与 `REGISTERED_HARNESSES` 中加入平台名与脚本文件名。
3. **配置覆盖（可选）**：在 `harness_config.toml` 增加 `[runners.<name>]`，用于设置 `enabled`、脚本路径、模型等。
4. **验证**：运行 `python runners/<name>_trace_eval.py --help`，再执行 `selftest` 与一题 `all`。
5. **接入评分**：确认该平台产出的 trace 能被 `ingest/runlog` 正确归一化，且在报告中显示为独立平台列。

`runners/__init__.py` 刻意不导入任何 runner 模块，保证每个脚本都能独立运行，也保证打包安装后仍能找到 `runners/` 目录。

## 开发、自检与故障排查

### 自检命令

```powershell
# 语法编译
python -m compileall eval_suite runners run_harness_eval.py

# 入口与帮助
python -m eval_suite --help
python -m eval_suite all --help
python run_harness_eval.py --help

# 逐个 runner
Get-ChildItem runners\*_trace_eval.py | ForEach-Object {
  python $_.FullName --help
}
```

### 配置自检

```powershell
python -c "from eval_suite.core import settings; print(settings.candidates()); print(settings.warnings())"
```

### 打包安装自检

```powershell
python -m pip install --no-deps -e .
invest-agent-eval --help
```

### 常见问题

| 现象                | 排查方向                                                                |
| ------------------- | ----------------------------------------------------------------------- |
| 提示 Judge 网关为空 | 设置 `HARNESS_EVAL_BASE_URL` 或在 `[llm] base_url` 填写             |
| 提示找不到评分资产  | 用 `--scoring-root` 指定资产包，或配置 `[paths] scoring_assets_dir` |
| 动态 Gold 失败      | 检查 Gold 生成者脚本与平台凭证；需要外部 MCP 时设置 `GILDATA_MCP_URL` |
| 结果不可发布        | 是否用了 `--mock-judge`；是否为降级 Judge                             |
| 某平台无分          | 是否在 `--agents` 中；是否 `enabled`；trace 是否成功产出            |
| 题号对不上          | `--select` 使用 1-based 原始题号；多题集合并时按传入顺序编号          |
| 想只重出报告        | 用 `report --run-dir <批次>`，不重新调用模型                          |

## 安全与合规

- 仓库只包含 examples/quickstart/ 中三题示例的题集与最小评分资产；生产题集、完整评分资产、Gold 材料、trace、Judge 缓存、生成报告与任何凭证均不包含。
- `.env`、本地配置、运行产物与本地数据均已在 `.gitignore` 中忽略。
- 所有密钥只通过环境变量提供，**不要写入配置文件或提交到版本库**。
- 开源前请确认工作区中不包含任何内部地址、内部凭证或个人数据。
- 若发现安全问题，请按 [SECURITY.md](SECURITY.md) 的方式反馈。

## 许可证

本项目基于 [Apache License 2.0](LICENSE) 开源。

## 贡献

欢迎提交 Issue 与 Pull Request。请在提交前阅读 [CONTRIBUTING.md](CONTRIBUTING.md)，并确保新增代码不包含任何敏感数据或私有资产。
