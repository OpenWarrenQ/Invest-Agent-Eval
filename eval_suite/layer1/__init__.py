"""Layer 1 答案质量：绝对分（1A）、相对比较（1B）、一致性复核（1C）。

- :mod:`eval_suite.layer1.judge` 1A 匿名单盲双评委打分与共识
- :mod:`eval_suite.layer1.comparison` 1B 多答案匿名单盲比较（只出相对次序，不出分）
- :mod:`eval_suite.layer1.listwise` 1B 逐题比较收敛成三平台对比表
- :mod:`eval_suite.layer1.consistency` 1C 评分一致性复核（发现异常，不改分）
- :mod:`eval_suite.layer1.validators` 确定性校验器（含修复后的冻结评测器）
- :mod:`eval_suite.layer1.metrics` 时间 / token / 工具 / 成本的客观测量
- :mod:`eval_suite.layer1.requirements` 方案 §9.2 要求展开
"""
