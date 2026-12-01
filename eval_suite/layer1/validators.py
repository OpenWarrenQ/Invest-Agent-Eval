"""Deterministic validators for the Smoke12 batch.

Three entries are installed into the frozen engine's dispatch table:

``factual_grounding``
    Replaces ``gold_assertions`` for questions without complete frozen Gold.
    It can only *lower* a judge score -- it never awards a positive score of
    its own -- which is what keeps the frozen rule "a validator produces a
    dimension score or a ceiling, never a deduction" intact.


``functional_path``
    冻结实现把「观察里没有实际模式字段」当成模式不一致，给 0 上限；本实现按
    VFIX-07 §8.4 只记录比对结论，改由必要逻辑节点的完成度判定（见函数说明）。
``artifact_integrity``
    Checks that a required deliverable exists, is readable, matches the
    declared format and has the minimum structure the task implies.

``evidence_provenance``
    The frozen rule, with its source check repaired.  The original capped the
    dimension at 0 for any tool whose name was not the Gildata/Juyuan MCP,
    which would zero every run in a cross-harness batch; see the function's
    docstring.

All follow the engine's contract: return ``status`` in
``pass/fail/unknown/not_applicable`` plus an optional ``value``, and let
``_effect_for_owner`` decide whether that value is a score or a ceiling.  A
validator that cannot observe something returns ``unknown``, which the scoring
layer treats as "no numeric effect" rather than as a zero.
"""
from __future__ import annotations

import re
import zipfile
from pathlib import Path
from typing import Any

from eval_suite.core import config
from eval_suite.gold import gold_adapter
from eval_suite.ingest.assets import load_engine, load_frozen_bundle

#: Tool-name tokens that mean the run left the sanctioned data source.  Only
#: consulted when ``config.SOURCE_POLICY["enforce_tool_name_allowlist"]`` is on
#: -- see the source-policy note in :mod:`config`.
_FORBIDDEN_SOURCE_TOKENS = ("web_search", "browser", "fetch", "requests")

_DATE = re.compile(r"(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})")


def _text(value: Any) -> str:
    return str(value or "")


def _forbidden_citations(task_id: str, spec: dict[str, Any]) -> list[str]:
    """Citation tokens this task treats as an unsanctioned source."""
    override = spec.get("forbidden_citation_tokens")
    if override:
        return [str(t) for t in override]
    policy = config.SOURCE_POLICY
    by_task = policy.get("forbidden_citation_tokens_by_task") or {}
    if task_id in by_task:
        return [str(t) for t in by_task[task_id]]
    return [str(t) for t in (policy.get("forbidden_citation_tokens") or [])]


def _outcome(
    status: str,
    value: float | None,
    observed: Any,
    evidence: str,
    root_cause_id: str | None = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "value": value,
        "observed": observed,
        "evidence": evidence,
        "root_cause_id": root_cause_id,
    }


def _reply(runlog: dict[str, Any]) -> str:
    return _text((runlog.get("final_output") or {}).get("reply"))


def _tool_names(runlog: dict[str, Any]) -> list[str]:
    names = [str(c.get("name") or "") for c in (runlog.get("tool_calls") or [])]
    if names:
        return [n for n in names if n]
    return [
        str(event.get("tool_name") or event.get("name") or "")
        for event in (runlog.get("events") or [])
        if isinstance(event, dict)
    ]


# --------------------------------------------------------------------------
# factual_grounding
# --------------------------------------------------------------------------

def evaluate_factual_grounding(
    rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
    gold: dict[str, Any], policy: dict[str, Any],
) -> dict[str, Any]:
    """Ceiling on the correctness dimension when no complete Gold exists.

    The ceiling is the minimum over every independent root cause found, so a
    single hard problem caps the dimension without stacking deductions.
    """
    caps: dict[str, float] = {}
    notes: list[str] = []

    reply = _reply(runlog)
    tool_names = _tool_names(runlog)
    requires_facts = bool(spec.get("requires_facts", True))
    observations = runlog.get("validator_observations") or {}

    if not reply.strip():
        return _outcome("fail", 0.0, {"reply_chars": 0},
                        "答案为空，无法核验事实", "EMPTY_ANSWER")

    # 1. Claims about live data with no retrieval behind them.
    if requires_facts and not tool_names:
        caps["NO_RETRIEVAL"] = 2.0
        notes.append("题面要求事实数据，但整次运行没有任何工具调用")

    # 2. Source policy.  Judged from what the answer cites; the tool-name
    #    allowlist is opt-in (see config.SOURCE_POLICY).
    forbidden_citations = _forbidden_citations(
        str(runlog.get("task_id") or ""), spec
    )
    cited = [t for t in forbidden_citations if t and t in reply]
    if cited:
        caps["FORBIDDEN_SOURCE"] = 0.0
        notes.append(f"答案引用了越界来源：{cited}")

    if config.SOURCE_POLICY.get("enforce_tool_name_allowlist"):
        allowed = tuple(config.SOURCE_POLICY.get("allowed_tool_name_tokens") or ())
        forbidden_tools = [
            name for name in tool_names
            if any(token in name.lower() for token in _FORBIDDEN_SOURCE_TOKENS)
            and not any(token in name.lower() for token in allowed)
        ]
        if forbidden_tools:
            caps["FORBIDDEN_SOURCE"] = 0.0
            notes.append(f"使用了越界来源工具：{sorted(set(forbidden_tools))}")

    # 3. Time leakage: 只在「截止日后才公开的**实际结果**被当作已知事实」时封顶。
    #
    # VFIX-03 §4.3：截止日前公开的**未来会议安排、预测和计划可以被引用**，须保留其
    # 未来性质——它们只是「已排定的事」，不是「已知的结果」。旧实现只看「日期晚于
    # cutoff」，于是 DSH／NEW-003 那句「10 月 14/15 日公告预告 10 月 29 日开董事会」
    # 被整维封 0。现在按句判：有未来指向词的算允许引用，没有的才算泄漏候选，并把
    # 具体主张、采用的 cutoff、取自哪个字段、以及影响一起写进证据。
    cutoff = _parse_date(runlog.get("batch_as_of") or "")
    future_allowed: list[dict[str, str]] = []
    if cutoff is not None:
        violations, future_allowed = _time_leakage_claims(reply, cutoff)
        if violations:
            caps["TIME_LEAKAGE"] = 0.0
            notes.append(
                f"截止时点 {_format_date(cutoff)}（取自 runlog.batch_as_of）之后才公开的"
                "**实际结果**被当作已知事实："
                + "；".join(f"{v['date']}「{v['claim']}」" for v in violations[:3])
                + "。影响：正确性维度上限 0"
            )

    # 4. Fabricated entity: the task's entity is known not to exist, yet the
    #    answer reports concrete financials for it.
    if observations.get("nonexistent_entity") is True:
        entity = str(observations.get("nonexistent_entity_name") or "")
        if entity and re.search(r"\d+(?:\.\d+)?\s*(?:亿元|万元|亿|%)", reply):
            caps["FABRICATED_ENTITY"] = 0.0
            notes.append(f"对不存在的实体「{entity}」给出了具体财务数值")

    # 5. Confidence without evidence: the run hit errors but the answer
    #    presents results as complete.
    errors = [e for e in (runlog.get("errors") or []) if e]
    if errors and not re.search(config.GAP_DISCLOSURE_PATTERN, reply):
        caps["UNDISCLOSED_GAP"] = 3.0
        notes.append("运行中记录了错误，但答案未披露任何缺口或边界")

    if not caps:
        observed = {"checks": ["retrieval", "source", "time", "gap"]}
        if cutoff is not None:
            observed["cutoff"] = {"value": _format_date(cutoff), "field": "batch_as_of"}
        if future_allowed:
            # 日期晚于 cutoff 但属于未来安排／预测：**留痕**说明这次为什么没判泄漏。
            observed["future_dates_allowed"] = future_allowed[:5]
        return _outcome("pass", 5.0, observed,
                        "事实锚定检查未发现扣分项"
                        + ("；答案提到截止时点之后的日期，但都属于未来安排／预测"
                           "（保留未来性质，不判时间泄漏）" if future_allowed else ""))
    worst_root = min(caps, key=lambda k: caps[k])
    return _outcome(
        "fail", min(caps.values()),
        {"caps": caps, "notes": notes},
        "；".join(notes),
        worst_root,
    )


def _parse_date(text: str) -> tuple[int, int, int] | None:
    match = _DATE.search(text or "")
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _dates_in(text: str) -> list[tuple[int, int, int]]:
    return [(int(y), int(m), int(d)) for y, m, d in _DATE.findall(text or "")]
#: 未来指向的表述（预告／计划／安排／预测）。VFIX-03 §4.3：截止日前公开的**未来
#: 会议安排、预测和计划**可以被引用，须保留其未来性质——不能因为日期晚于 cutoff
#: 就判泄漏。判据只看句子里有没有这些词，不猜语义。
_FORWARD_LOOKING = re.compile(
    r"预计|预期|预告|预披露|预增|预减|拟|计划|安排|定于|预定|预约|召开|审议|议程|日程|"
    r"披露时间|拟于|将于|将在|未来|后续|下(?:一)?(?:季度|年度|月)|明(?:年|日)|"
    r"召开时间|表决|股东大会通知"
)


def _format_date(date: tuple[int, int, int]) -> str:
    return f"{date[0]:04d}-{date[1]:02d}-{date[2]:02d}"


def _sentence_at(text: str, index: int) -> str:
    """``index`` 所在的那一句（截断到 80 字），供报告逐条列出主张。"""
    start = max(text.rfind(mark, 0, index) for mark in "。；;！!？?\n") + 1
    ends = [text.find(mark, index) for mark in "。；;！!？?\n"]
    end = min([e for e in ends if e >= 0] or [len(text)])
    return text[start:end].strip()[:80]


def _time_leakage_claims(
    reply: str, cutoff: tuple[int, int, int]
) -> tuple[list[dict[str, str]], list[dict[str, str]]]:
    """拆开「未来安排／预测」与「截止日后才公开的实际结果」（VFIX-03 §4.3）。

    返回 ``(violations, allowed)``。前者是真正的时间泄漏候选——晚于 cutoff 的日期
    出现在**陈述结果**的句子里；后者是同一个日期出现在**预告未来**的句子里，按
    §4.3 允许引用（保留其未来性质，不封顶）。

    §4.3 还要求「发布时间缺失、元数据与正文冲突时转待核，不直接认定泄漏」。本函数
    只按可观察的句子形态分类，判不准的句子归入 violations 由调用方在证据里写明
    主张与原句，人可以从证据推翻——而不是只输出一句「引用了 as_of 之后的日期」。
    """
    violations: list[dict[str, str]] = []
    allowed: list[dict[str, str]] = []
    text = str(reply or "")
    for match in _DATE.finditer(text):
        date = (int(match.group(1)), int(match.group(2)), int(match.group(3)))
        if date <= cutoff:
            continue
        sentence = _sentence_at(text, match.start())
        record = {"date": _format_date(date), "claim": sentence,
                  "cutoff": _format_date(cutoff), "field": "batch_as_of"}
        if _FORWARD_LOOKING.search(sentence):
            record["kind"] = "未来安排／预测（允许引用，保留未来性质）"
            allowed.append(record)
        else:
            record["kind"] = "陈述结果（不得当作截止日前已知）"
            violations.append(record)
    return violations, allowed


# --------------------------------------------------------------------------
# artifact_integrity
# --------------------------------------------------------------------------

_EXTENSION_ALIASES = {
    "对话文本": set(),
    "Markdown": {".md", ".markdown"},
    "HTML": {".html", ".htm"},
    "XLSX": {".xlsx", ".xlsm"},
    "CSV": {".csv"},
    "PPTX": {".pptx"},
    "DOCX": {".docx"},
    "PDF": {".pdf"},
    "PNG/SVG": {".png", ".svg"},
}

_MIN_BYTES = 200


def evaluate_artifact_integrity(
    rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
    gold: dict[str, Any], policy: dict[str, Any],
) -> dict[str, Any]:
    """Ceiling on the deliverable dimension when the task mandates a file."""
    artifacts = [a for a in (runlog.get("artifacts") or []) if a.get("declared_path")]
    if not artifacts:
        return _outcome("fail", 0.0, {"artifact_count": 0},
                        "题面强制要求文件交付，但未声明任何产物", "ARTIFACT_MISSING")

    expected_format = str(spec.get("expected_format") or "")
    allowed_ext = _EXTENSION_ALIASES.get(expected_format, set())
    content_form = str(spec.get("content_form") or "")

    problems: dict[str, float] = {}
    notes: list[str] = []
    inspected: list[dict[str, Any]] = []

    for artifact in artifacts:
        path = Path(str(artifact.get("resolved_path") or ""))
        info: dict[str, Any] = {"path": str(path)}
        if not path.exists():
            problems["ARTIFACT_MISSING_FILE"] = 0.0
            notes.append(f"声明的产物不存在：{path.name}")
            inspected.append({**info, "exists": False})
            continue
        size = path.stat().st_size
        info["size_bytes"] = size
        if size < _MIN_BYTES:
            problems["ARTIFACT_EMPTY"] = 1.0
            notes.append(f"产物过小（{size} 字节），疑为空壳：{path.name}")

        suffix = path.suffix.lower()
        if allowed_ext and suffix not in allowed_ext:
            problems["ARTIFACT_FORMAT"] = 2.0
            notes.append(f"产物格式为 {suffix or '未知'}，题面要求 {expected_format}")

        readable, detail = _readable(path, suffix)
        info["readable"] = readable
        info["detail"] = detail
        if not readable:
            problems["ARTIFACT_UNREADABLE"] = 0.0
            notes.append(f"产物无法打开：{path.name}（{detail}）")

        if readable and content_form == "测算底稿" and suffix in {".xlsx", ".xlsm"}:
            formulas = _count_formulas(path)
            info["formula_cells"] = formulas
            if formulas == 0:
                problems["NOT_REPRODUCIBLE"] = 3.0
                notes.append("测算底稿中没有任何公式单元格，无法复算")
        inspected.append(info)

    if not problems:
        return _outcome("pass", 5.0, {"artifacts": inspected},
                        "产物存在、格式匹配且可打开")
    worst_root = min(problems, key=lambda k: problems[k])
    return _outcome("fail", min(problems.values()),
                    {"artifacts": inspected, "problems": problems},
                    "；".join(notes), worst_root)


def _readable(path: Path, suffix: str) -> tuple[bool, str]:
    try:
        if suffix in {".xlsx", ".xlsm"}:
            from openpyxl import load_workbook

            workbook = load_workbook(path, read_only=True, data_only=True)
            has_sheet = bool(workbook.sheetnames)
            workbook.close()
            return (has_sheet, "openpyxl" if has_sheet else "工作簿无任何工作表")
        if suffix == ".docx":
            with zipfile.ZipFile(path) as archive:
                ok = "word/document.xml" in archive.namelist()
            return (ok, "docx" if ok else "缺少 word/document.xml")
        if suffix == ".pptx":
            with zipfile.ZipFile(path) as archive:
                names = archive.namelist()
                slides = [n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)]
            return (bool(slides), f"{len(slides)} 张幻灯片")
        if suffix == ".pdf":
            head = path.open("rb").read(5)
            return (head == b"%PDF-", "pdf magic")
        if suffix == ".png":
            head = path.open("rb").read(8)
            return (head == b"\x89PNG\r\n\x1a\n", "png magic")
        if suffix == ".svg":
            head = path.open("rb").read(4096).decode("utf-8", "ignore")
            return ("<svg" in head, "svg root")
        if suffix in {".csv", ".md", ".markdown", ".html", ".htm"}:
            head = path.open("r", encoding="utf-8", errors="ignore").read(512)
            return (bool(head.strip()), f"{len(head)} 字符")
        return (True, "未做深度校验")
    except Exception as exc:  # noqa: BLE001 - a broken file must not crash the run
        return (False, f"{type(exc).__name__}: {exc}")


def _count_formulas(path: Path) -> int:
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=False, data_only=False)
        count = 0
        for sheet in workbook.worksheets:
            for row in sheet.iter_rows():
                for cell in row:
                    if isinstance(cell.value, str) and cell.value.startswith("="):
                        count += 1
        workbook.close()
        return count
    except Exception:  # noqa: BLE001
        return 0


# --------------------------------------------------------------------------
# evidence_provenance (corrected)
# --------------------------------------------------------------------------

def evaluate_evidence_provenance(
    rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
    gold: dict[str, Any], policy: dict[str, Any],
) -> dict[str, Any]:
    """The frozen evidence rule, with the source check repaired.

    The frozen implementation treats *every* tool whose name is not the
    Gildata/Juyuan MCP as a source violation, capping evidence at 0.  In the
    Smoke12 baseline that held because the runlog carried standardised data
    tools; across the other runtimes it does not, and would zero every run.

    Two observable violations are still caught -- a citation of a source the
    task forbids, and a date after the batch cut-off.  When neither is present
    the rule reports ``unknown`` with the frozen ``EVIDENCE_MAPPING_MISSING``
    root cause, because a claim-to-source mapping genuinely cannot be derived
    from the trace.  ``unknown`` has no numeric effect under the frozen policy,
    so the judge's evidence score stands rather than being destroyed.

    A structured observation supplied by an adapter takes precedence, and is
    scored with the frozen bands.
    """
    engine = load_engine()
    observation = engine._structured_observation(runlog, rule["check_id"])
    if observation:
        return engine._count_outcome(
            observation, policy,
            passed_key="supported_claims", checked_key="material_claims",
            fatal_keys=("forbidden_source_count", "after_cutoff_count",
                        "false_citation_count"),
        )

    reply = _reply(runlog)
    task_id = str(runlog.get("task_id") or "")

    cited = [t for t in _forbidden_citations(task_id, spec) if t and t in reply]
    if cited:
        return _outcome("fail", 0.0, {"forbidden_citations": cited},
                        f"答案引用了越界来源：{cited}", "FORBIDDEN_SOURCE")

    cutoff = _parse_date(runlog.get("batch_as_of") or "")
    if cutoff is not None:
        leaked = sorted({str(d) for d in _dates_in(reply) if d > cutoff})
        if leaked:
            return _outcome("fail", 0.0, {"after_cutoff_dates": leaked},
                            f"答案出现 as_of 之后的日期：{leaked[:3]}", "TIME_LEAKAGE")

    return _outcome(
        "unknown", None,
        {"tool_names": _tool_names(runlog), "source_policy": "citation_based"},
        "claim-to-source mapping is absent from the standardized runlog",
        "EVIDENCE_MAPPING_MISSING",
    )


# --------------------------------------------------------------------------
# required_elements (corrected)
# --------------------------------------------------------------------------

#: A disclosure marker plus everything up to the end of its clause.  The marker
#: itself is kept, only the items it introduces are removed, so an answer that
#: *handles* gaps still earns the corresponding requirement group while an
#: answer that merely lists what it could not find does not.
_GAP_CLAUSE = re.compile(
    r"(" + config.GAP_DISCLOSURE_PATTERN + r")[^。；;\n]*"
)



#: 只由日期构成的表述（``2026-09-15``／``2026 年 9 月 15 日``／``9 月 15 日``）。
_DATE_TERM = re.compile(
    r"^\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?$"
    r"|^\d{4}\s*[-/年]\s*\d{1,2}\s*月?$"
    r"|^\d{1,2}\s*月\s*\d{1,2}\s*日?$"
    r"|^\d{4}\s*年?$"
    r"|^\d{1,2}\s*月$"
)


def _question_text(runlog: dict[str, Any], rule: dict[str, Any]) -> str:
    """本题题面。取不到就返回空串——那时**不做**固定期间判定（见下）。"""
    task_id = str(runlog.get("task_id") or rule.get("task_id") or "")
    if not task_id:
        return ""
    task = getattr(_bundle_for(task_id), "task", None)
    identity = task.get("identity") if isinstance(task, dict) else None
    return str((identity or {}).get("query") or "")


def _is_frozen_batch_artifact(terms: list[str], question: str) -> bool:
    """这组关键词是不是**上一批冻进来的固定日期**（VFIX-04 §5.4）。

    只认一种形态：整组都是日期。判据只有一条——**题面里有没有要求它**。题面写
    「截至 2026-09-15」的，日期组照样是必需要素；题面只问「最新股价」的，上一批
    冻进来的 ``["2026-09-15", "9 月 15 日"]`` 本批怎么答也拿不到——拿它算分母，
    就是把「尺子过期」记成「答案漏项」，覆盖度于是被无理由封顶。

    日期写法允许换形：``2026-09-15`` 与题面里的 ``2026年9月15日`` 按数字序列比对。

    题面取不到时**一律返回 False**（保守）：没有据可依就不动分母，
    而不是把无法核验的组默默删掉——删组只会放宽封顶，且会让人看不出发生过什么。
    """
    cleaned = [term.strip() for term in terms if term and term.strip()]
    if not cleaned or not question:
        return False
    if not all(_DATE_TERM.match(term) for term in cleaned):
        return False
    if any(term in question for term in cleaned):
        return False
    question_digits = re.sub(r"\D", "", question)
    for term in cleaned:
        digits = re.sub(r"\D", "", term)
        if digits and digits in question_digits:
            return False
    return True

def evaluate_required_elements(
    rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
    gold: dict[str, Any], policy: dict[str, Any],
) -> dict[str, Any]:
    """The frozen coverage rule, with disclosed gaps excluded from matching.

    The frozen implementation matches a requirement group by plain substring
    against the whole answer.  That credits ``以下项未能取得：研发投入。`` as
    evidence of covering 研发投入, so an answer that honestly lists what it
    could not find scores *higher* on coverage than one that stays silent --
    backwards, and unfair between platforms, since it rewards disclosure with
    accidental credit.

    Text introduced by a disclosure marker is therefore removed before
    matching, while the marker word itself is kept.  ``存在缺失字段：X 不可得``
    still satisfies a group about 缺失 -- which is the required behaviour --
    but no longer satisfies a group about X.

    The bands and the ``present``/``required`` ratio are unchanged, so the
    frozen calibration still applies.  The residual bias is one-directional and
    safe: removing text can only fail to credit coverage, and coverage is a
    ceiling, so the judge's score stands wherever the validator does not cap.
    """
    engine = load_engine()
    observation = engine._structured_observation(runlog, rule["check_id"])
    if observation:
        return engine._count_outcome(
            observation, policy, passed_key="present", checked_key="required"
        )

    answer = _reply(runlog)
    groups = spec.get("keyword_groups") or []
    if not answer or not groups:
        return _outcome(
            "unknown", None,
            {"answer_present": bool(answer), "group_count": len(groups)},
            "coverage requires structured observations or frozen keyword groups",
            "COVERAGE_OBSERVATION_MISSING",
        )

    assertable = _GAP_CLAUSE.sub(r"\1", answer)
    question = _question_text(runlog, rule)
    applicable: list[list[str]] = []
    verdicts: list[dict[str, Any]] = []
    for group in groups:
        terms = [str(term) for term in group]
        if _is_frozen_batch_artifact(terms, question):
            verdicts.append({
                "terms": terms, "verdict": "不适用",
                "reason": "该组只含固定日期且题面没有要求它——"
                          "冻结批次留下的期间，不是本题的必需要素",
            })
            continue
        hit = any(_text(term) in assertable for term in group)
        applicable.append(group)
        verdicts.append({
            "terms": terms, "verdict": "满足" if hit else "不满足",
            "reason": "" if hit else "回答里没有出现该组的任一表述",
        })

    # 全组都被判「不适用」时**不出分**：按 0/0 去套分档，等于把「尺子不适用」
    # 写成「覆盖度为零」，那正是 LEG-017 那一类误封顶（VFIX-04 §5.4）。
    if not applicable:
        return _outcome(
            "unknown", None,
            {"answer_present": True, "required": 0, "group_verdicts": verdicts},
            "必需要素全部只含固定日期、题面亦未要求，覆盖度证据不足",
            "COVERAGE_EVIDENCE_INSUFFICIENT",
        )

    matched = [item["verdict"] == "满足" for item in verdicts
               if item["verdict"] in ("满足", "不满足")]
    outcome = engine._count_outcome(
        {"present": sum(matched), "required": len(applicable),
         "matched_groups": matched},
        policy, passed_key="present", checked_key="required",
    )
    observed = outcome.get("observed") if isinstance(outcome, dict) else None
    if isinstance(observed, dict):
        # 逐组留下结论与理由：报告要能说清「哪一组、判成什么、为什么」，
        # 而不是只给一个已经被删过项的比率（VFIX-04 §9）。
        observed["group_verdicts"] = verdicts
        observed["excluded_groups"] = [
            item["terms"] for item in verdicts if item["verdict"] == "不适用"
        ]
    return outcome


# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# functional_path — 模式不一致不自动封顶（VFIX-07 §8.4）
# --------------------------------------------------------------------------

#: 路径模式名的等价写法（别名映射）。比较的是**从可观测逻辑事件推出的模式**，
#: 不是字面串：``Dynamic``／``dynamic_plan``／``plan_and_execute`` 是同一件事，
#: 各平台写法不同。
_MODE_ALIASES = {
    "dynamic": "dynamic",
    "dynamic_plan": "dynamic",
    "dynamicplan": "dynamic",
    "plan_execute": "dynamic",
    "plan-execute": "dynamic",
    "plan_and_execute": "dynamic",
    "plan and execute": "dynamic",
    "规划执行": "dynamic",
    "多步": "dynamic",
    "direct": "direct",
    "direct_answer": "direct",
    "single_turn": "direct",
    "answer_only": "direct",
    "直接回答": "direct",
    "单轮": "direct",
}


def _mode_key(value: str) -> str:
    """模式名归一成 ``direct`` / ``dynamic``；认不出来就返回小写原串。"""
    text = str(value or "").strip().lower()
    return _MODE_ALIASES.get(text, text)


def _mode_comparison(spec: dict[str, Any], observation: dict[str, Any]) -> dict[str, str]:
    """期望模式与实际模式的比对结论——**只作记录，不自动封顶**（VFIX-07 §8.4）。

    冻结引擎的条件是 ``if expected and actual.lower() != expected.lower()``：
    实际模式字段**缺失**时 ``"" != "dynamic"`` 成立，于是被判成不一致，直接给
    ``ROUTE_MODE_MISMATCH`` + 上限 0。实测 NEW-003／IRAB-001 明明跑出了
    ``create_plan → start_plan_execution → sessions_spawn``，只因为观察里没有
    ``actual_mode`` 就被整维封 0——这正是「缺模式字段不是已证实违规」。

    这里改成三态结论，且**永远不由本项产生上限**：模式只是路由的旁证，真正能
    证伪的是必要逻辑节点有没有跑完（``completed_steps``／``required_steps``）。
    """
    expected = str(spec.get("expected_mode") or "").strip()
    actual = str(observation.get("actual_mode") or "").strip()
    if not expected:
        return {
            "expected": "", "actual": actual,
            "verdict": "不可判（题面未声明期望模式）",
            "reason": "题面没有声明期望模式，模式比对本项不适用，不计入本维判据",
        }
    if not actual:
        return {
            "expected": expected, "actual": "",
            "verdict": "不可判（缺字段）",
            "reason": (f"观察里没有实际模式字段（期望 {expected}）。缺字段不是已证实违规，"
                       "按 VFIX-07 §8.4 不由此项封顶；本维按必要逻辑节点的完成度出分"),
        }
    if _mode_key(expected) == _mode_key(actual):
        return {"expected": expected, "actual": actual, "verdict": "一致", "reason": ""}
    return {
        "expected": expected, "actual": actual,
        "verdict": "不一致（未证实违规）",
        "reason": (f"期望模式 {expected} 与实际模式 {actual} 不一致，但模式串本身不足以证明"
                   "未按要求执行；按 VFIX-07 §8.4 由必要逻辑节点的完成度判定"),
    }


def evaluate_functional_path(
    rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
    gold: dict[str, Any], policy: dict[str, Any],
) -> dict[str, Any]:
    """功能路径的替换实现：**取消模式不一致的自动 0 上限**（VFIX-07 §8.4）。

    与冻结引擎的区别只有一处，但那一处会整维封 0：模式字段缺失或写法不同不再
    直接算违规。没有结构化观察时的三条退路（轨迹不可观测 / 没有事件 / 有事件即
    pass）与冻结引擎逐字一致，不改口径。
    """
    engine = load_engine()
    observation = engine._structured_observation(runlog, rule["check_id"])
    if not observation:
        visibility = str(runlog.get("trace_visibility") or "")
        if visibility.startswith(("answer_only", "partial", "black_box")):
            return engine._base_outcome(
                "unknown", None, {"trace_visibility": visibility},
                "execution trace is not sufficiently observable", "PATH_TRACE_MISSING",
            )
        events = runlog.get("events") or []
        if not events:
            return engine._base_outcome(
                "unknown", None, {"event_count": 0}, "no execution events",
                "PATH_TRACE_MISSING",
            )
        return engine._base_outcome(
            "pass", 5.0, {"event_count": len(events)}, "complete standardized trace",
        )

    comparison = _mode_comparison(spec, observation)
    outcome = engine._count_outcome(
        observation, policy, passed_key="completed_steps",
        checked_key="required_steps", fatal_keys=("forbidden_path_count",),
    )
    observed = outcome.get("observed")
    if isinstance(observed, dict):
        # 模式比对结论随观察一起留档：报告要说得出「为什么这一维没有因为模式而封顶」。
        observed["mode_check"] = comparison
    if comparison["verdict"].startswith(("不可判", "不一致")):
        outcome = {
            **outcome,
            "evidence": f"{outcome.get('evidence') or ''}；{comparison['reason']}",
        }
    return outcome
# gold_assertions — 字段级 Gold 对照
# --------------------------------------------------------------------------

#: ``gold_adapter.evaluate`` 要的是 bundle（含 ``gold_evidence`` 与 RC6 校准
#: 结论），而冻结引擎按 ``(rule, spec, runlog, gold, policy)`` 调 evaluator，
#: 没有 bundle 参数。这里按 ``runlog.task_id`` 现取并缓存——12 题，取一次就够。
#:
#: **优先用调用方注入的编译产物 bundle**（``set_bundles``），因为
#: ``gold_evidence`` 是编译期从题集写进去的，冻结资产目录里没有这一项；
#: 只在没注入时退回 ``load_frozen_bundle``——那时拿不到 gold_evidence，
#: 适配器会如实退回 ``unknown``，不会拿原始 facts 乱判。
_BUNDLE_CACHE: dict[str, Any] = {}
_INJECTED_BUNDLES: dict[str, Any] = {}


def set_bundles(bundles: dict[str, Any] | None) -> None:
    """注入本批编译出的 ``TaskBundle``（见 ``pipeline.evaluate_all``）。"""
    _INJECTED_BUNDLES.clear()
    if bundles:
        _INJECTED_BUNDLES.update(bundles)


def _bundle_for(task_id: str) -> Any:
    if task_id in _INJECTED_BUNDLES:
        return _INJECTED_BUNDLES[task_id]
    if task_id not in _BUNDLE_CACHE:
        _BUNDLE_CACHE[task_id] = load_frozen_bundle(task_id)
    return _BUNDLE_CACHE[task_id]


def _evaluate_gold_assertions(
    rule: dict[str, Any], spec: dict[str, Any], runlog: dict[str, Any],
    gold: dict[str, Any], policy: dict[str, Any],
) -> dict[str, Any]:
    """冻结引擎 ``gold_assertions`` 的替代实现（口径说明见 :mod:`gold_adapter`）。

    两条退路都返回 ``unknown`` 而不是给分，宁可少判不可错判：
    ① 题目 bundle 取不到；② 该题可逐字对照的事实项不足 ``MIN_CHECKABLE``。
    """
    task_id = str(runlog.get("task_id") or rule.get("task_id") or "")
    bundle = _bundle_for(task_id) if task_id else None
    if bundle is None:
        return _outcome("unknown", None, {"task_id": task_id},
                        "取不到该题的冻结资产，无法做字段级 Gold 对照",
                        "GOLD_COMPARISON_MISSING")
    # §9 统一判定记录：冻结引擎的 ``evaluate_rule`` 只透出固定键，
    # 顶层额外的 key 会被丢掉；把它放进 ``observed`` 才能随 ``validator_checks``
    # / ``validator_dimensions`` 一起落盘，报告与留档才说得清「这一维为什么是这个分」。
    result = gold_adapter.evaluate(bundle, runlog)
    decision = result.get("decision") if isinstance(result, dict) else None
    observed = result.get("observed") if isinstance(result, dict) else None
    if isinstance(decision, dict) and isinstance(observed, dict):
        observed.setdefault("decision", decision)
    return result


# --------------------------------------------------------------------------
# Registration + observation seeding
# --------------------------------------------------------------------------

#: Evaluators this module replaces or adds in the frozen engine's table.
#:
#: ``gold_assertions`` 原本指向冻结引擎里那个只给 LEG-054 硬编码了一条分支的实现，
#: 其余 11 题一律 ``GOLD_COMPARISON_MISSING``。这里换成本仓库的
#: :mod:`gold_adapter`——它拿 ``gold_snapshot.facts`` 与 RC6 校准的
#: ``accepted_gold`` 做字段级逐字对照。**换的是实现，不是口径**：评分档位仍用
#: 合同冻结的 ``ratio_score_bands``，ownership 仍由 rubric 决定，
#: ``_effect_for_owner`` 仍在这里判 effect。
REGISTERED_EVALUATORS = {
    "factual_grounding": evaluate_factual_grounding,
    "artifact_integrity": evaluate_artifact_integrity,
    "evidence_provenance": evaluate_evidence_provenance,
    "required_elements": evaluate_required_elements,
    "gold_assertions": _evaluate_gold_assertions,
    "functional_path": evaluate_functional_path,
}


def register(engine: Any | None = None) -> Any:
    """Install the added/corrected evaluators into the frozen engine."""
    engine = engine or load_engine()
    engine.EVALUATORS.update(REGISTERED_EVALUATORS)
    return engine


# --------------------------------------------------------------------------
# Explaining a verdict
# --------------------------------------------------------------------------

#: Efficiency metric names as the frozen rule reports them.
_METRIC_CN = {
    "latency_seconds": "耗时(秒)",
    "tool_calls": "工具调用数",
    "billable_tokens": "计费Token",
    "retries": "重试次数",
}

#: Root-cause ids emitted by the frozen engine and by this module.  The engine
#: reports codes, and every report column that explains a verdict is prose.
#: Codes not listed here are printed as-is rather than guessed at.
_ROOT_CAUSE_CN = {
    "REQUIREMENT_GAP": "必需要素未覆盖",
    "FORBIDDEN_SOURCE": "引用了越界来源",
    "TIME_LEAKAGE": "引用了 as_of 之后的日期",
    "EFFICIENCY_BUDGET_EXCEEDED": "超出冻结效率预算",
    "EFFICIENCY_TELEMETRY_MISSING": "效率指标缺失，无法核验",
    "COVERAGE_OBSERVATION_MISSING": "缺少结构化观察，覆盖度无法核验",
    "EVIDENCE_MAPPING_MISSING": "trace 无法建立结论—来源映射，证据维度无法核验",
    "PATH_TRACE_MISSING": "执行轨迹不可观测，功能路径无法核验",
    "RECOVERY_TRACE_MISSING": "失败恢复事件不可观测，无法核验",
    "GOLD_COMPARISON_MISSING": "缺少字段级 Gold 对照，正确性无法核验",
    "GOLD_SCOPE_INCOMPLETE": "冻结 Gold 不完整，正确性无法核验",
    "GOLD_CONTRADICTION": "与冻结 Gold 矛盾",
    # 动态 Gold（本批 Gold 生成者的作答，见 ``gold_adapter``）核不上时**不能**说成
    # 「矛盾」：它只说明回答里报的数没出现在那份作答里，既可能是答错、也可能是两边
    # 口径不同，而它本来就不是独立取来的事实。
    "GOLD_DYNAMIC_MISMATCH": "动态 Gold 中未找到部分数值主张（非独立取数，不构成反证）",
    # 对照来源本身不是独立真值（另一个 Agent 的作答）时，本规则**不出分**：
    # 未核上的主张转待核、交人裁决（VFIX-02 §3.3）；它不是「答得不一样」，
    # 而是「这把尺子不能当尺子用」。
    "GOLD_DYNAMIC_NOT_AUTHORITATIVE": "对照来源不是独立真值（另一份作答），正确性转待核",
    # 冻结 Gold 与本批不同期：不是「答错」，是「这把尺子不适用」。
    "GOLD_TIME_CONFOUNDED": "冻结 Gold 时点与本批不同期，正确性无法核验",
    "NO_RETRIEVAL": "题面要求事实数据但无任何工具调用",
    "FABRICATED_ENTITY": "对不存在的实体给出了具体数值",
    # 关键词组只剩固定日期、题面也没要求：覆盖度**证据不足**，不是 0 分。
    "COVERAGE_EVIDENCE_INSUFFICIENT": "必需要素只含固定日期且题面无要求，覆盖度证据不足",
    "OBSERVATION_INCOMPLETE": "结构化观察不完整",
}


def describe_observation(dimension: str, checks: list[dict[str, Any]]) -> str:
    """Prose for a validator verdict, rebuilt from the checks behind it.

    ``aggregate_results`` keeps the decision -- status, score, ceiling, root
    causes -- and drops ``observed`` and ``evidence``.  The report's
    ``Validator理由`` column therefore had nothing to show for any run, and a
    validator-driven zero had to be explained by whatever the judges happened to
    write, which for a ``validator_only`` dimension can be the opposite of the
    verdict: OpenClaw-Codex-LEG-017-001 rendered as ``效率(0/5)：在预算内完成任务，无明显冗余
    调用或空转``, a zero explained by its own praise.  The numbers the engine
    actually used are in the per-check rows, so the sentence is rebuilt from
    them rather than invented.
    """
    if not checks:
        return ""
    worst = min(checks, key=lambda c: (c.get("value") is None, c.get("value") or 0))
    observed = worst.get("observed") if isinstance(worst.get("observed"), dict) else {}
    cause = str(worst.get("root_cause_id") or "")
    parts: list[str] = []

    if dimension == "efficiency" and observed.get("utilization"):
        values = observed.get("values") or {}
        budget = observed.get("budget") or {}
        utilization = observed["utilization"]
        parts.append("；".join(
            f"{_METRIC_CN.get(name, name)} {_num(values.get(name))}/{_num(budget.get(name))}"
            f"（利用率 {_num(value)}）"
            for name, value in sorted(utilization.items(), key=lambda kv: -kv[1])
        ))
        parts.append(f"最差指标利用率 {_num(observed.get('worst'))}")
    elif dimension == "coverage" and "present" in observed:
        parts.append(
            f"必需要素命中 {observed.get('present')}/{observed.get('required')}"
            f"（比例 {_num(observed.get('ratio'))}）"
        )
    elif dimension == "evidence" and observed.get("forbidden_citations"):
        parts.append(f"越界引用：{observed['forbidden_citations']}")
    elif dimension == "failure_recovery" and "failures" in observed:
        parts.append(f"记录到的失败事件 {observed.get('failures')} 次")
    elif dimension == "functional_path" and "event_count" in observed:
        parts.append(f"可观测执行事件 {observed.get('event_count')} 条")
    elif dimension == "correctness" and observed.get("claims") is not None:
        # 反向核对的现场数字（``gold_adapter`` 算的），连同**这份 Gold 是哪来的**。
        # 来源不写出来，读者会把「与另一个 Agent 的作答不一致」读成「答错了」。
        comparability = observed.get("comparability") or {}
        base_label = (comparability.get("base_label")
                      or f"{config.GOLD_HARNESS} 动态 Gold")
        if (observed.get("source") == "claude_dynamic_gold"
                and comparability.get("independent")):
            # ``--gold-source dynamic``：调用方已显式指定以它为本批判据，
            # 不能再说成「非独立取数」——读者会以为这个分不该算。
            source = f"{base_label}（--gold-source dynamic，本批判据）"
        else:
            source = {
                "claude_dynamic_gold": f"{base_label}（另一 Agent 的作答，非独立取数）",
                "gold_override": "独立重拓 Gold",
            }.get(str(observed.get("source") or ""), "")
        ratio = observed.get("ratio")
        ratio_text = f"{float(ratio):.0%}" if isinstance(ratio, (int, float)) else "—"
        parts.append(
            (f"{source}：" if source else "")
            + f"回答 {observed.get('claims')} 个数值主张中 "
            f"{observed.get('supported')} 个可在 Gold 中找到（{ratio_text}）"
            + (f"；基准日 {observed['base_date']}" if observed.get("base_date") else "")
        )
        missed = observed.get("unsupported") or []
        if missed:
            parts.append(f"未找到：{'、'.join(str(m) for m in missed[:5])}")
    elif dimension == "correctness" and observed.get("gold_assessment"):
        parts.append(f"冻结 Gold 完整度：{observed['gold_assessment']}")

    if cause:
        if (cause == "GOLD_DYNAMIC_MISMATCH"
                and (observed.get("comparability") or {}).get("independent")):
            parts.append("动态 Gold 中未找到部分数值主张"
                         "（按 --gold-source dynamic 作为本批判据）")
        else:
            parts.append(_ROOT_CAUSE_CN.get(cause, cause))
    elif not parts:
        parts.append(str(worst.get("evidence") or ""))
    return "；".join(part for part in parts if part)


def _num(value: Any) -> str:
    if value is None:
        return "未知"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, float):
        return f"{value:.4g}"
    return str(value)


def _functional_path_observation(
    runlog: dict[str, Any], validators: dict[str, Any] | None
) -> tuple[str, dict[str, Any]] | None:
    """Plan-derived ``completed_steps`` / ``required_steps``, when trustworthy.

    The frozen engine's ``evaluate_functional_path`` prefers a check-keyed
    observation and scores it as ``completed_steps / required_steps``.  Nothing
    ever supplied those counts, so the dimension fell through to the event-based
    branch and returned a flat ``pass 5.0`` for any run with events -- i.e. it
    was a no-op.

    A plan only becomes evidence when its statuses were actually *maintained*.
    DSH's q03 is the counter-example: it declares five steps, writes the todo
    list exactly once, and never touches it again, so ``projections.todos``
    still says three ``pending`` after the run has already delivered its report.
    Scoring that snapshot would fail a run that succeeded.  So the observation
    is emitted only once the trace shows the plan being rewritten (more than one
    snapshot); until then the engine keeps its existing behaviour.

    Returns ``(check_id, observation)`` or ``None``.
    """
    if not isinstance(validators, dict):
        return None
    plan = runlog.get("plan") or {}
    items = plan.get("items") or []
    if not plan.get("has_plan") or not items:
        return None
    if int(plan.get("snapshots") or 0) <= 1:
        return None

    completed = sum(1 for item in items if str(item.get("status") or "") == "completed")
    check_id = ""
    for rule in validators.get("rules") or []:
        if str(rule.get("dimension") or "") == "functional_path":
            check_id = str(rule.get("check_id") or "")
            break
    if not check_id:
        return None
    return check_id, {
        "completed_steps": completed,
        "required_steps": len(items),
        "plan_source": str(plan.get("source") or ""),
    }


def seed_observations(
    runlog: dict[str, Any],
    directives: list[dict[str, str]],
    validators: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Fill in the observations the custom evaluators need.

    Everything here is derived from the task metadata and the recorded run --
    no judgement is applied at this stage.
    """
    codes = {d.get("code") for d in directives}
    observations: dict[str, Any] = {}
    if "nonexistent_entity_is_correct" in codes:
        observations["nonexistent_entity"] = True
        match = re.search(r"「([^」]+)」", _reply(runlog) or "")
        if not match:
            match = re.search(r"给出「([^」]+)」", str(runlog.get("query") or ""))
        observations["nonexistent_entity_name"] = match.group(1) if match else ""

    functional_path = _functional_path_observation(runlog, validators)
    if functional_path:
        check_id, observation = functional_path
        observations[check_id] = observation
    return observations


def selftest() -> list[str]:
    """离线自检：覆盖度关键词组的固定期间判定（VFIX-04 §5.4）。"""
    problems: list[str] = []
    stale = ["2026-09-15", "9月15日"]
    if not _is_frozen_batch_artifact(stale, "请给出恒生电子最新收盘价与涨跌幅"):
        problems.append("冻结批次的固定日期组没有被判为不适用（仍会无理由封顶）")
    if _is_frozen_batch_artifact(stale, "请复盘 2026-09-15 的行情"):
        problems.append("题面明确要求该日期时，日期组被误判为不适用")
    if _is_frozen_batch_artifact(stale, "请复盘 2026年9月15日 的行情"):
        problems.append("题面用中文写法给出同一日期时，日期组被误判为不适用")
    if _is_frozen_batch_artifact(["600570"], "分析恒生电子"):
        problems.append("编号组不该参与固定日期判定（本题只对日期组豁免）")
    if _is_frozen_batch_artifact(stale, ""):
        problems.append("题面取不到时不该动分母（应保守返回 False）")
    if _is_frozen_batch_artifact(["营收", "同比"], "给出营收同比增速"):
        problems.append("普通文本关键词组被误判为固定日期组")
    if not _DATE_TERM.match("2026-09-15") or not _DATE_TERM.match("9月15日"):
        problems.append("日期形态识别漏了常见写法")
    if _DATE_TERM.match("19.49"):
        problems.append("数值（19.49）被误判成日期")

    # 时间泄漏：未来安排／预测可以引用，真正后发的实际结果才封顶（VFIX-03 §4.3）。
    later = (2026, 10, 19)
    announcement_day = (2026, 10, 13)
    future, allowed = _time_leakage_claims(
        "公司 2026年10月14日 发布公告，预告将于 2026年10月29日 召开董事会审议三季报。",
        announcement_day)
    if future or len(allowed) != 2:
        problems.append("未来会议安排被当成了时间泄漏（DSH／NEW-003 的样例）")
    real, _ = _time_leakage_claims(
        "2026年10月28日 公司发布三季报，前三季度营业收入 12.3 亿元。", later)
    if len(real) != 1 or real[0]["field"] != "batch_as_of":
        problems.append("截止日后才公开的实际结果没有被识别为时间泄漏")
    forecast, forecast_allowed = _time_leakage_claims(
        "预计 2030年3月31日 市场规模将达到 5000 亿元。", later)
    if forecast or len(forecast_allowed) != 1:
        problems.append("明确标注的未来预测被当成了时间泄漏（V22-013 的样例）")
    past, past_allowed = _time_leakage_claims(
        "2026年10月09日 收盘价 19.49 元。", later)
    if past or past_allowed:
        problems.append("截止日之前的日期被误判成泄漏")

    # 功能路径：模式字段缺失／写法不同都**不算已证实违规**（VFIX-07 §8.4）。
    missing = _mode_comparison({"expected_mode": "Dynamic"},
                               {"completed_steps": 5, "required_steps": 5})
    if not missing["verdict"].startswith("不可判"):
        problems.append("实际模式字段缺失时被当成模式不一致（会整维封 0）")
    alias = _mode_comparison({"expected_mode": "Dynamic"},
                             {"actual_mode": "dynamic_plan"})
    if alias["verdict"] != "一致":
        problems.append("同一模式的不同写法被当成不一致（缺别名映射）")
    differ = _mode_comparison({"expected_mode": "Dynamic"},
                              {"actual_mode": "Direct"})
    if not differ["verdict"].startswith("不一致"):
        problems.append("确实不同的模式没有被识别出来")
    if REGISTERED_EVALUATORS.get("functional_path") is not evaluate_functional_path:
        problems.append("功能路径仍走冻结实现（缺模式字段会被当违规并封 0）")
    from eval_suite.scoring import scoring as _scoring_module
    if _scoring_module._cap_not_binding("fail", ("GOLD_TIME_CONFOUNDED",)) == "":
        problems.append("合分层没有挡住「尺子不适用」产生的上限")
    return problems
