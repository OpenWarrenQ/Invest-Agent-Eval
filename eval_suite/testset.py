"""兼容垫片：旧扁平路径 ``eval_suite.testset`` -> :mod:`eval_suite.ingest.testset`。

保留原因见 :mod:`eval_suite.config` 的同名说明；新代码请直接 import 新路径。
"""
from eval_suite.ingest.testset import *  # noqa: F401,F403
