"""每一层评分"允许读什么、明确不读什么"的静态清单。

这份清单只描述**取数边界**，不是分数构成：它随每次报告一起落盘，这样读者
不必打开方案正文就能核对"结果分有没有偷看过程分""相对比较有没有偷看绝对分"。
Excel ``09_版本与审计`` 与 HTML「方法与限制」页渲染的是同一份常量——两处若各
写一份，迟早会出现一处改了、另一处还停在旧口径的情况。
"""
from __future__ import annotations

#: (层级, 参与评分的内容, 明确不读)
SCORING_INPUTS: tuple[tuple[str, str, str], ...] = (
    (
        "Layer 1A 单答案绝对评分",
        "Agent 最终答复与附件；Gold 四级来源（优先级从高到低：逐题策展断言 → 本批独立重拓 Gold → "
        "Claude 动态 Gold → 冻结 gold_evidence（须过同期闸））；judge_rubric 的维度定义、锚点与权重；"
        "validators 的确定性规则与封顶；task.json 的交付要求。",
        "不读其他平台答案；不读 Layer 1B 名次；不读 Layer 2 过程分。",
    ),
    (
        "Layer 1B 多答案相对比较",
        "各平台同题答案（匿名 C01…CN，顺序按 (评委, 比较组) 哈希重排）；题面；"
        "冻结的比较合同：交付要求、维度与权重、取舍优先级、HardGate 规则、最低交付条款（directives）。",
        "不读 Gold 数值、绝对分、Layer 2 过程分与平台名；名次不折算成 0—5 或 0—100 分；"
        "不引入比较期新造的判据。",
    ),
    (
        "Layer 1C 一致性复核",
        "Layer 1A 的逐维分与理由、Layer 1B 的相对关系、证据登记、HardGate 状态。",
        "只标异常，不改分、不改排名、不改权重；异常处置留给人工裁决。",
    ),
    (
        "Layer 2 过程质量",
        "归一化 runlog 的工具调用/事件/状态/时间/token；process_contract 的 T/P/V/R；"
        "efficiency_budgets 预算；失败与重跑记录；可比性声明。",
        "不读答案文本好坏；不因平台名或工具名给分；环境不可比时效率不排名。",
    ),
    (
        "Layer 3A 评分前准入",
        "task / answer / gold 三包；contract；bundle_index；原始 trace 与附件。",
        "不读任何评分结果——它回答的是「这批能不能评」。",
    ),
    (
        "Layer 3B 评分后可信性",
        "eval_results；layer3a_report；layer1b_comparison；adjudications；runlogs。",
        "不重新评价答案质量；只查评分是否按冻结合同算对。",
    ),
    (
        "HardGate",
        "Judge / Validator 产生的候选；Gold 与答案原文证据；人工裁决记录。",
        "确认前不改写普通分；封顶只在人工裁决后按冻结政策执行。",
    ),
    (
        "发布门禁",
        "三层结论、运行分母（计划 = 有效 + 受限 + 失败）、版本/哈希、必审项状态。",
        "只决定「能不能发布」，不改任何维度分；检查器 FAIL 不等于 Agent 得低分。",
    ),
)
