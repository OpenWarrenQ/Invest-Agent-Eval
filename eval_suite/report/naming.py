"""Single source of truth for generated report and workbook filenames.

All generated filenames are ASCII-only so they stay portable across shells,
filesystems, CI systems, and archive tools.  The naming rule is:

    <prefix>_<test-set-label>_<batch>_<kind>.<ext>

Examples::

    Agent_Harness_Eval_smoke3_20261202-101500_main_report.html
    Agent_Harness_Eval_smoke3_20261202-101500_three_perspective_report.html
    Agent_Harness_Eval_smoke3_20261202-101500_evaluation_results.xlsx
    Agent_Harness_Eval_smoke3_20261202-101500_review_p1_detail.xlsx
"""
from __future__ import annotations

import re

#: Fixed prefix for machine-generated deliverables.
REPORT_STEM_PREFIX = "Agent_Harness_Eval"

#: Prefix used by batches generated before the ASCII-path migration.  It is
#: still recognised so old reports can be told apart from reviewer inputs.
LEGACY_REPORT_STEM_PREFIX = "Agent_Harness横评"
REPORT_STEM_PREFIXES = (REPORT_STEM_PREFIX, LEGACY_REPORT_STEM_PREFIX)

#: Chinese display names for the two review perspectives.  These are for UI
#: labels only; generated paths never use them.
PERSPECTIVE_CN = {"P1": "审阅一", "P2": "审阅二"}

#: ASCII kind suffixes used in generated filenames.
KIND_MAIN = "main_report"
KIND_THREE_VIEWS = "three_perspective_report"
KIND_RESULTS = "evaluation_results"
KIND_DETAIL_SUFFIX = "detail"

_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_UNDERSCORES_RE = re.compile(r"_+")


def perspective_cn(perspective: str) -> str:
    """``P1/P2`` -> ``审阅一/审阅二``; unknown values pass through."""
    return PERSPECTIVE_CN.get(str(perspective).upper(), str(perspective))


def report_label_slug(label: str) -> str:
    """Return a filesystem-safe ASCII token for a test-set or batch label.

    Non-ASCII characters (including Chinese test-set names) are collapsed to
    underscores.  Callers get an empty string when nothing ASCII remains, so
    they can choose their own fallback.
    """
    text = _SLUG_RE.sub("_", str(label or "").strip())
    return _UNDERSCORES_RE.sub("_", text).strip("._-")


def _strip_known_prefix(label: str) -> str:
    text = str(label or "").strip()
    for prefix in REPORT_STEM_PREFIXES:
        text = re.sub(rf"^{re.escape(prefix)}[_-]?", "", text, flags=re.I)
    return text


def report_stem(label: str, batch_id: str = "") -> str:
    """``Agent_Harness_Eval_<label>_<batch>`` with empty segments skipped."""
    label_slug = report_label_slug(_strip_known_prefix(label)) or "batch"
    batch_slug = report_label_slug(batch_id)
    parts = [REPORT_STEM_PREFIX, label_slug]
    if batch_slug:
        parts.append(batch_slug)
    return "_".join(parts)


def report_name(label: str, batch_id: str, kind: str, ext: str) -> str:
    """Full filename: ``<stem>_<kind><ext>`` (no Chinese, no full-width brackets)."""
    suffix = ext if ext.startswith(".") else f".{ext}"
    kind_slug = report_label_slug(kind) or "report"
    return f"{report_stem(label, batch_id)}_{kind_slug}{suffix}"


def detail_name(label: str, batch_id: str, perspective: str) -> str:
    """Workbook filename for a per-perspective review detail export."""
    token = str(perspective or "").strip().lower() or "p"
    return report_name(label, batch_id, f"review_{token}_{KIND_DETAIL_SUFFIX}", ".xlsx")


def results_name(label: str, batch_id: str, ext: str = ".xlsx") -> str:
    """Filename for the single workbook that contains P0/P1/P2 results."""
    return report_name(label, batch_id, KIND_RESULTS, ext)


def is_harness_report(path) -> bool:
    """True for a report produced by this repository (new or legacy prefix)."""
    name = str(getattr(path, "name", path))
    lowered = name.lower()
    return any(lowered.startswith(prefix.lower()) for prefix in REPORT_STEM_PREFIXES)


def selftest() -> list[str]:
    """Generated names must be ASCII-only, stable, and recognisable."""
    problems: list[str] = []

    def expect(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    cn_label = "Smoke12_\u4e2d\u6587\u9898\u96c6"
    cn_only = "\u4e2d\u6587\u9898\u96c6"
    ascii_name = report_name(cn_label, "20261202-101500", KIND_MAIN, ".html")
    expect(ascii_name ==
           "Agent_Harness_Eval_Smoke12_20261202-101500_main_report.html",
           f"non-ASCII label not slugged as expected: {ascii_name}")
    expect(ascii_name.isascii(), f"generated name is not ASCII: {ascii_name}")
    for name in (
        report_name(cn_only, "20261202-101500", KIND_THREE_VIEWS, "html"),
        detail_name(cn_only, "20261202-101500", "P2"),
        results_name(cn_only, "20261202-101500"),
    ):
        expect(name.isascii(), f"generated name is not ASCII: {name}")
        expect("\uff08" not in name and "\uff09" not in name,
               f"generated name contains full-width brackets: {name}")
    expect(detail_name("ARCH", "B1", "P1") ==
           "Agent_Harness_Eval_ARCH_B1_review_p1_detail.xlsx",
           "detail workbook name does not match the convention")
    expect(results_name("ARCH", "B1") ==
           "Agent_Harness_Eval_ARCH_B1_evaluation_results.xlsx",
           "results workbook name does not match the convention")
    expect(report_stem(REPORT_STEM_PREFIX + "_ARCH", "B1") ==
           "Agent_Harness_Eval_ARCH_B1",
           "known prefix was duplicated in the stem")
    expect(report_stem("\u4e2d\u6587", "B1") ==
           "Agent_Harness_Eval_batch_B1",
           "pure non-ASCII label should fall back to batch")
    expect(is_harness_report("Agent_Harness_Eval_x_main_report.html"),
           "new report prefix was not recognised")
    expect(is_harness_report(LEGACY_REPORT_STEM_PREFIX + "_old.html"),
           "legacy report prefix was not recognised")
    expect(not is_harness_report("P1-review.xlsx"),
           "reviewer input was misclassified as a generated report")
    return problems
