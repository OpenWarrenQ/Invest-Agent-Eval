"""合同层与基础设施：全仓共用的定义与底座，不含任何评测逻辑。

- :mod:`eval_suite.core.config` 路径、网关、评委模型、价目表、权重与协议版本
- :mod:`eval_suite.core.layers` 三层评测的合同层（九维口径、状态词典、准入规则、发布条件）
- :mod:`eval_suite.core.llm` OpenAI 兼容客户端（流式、重试、模型回退）
- :mod:`eval_suite.core.audit_log` 全链路审计日志
- :mod:`eval_suite.core.usage_cost` 评测侧（评委 / 动态 Gold）用量与成本
- :mod:`eval_suite.core.scoring_inputs` 各层「允许读什么、不读什么」的静态清单
- :mod:`eval_suite.core.deliverables` 方案 §17 产出物索引
"""
