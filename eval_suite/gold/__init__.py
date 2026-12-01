"""正确性对照的 Gold 来源与字段级适配。

- :mod:`eval_suite.gold.dynamic_gold` 本批 Gold 生成者（Claude）的作答 -> 本批动态 Gold
- :mod:`eval_suite.gold.rebuild_gold` 按当批时点独立重拓 Gold
- :mod:`eval_suite.gold.gold_adapter` 字段级 Gold 对照，喂给正确性校验器
- :mod:`eval_suite.gold.correctness_assertions` 逐题手工策展的正确性判据
- :mod:`eval_suite.gold.reference_answers` 注入 Judge 包的人工 Gold 参考材料
- :mod:`eval_suite.gold.static_gold` 前三轮评分资产包里的**静态历史** Gold
  （降级标注，只作取数口径与历史锚点，不参与正确性判定）
"""
