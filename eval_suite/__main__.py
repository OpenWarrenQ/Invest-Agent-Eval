"""``python -m eval_suite`` 的入口。"""
from __future__ import annotations

import sys

from eval_suite.cli import main


if __name__ == "__main__":
    sys.exit(main())
