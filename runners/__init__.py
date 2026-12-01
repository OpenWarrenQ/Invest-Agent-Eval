"""各被测 Agent / Harness 的独立 trace 采集脚本。

这里刻意不导入任何 runner 模块：每个脚本都可以单独用
``python runners/<name>_trace_eval.py --help`` 运行，也可以由评测流水线
通过子进程调用。把它们放进包内，是为了让 ``pip install`` 后的发行版
仍然能找到 ``runners/`` 目录（见 ``eval_suite.core.config.runner_path``）。
"""
