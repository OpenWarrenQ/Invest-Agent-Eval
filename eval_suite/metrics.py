"""兼容垫片：旧扁平路径 ``eval_suite.metrics`` -> :mod:`eval_suite.layer1.metrics`。

保留原因见 :mod:`eval_suite.config` 的同名说明；新代码请直接 import 新路径。
"""
from eval_suite.layer1.metrics import *  # noqa: F401,F403
