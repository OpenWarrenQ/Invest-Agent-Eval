"""输入侧：题集、冻结资产、评分资产编译与轨迹归一化。

- :mod:`eval_suite.ingest.testset` 题集工作簿 -> 题目记录
- :mod:`eval_suite.ingest.assets` 冻结 RETRO36 资产与冻结校验器引擎的装载
- :mod:`eval_suite.ingest.compile_rubrics` 题目元数据 -> 逐题评分 bundle（确定性，无 LLM）
- :mod:`eval_suite.ingest.runlog` 轨迹工作簿 -> ``harness-runlog/2.2.1`` 记录
"""
