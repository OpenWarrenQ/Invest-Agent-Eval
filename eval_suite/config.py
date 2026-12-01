"""兼容垫片：旧扁平路径 ``eval_suite.config`` -> :mod:`eval_suite.core.config`。

``eval_suite`` 的模块已按流水线阶段归入各子包（见 :mod:`eval_suite` 的模块地图）。
仓库外的历史脚本（例如运行根目录下的 ``run_round2_batch.py``）仍按旧路径导入，
本文件让它们继续可用；**新代码请直接 import 新路径**。
"""
from eval_suite.core.config import *  # noqa: F401,F403
