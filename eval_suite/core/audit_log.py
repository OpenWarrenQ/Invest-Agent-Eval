"""Full-chain audit log for ``run_harness_eval.py``.

Why a dedicated writer instead of ``logging``
---------------------------------------------
The pipeline already prints a lot of progress to the console, and runner
stdout/stderr go to their own per-cell log files.  What was missing is one
stable, timestamped file that answers "which stage ran, in what order, with
what result, and how long did it take" after the console has scrolled away.

This module keeps that file deliberately dumb: one line per event, UTF-8,
flushed immediately, with a fixed pipe-separated shape so ``rg`` and ``awk``
work on it::

    2026-10-20 15:12:03.482 | INFO  | batch | 单题派发 | {"question": 7, ...}

Before :meth:`AuditLog.configure` is called the lines are buffered in memory.
``run_harness_eval._resolve_layout`` calls ``configure(<run_dir>/logs)`` once
the batch directory is known, so startup lines still land in the batch's own
log instead of being written to a directory that is later abandoned.
"""
from __future__ import annotations

import json
import shutil
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any


class AuditLog:
    """Append-only, line-oriented run log."""

    def __init__(self) -> None:
        self.path: Path | None = None
        self._fh: Any = None
        self._pending: list[str] = []
        self._lock = threading.Lock()
        self._session = datetime.now().strftime("%Y%m%d-%H%M%S")
        self._started = time.perf_counter()

    # -- lifecycle -----------------------------------------------------
    def configure(self, log_dir: str | Path, *, prefix: str = "run") -> Path:
        """Point the logger at ``<log_dir>``; safe to call more than once."""
        directory = Path(log_dir)
        target = directory / f"{prefix}_{self._session}.log"
        with self._lock:
            if self.path == target and self._fh is not None:
                return target
            self._close_locked()
            directory.mkdir(parents=True, exist_ok=True)
            self.path = target
            self._fh = open(target, "a", encoding="utf-8", newline="\n")
            banner = (
                f"# run_harness_eval audit log | session={self._session} | "
                f"python={__import__('sys').version.split()[0]}\n"
            )
            self._fh.write(banner)
            for line in self._pending:
                self._fh.write(line + "\n")
            self._pending.clear()
            self._fh.flush()
        return target

    def close(self) -> None:
        with self._lock:
            if self.path is None or self._fh is None:
                return
            try:
                self._fh.write(
                    f"{self._stamp()} | INFO  | main | 日志收尾 | "
                    f"{json.dumps({'elapsed_seconds': round(time.perf_counter() - self._started, 1)}, ensure_ascii=False)}\n"
                )
                self._fh.flush()
            finally:
                self._close_locked()
                # Copy to a stable name so a reader does not have to guess which
                # timestamp is "the latest run".  A copy (not a symlink) works on
                # Windows without developer mode.
                if self.path is not None:
                    try:
                        shutil.copyfile(self.path, self.path.parent / "latest.log")
                    except OSError:
                        pass

    def _close_locked(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            finally:
                self._fh = None

    # -- writing -------------------------------------------------------
    def _stamp(self) -> str:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]

    def _emit(self, line: str) -> None:
        with self._lock:
            if self._fh is None:
                self._pending.append(line)
                # A runaway command without a layout should not grow forever.
                if len(self._pending) > 5000:
                    del self._pending[:1000]
                return
            self._fh.write(line + "\n")
            self._fh.flush()

    def event(self, level: str, stage: str, message: str, **fields: Any) -> None:
        line = f"{self._stamp()} | {level.upper():<5} | {stage} | {message}"
        if fields:
            try:
                line += " | " + json.dumps(fields, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                line += " | " + repr(fields)
        self._emit(line)

    def info(self, stage: str, message: str, **fields: Any) -> None:
        self.event("INFO", stage, message, **fields)

    def warn(self, stage: str, message: str, **fields: Any) -> None:
        self.event("WARN", stage, message, **fields)

    def error(self, stage: str, message: str, **fields: Any) -> None:
        self.event("ERROR", stage, message, **fields)

    def exception(self, stage: str, exc: BaseException, **fields: Any) -> None:
        self.event(
            "ERROR", stage, f"{type(exc).__name__}: {exc}", **fields,
            traceback="".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-6000:],
        )

    # -- stage helpers -------------------------------------------------
    def stage_start(self, stage: str, message: str = "开始", **fields: Any) -> float:
        self.event("INFO", stage, message, event="start", **fields)
        return time.perf_counter()

    def stage_end(self, stage: str, started: float, *,
                  ok: bool = True, message: str = "结束", **fields: Any) -> None:
        self.event(
            "INFO" if ok else "WARN", stage, message,
            event="end", ok=bool(ok),
            elapsed_seconds=round(time.perf_counter() - started, 1), **fields,
        )


LOG = AuditLog()


def configure(log_dir: str | Path, *, prefix: str = "run") -> Path:
    return LOG.configure(log_dir, prefix=prefix)


def info(stage: str, message: str, **fields: Any) -> None:
    LOG.info(stage, message, **fields)


def warn(stage: str, message: str, **fields: Any) -> None:
    LOG.warn(stage, message, **fields)


def error(stage: str, message: str, **fields: Any) -> None:
    LOG.error(stage, message, **fields)


def exception(stage: str, exc: BaseException, **fields: Any) -> None:
    LOG.exception(stage, exc, **fields)


def stage_start(stage: str, message: str = "开始", **fields: Any) -> float:
    return LOG.stage_start(stage, message, **fields)


def stage_end(stage: str, started: float, *, ok: bool = True,
              message: str = "结束", **fields: Any) -> None:
    LOG.stage_end(stage, started, ok=ok, message=message, **fields)
