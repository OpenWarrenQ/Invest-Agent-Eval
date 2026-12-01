#!/usr/bin/env python
"""兼容入口：等价于 ``python -m eval_suite``。

保留这个文件是为了不打断既有脚本与文档中的命令::

    python run_harness_eval.py all --sample 3

新代码建议直接使用模块入口::

    python -m eval_suite all --sample 3
"""
from __future__ import annotations

import sys
from pathlib import Path

# 允许在未安装包的情况下，直接从仓库根运行本文件。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from eval_suite.cli import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
