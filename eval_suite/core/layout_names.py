"""Batch sub-directory names: ASCII first, legacy names as fallback.

Generated batches use ASCII-only directory names. Batches produced before
2026-12 used Chinese names; when re-reading such a batch (``--run-dir``) the
legacy directory must still be found, otherwise the stage silently reads an
empty directory.
"""
from __future__ import annotations

from pathlib import Path

#: ASCII name -> historical directory name.
LEGACY_DIR_NAMES: dict[str, str] = {
    '01_traces': '01_跑批trace',
    '02_artifacts': '02_中间产物',
    '03_compiled_assets': '03_编译资产',
    '04_runlogs': '04_归一化runlog',
    '05_evaluation': '05_评测中间结果',
    '06_reports': '06_评测结果',
}


def batch_dir(root: Path | str, name: str) -> Path:
    """Resolve a batch sub-directory, preferring the ASCII name.

    The historical directory wins only when the ASCII one is absent and the
    legacy directory actually exists. Otherwise the ASCII path is returned --
    even if nothing exists yet -- so a new batch never creates Chinese names.
    """
    base = Path(root)
    preferred = base / name
    if preferred.exists():
        return preferred
    legacy_name = LEGACY_DIR_NAMES.get(name)
    if legacy_name:
        legacy = base / legacy_name
        if legacy.is_dir():
            return legacy
    return preferred
