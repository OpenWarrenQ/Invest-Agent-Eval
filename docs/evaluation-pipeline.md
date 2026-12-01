# 评测流程与架构

本文说明 `invest-agent-eval` 的流水线阶段、各阶段的数据契约，以及产物如何落盘。它面向需要理解或扩展评测引擎的开发者；日常使用请看 [README](../README.md)。

## 设计目标

1. **可比性**：同一道题在同一时间窗口发给所有被测平台；评测、比较、门禁都基于同一批冻结输入。
2. **可复现**：题集、选择结果、配置来源随批次冻结；Judge 输出可缓存复用；随机抽题可固定种子。
3. **可审计**：每个阶段写日志，最终报告包含「版本与审计」信息。
4. **可离线重出**：报告阶段只读已落盘的中间产物，不再次调用模型。

## 阶段总览

```text
题集工作簿
  │
  ▼
[1] batch        同步派发 → 采集 trace
  │
  ▼
[2] compile      题集 + 评分资产 → 每题的评分包 / 过程合同 / 动态 Gold
  │
  ▼
[3] eval         Layer 1A：双评委 + 确定性校验 → 绝对分
  │
  ├─▶ admission  Layer 3A：准入
  │
  ├─▶ compare    Layer 1B：匿名单盲比较（只看相对优劣）
  │     │
  │     ▼
  ├─▶ consistency Layer 1C：一致性复核（不改分）
  │
  ├─▶ process    Layer 2：过程质量
  │
  ├─▶ validity   Layer 3B：可信性与发布门禁
  │
  ▼
[4] report       Excel + HTML（主报告 / 三视角报告）
```

`all` 子命令按上述顺序串联；每个阶段也可用独立子命令单独运行。

## 阶段一：跑批（batch）

- 输入：题集、被测平台集合、Gold 生成者。
- 行为：把同一题**同时**派发给所有被测平台与动态 Gold 生成者；采集每格的 trace 与附件。
- 关键控制：
  - 同步派发（默认），避免平台之间时间错位。
  - 活性判据：`--idle-stall`（无进展）、`--inflight-stall`（在途静默）、`--dsh-approval-stall`（审批挂起）。
  - 统一截止：`--deadline`（`0` = 不启用）。
  - 补跑：`repair` 可整题重发（默认）或只补不合格的格子。
- 产物：`01_traces/`、`02_artifacts/`。

## 阶段二：编译（compile）

- 输入：题集、评分资产包。
- 行为：把题目元数据与冻结评分资产编译成每题的评分包（rubric bundle）与过程合同；如有动态 Gold，一并生成。
- 产物：`03_compiled_assets/`。

评分资产包结构：

```text
<scoring-root>/
├── config/scorecards*.json
├── config/validator-judge-contract*.json
├── runtime/smoke12_validator_engine.py
└── assets/<task_id>/...
```

## 阶段三：评测（eval）

- 输入：编译资产、trace。
- 行为：
  - 把 trace 归一化为 `runlog`（`04_runlogs/runlogs.jsonl`）。
  - Layer 1A：确定性校验 + 双 LLM 评委匿名评分，合成共识。
  - 计算时延、Token、工具调用与成本等指标。
- 产物：`05_evaluation/eval_results.json`。

## 门禁与比较

| 层 | 子命令 | 作用 | 是否改分 |
| --- | --- | --- | --- |
| Layer 3A | `admission` | 判断本批是否具备评分与比较的基本条件 | 否 |
| Layer 1B | `compare` | 匿名单盲比较，只产出相对结论 | 否 |
| Layer 1C | `consistency` | 检查绝对分与相对结论是否同一把尺子 | 否 |
| Layer 2 | `process` | 功能路径、失败恢复、执行效率 | 否（独立过程分） |
| Layer 3B | `validity` | 评分可信性与发布门禁 | 否 |

顺序约束：

- `compare` 必须在**没有读取绝对分**的前提下组装比较包。
- `consistency` 只有在比较结论封存之后才允许读取绝对分。
- `validity` 依赖 `compare` 与 `adjudicate` 的产物。

## 人工裁决与修正

- `adjudicate` 生成待裁决清单。HardGate 候选在人工确认前保持 `pending`，不会提前封顶。
- `manual-report` / `tri-report` 回读人工修正工作簿，重算并生成独立报告，**不修改原始 `eval_results.json`**。

## 数据契约

| 数据 | 位置 | 说明 |
| --- | --- | --- |
| 题集 | 用户提供 | 按表头名解析，任务 ID 为全局主键 |
| 评分资产 | 用户提供 | 打分卡、双评委合同、规则引擎、题目素材 |
| trace | `01_traces/` | 各平台原始事件流与结果工作簿 |
| runlog | `04_runlogs/runlogs.jsonl` | 归一化后的逐条运行记录 |
| 编译资产 | `03_compiled_assets/` | 每题评分包、过程合同、动态 Gold |
| 评测结果 | `05_evaluation/eval_results.json` | 绝对分、诊断与成本 |
| 报告 | `06_reports/` | 工作簿与 HTML |

## 仓库模块地图

| 子包 | 职责 |
| --- | --- |
| `core` | 配置、指标词汇、LLM 客户端、审计日志、成本、评分输入约束 |
| `ingest` | 题集解析、资产导入、评分包编译、runlog 归一化 |
| `gold` | 动态 Gold、独立重拓、字段级 Gold 对照、参考材料 |
| `layer1` | 双评委、确定性校验、指标、需求展开、盲比、一致性 |
| `layer2` | 过程合同、过程质量、失败画像 |
| `layer3` | 准入、可信性、人工裁决 |
| `scoring` | 合成、权重、HardGate、视角 |
| `report` | Excel、HTML、三视角、人工修正 |

`core/layers.py` 是所有维度 ID 与门禁规则的唯一出处；`core/scoring_inputs.py` 规定每一层「可以读 / 不得读」哪些字段。修改评分口径时优先改这两处，而不是在报告层临时拼装。

## 扩展指引

- **新增平台**：在 `runners/` 增加采集脚本，在 `core/config.py` 注册平台与脚本，必要时增加 `[runners.<name>]` 配置。
- **新增维度**：在 `core/layers.py` 定义指标与门禁关系，并在 `scoring/` 与 `report/` 中接入。
- **新增资产格式**：在 `ingest/` 增加解析与编译逻辑，保持 runlog 与评分包契约不变。