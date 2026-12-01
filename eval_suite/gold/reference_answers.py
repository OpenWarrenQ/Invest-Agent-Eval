'''Judge 参考材料：从本批评分资产工作簿里取「参考答案／应核事实」。

**数据源**是 :func:`eval_suite.core.config.reference_gold_paths`——没显式指定时
就是本批的题集工作簿自己（四轮人阅版题集的题卡页里逐题写着应核事实、取数口径、
量表与九维权重，本来就是这一批唯一被允许的资产来源）。显式给了 ``--reference-gold``
就按给的走，支持逗号/分号分隔的多份并集。没有一份能读出来时返回空，不报错。

两种题卡版面都要认：

新手阅版题卡（ROUND1/2/3 + Smoke12 人阅版）
    标签格逐条对应「题面核心交付 / 应核事实 / 时间与可得性 / 计算判断 / 九维权重 /
    参考 MCP 工具 / Validator / 有效裁定补充」等。它们是**评分依据本身**，原样带过
    边界当评委的核对参照。

旧版 ARCH 人工 Gold 工作簿
    ``可复用答题骨架（归纳）``（每题一段必答项，原文写明「不是固定标准答案」）、
    ``参考事实[n]``（事实ID/已核字段/值）、``参考答案`` 之类的行。

两份材料都**不是逐字标准答案**：只用于核对事实与覆盖，候选措辞不同不等于错，
也不要求逐字复现。历史校准里的「已裁决维度分」**不取**——那是分数，送进 Judge
包会变成锚定。
'''
from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any, Iterable

from eval_suite.core import config

_CARD = re.compile(r'^Q\d+_(?P<task>.+)$')
_FACT = re.compile(r'^参考事实\[(?P<index>\d+)\](?P<rest>/.*)?$')
_ANSWER_LABELS = ('参考答案', '参考答卷', '标准答案', '参考回答')
_SKELETON_LABELS = ('可复用答题骨架（归纳）', '可复用答题骨架')
_BASE_LABELS = ('参考交易日', '参考日期')
_RULE_LABELS = ('answer_rule',)

#: 人阅版题卡页「标签格 → 参考材料字段名」。
#:
#: 键按 :func:`_normalise_label` 归一后的形式写（去掉所有空白），所以
#: 「参考 MCP 工具」在这里是 ``参考MCP工具``。加字段只加这一张表：抽取逻辑是通用的，
#: 不必为每一格写一行分支。
_CARD_LABELS: dict[str, str] = {
    '题面核心交付': 'core_deliverable',
    '有界/不扣分范围': 'bounded_range',
    '应核事实': 'facts_to_check',
    '时间与可得性': 'timing',
    '计算/判断': 'computation',
    '未知边界': 'unknown_boundary',
    '来源政策': 'source_policy',
    '参考MCP工具': 'reference_tools',
    '参考工具用途': 'reference_tools_usage',
    '九维权重': 'dimension_weights',
    'Validator已实现': 'validator_checks',
    '有效裁定补充': 'calibration',
    'Gold生成与覆盖': 'gold_coverage',
    '使用边界': 'usage_boundary',
}

NOTE = (
    '摘自本轮评分资产工作簿的题卡页：应核事实/核心交付/取数口径/量表/九维权重。'
    '用于核对事实与覆盖；候选措辞不同不等于错，也不要求逐字复现。'
)


def _cells(row: Iterable[Any]) -> list[str]:
    return [str(c).strip() for c in row if c is not None and str(c).strip()]


def _label_matches(label: str, prefixes: Iterable[str]) -> bool:
    text = str(label or '').strip()
    return any(text == prefix or text.startswith(prefix) for prefix in prefixes)


def _normalise_label(label: str) -> str:
    """标签归一：去空白（含全角空格）与不可见字符。

    题卡页的标签格手工维护，同一格在不同轮次里可能写成「参考 MCP 工具」或
    「参考MCP工具」，只差一个空格。按空白不敏感匹配，省得每换一版加一个别名。
    """
    return re.sub(r'[\s\u3000\u200b]+', '', str(label or ''))


def _extract_card(rows: Iterable[Iterable[Any]]) -> dict[str, Any] | None:
    answers: list[str] = []
    skeleton = ''
    facts: list[dict[str, Any]] = []
    base_date = ''
    answer_rule = ''
    card: dict[str, str] = {}
    current: dict[str, Any] | None = None

    for row in rows:
        cells = _cells(row)
        if not cells:
            continue
        label = cells[0]
        content = cells[1] if len(cells) > 1 else ''

        fact = _FACT.match(label)
        if fact:
            index = int(fact.group('index'))
            rest = (fact.group('rest') or '').lstrip('/')
            if not rest:
                current = {'index': index, 'text': content, 'fields': []}
                facts.append(current)
            else:
                if current is None or current.get('index') != index:
                    current = {'index': index, 'text': '', 'fields': []}
                    facts.append(current)
                current['fields'].append({'key': rest, 'value': content})
            continue

        current = None
        if _label_matches(label, _ANSWER_LABELS) and content:
            answers.append(content)
        elif _label_matches(label, _SKELETON_LABELS) and content:
            skeleton = content
        elif _label_matches(label, _BASE_LABELS) and content:
            base_date = content
        elif _label_matches(label, _RULE_LABELS) and content:
            answer_rule = content
        field = _CARD_LABELS.get(_normalise_label(label))
        if field and content:
            # 同一格在题卡里可能出现多次（正文 + 续页）。保留最长的那一段：一句被
            # 截断的残句送进评委包，只会让评委以为资产里就是这么写的。
            if len(content) > len(card.get(field, '')):
                card[field] = content

    if not (answers or skeleton or facts or answer_rule or card):
        return None
    return {
        'answers': answers,
        'answer_skeleton': skeleton,
        'reference_facts': facts,
        'base_date': base_date,
        'answer_rule': answer_rule,
        **card,
    }


@functools.lru_cache(maxsize=8)
def _read_workbook(path_text: str, mtime: float) -> dict[str, dict[str, Any]]:
    path = Path(path_text)
    if not path.is_file():
        return {}
    try:
        from openpyxl import load_workbook
    except ImportError:
        return {}
    workbook = load_workbook(path, read_only=True, data_only=True)
    out: dict[str, dict[str, Any]] = {}
    try:
        for sheet in workbook.sheetnames:
            card = _CARD.match(sheet)
            if not card:
                continue
            data = _extract_card(workbook[sheet].iter_rows(values_only=True))
            if data:
                out[card.group('task')] = data
    finally:
        workbook.close()
    return out


def _sources() -> list[Path]:
    '''本批参考材料工作簿，按优先级。**始终非空**（默认跟随题集）。'''
    return list(config.reference_gold_paths())


def _data() -> dict[str, dict[str, Any]]:
    '''多份工作簿的并集。同一道题在两份里都有时**先出现的那份为准**——

    与 ``testset.load_questions`` 的去重口径一致（合并去重是「先出现的那份为准」，
    顺序由 ``--testset``/``--reference-gold`` 的写法决定）。字段级互补：先出现那份
    没覆盖到的格子，用后面那份补上，所以「题卡在这里、参考事实在那里」也能凑齐。
    '''
    merged: dict[str, dict[str, Any]] = {}
    origin: dict[str, list[str]] = {}
    for path in _sources():
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        for task_id, record in _read_workbook(str(path), mtime).items():
            names = origin.setdefault(task_id, [])
            if path.name not in names:
                names.append(path.name)
            existing = merged.get(task_id)
            if existing is None:
                merged[task_id] = dict(record)
                continue
            for key, value in record.items():
                if not existing.get(key):
                    existing[key] = value
    for task_id, names in origin.items():
        merged[task_id]['_origin'] = names
    return merged


def for_task(task_id: str) -> dict[str, Any] | None:
    '''该题的参考材料；没有对应题卡时返回 ``None``。'''
    record = _data().get(str(task_id or ''))
    if not record:
        return None
    payload = {
        'source': '、'.join(record.get('_origin') or [])
                  or '、'.join(path.name for path in _sources()),
        'note': NOTE,
        **record,
    }
    payload.pop('_origin', None)
    # 空字段不进 Judge 包：``answers: []`` / ``reference_facts: []`` 只会增加
    # token，还会让 Judge 误以为资产里明确写了「没有参考事实」。
    return {key: value for key, value in payload.items() if value}


def summary() -> dict[str, Any]:
    data = _data()
    return {
        'workbooks': [str(path) for path in _sources()],
        # 老字段保留：读产物的地方按它显示「参考的是哪一份」。多份时用「、」连接。
        'workbook': '、'.join(path.name for path in _sources()),
        'available': bool(data),
        'tasks': len(data),
        'with_answers': sum(1 for row in data.values() if row.get('answers')),
        'with_skeleton': sum(1 for row in data.values() if row.get('answer_skeleton')),
        'with_facts': sum(1 for row in data.values() if row.get('reference_facts')),
        # 人阅版题卡直出的那几格（应核事实/核心交付/量表…）。与上面三项分开计数：
        # 「有参考材料」不等于「有逐字答案」，两者混成一个数会读错。
        'with_card_fields': sum(
            1 for row in data.values()
            if any(row.get(field) for field in _CARD_LABELS.values())
        ),
        'task_ids': sorted(data),
    }


def selftest() -> list[str]:
    '''离线自检；工作簿不存在时只报告不可用，不把它当失败。

    旧版 ARCH 人工 Gold 工作簿的断言（LEG-017 答题骨架、IRAB-001 参考事实）只在
    **确实读到旧版版面**时才校验：四轮新人阅版题集里没有这两个标签，照旧断言等于
    每一批都报两条假问题。
    '''
    problems: list[str] = []
    data = _data()
    if not data:
        return problems
    legacy = any(row.get('answers') or row.get('reference_facts')
                 for row in data.values())
    if legacy:
        if not (data.get('LEG-017') or {}).get('answer_skeleton'):
            problems.append('LEG-017 的答题骨架没有取到')
        if not ((data.get('IRAB-001') or {}).get('reference_facts') or []):
            problems.append('IRAB-001 的参考事实没有取到')
    if for_task('__missing__') is not None:
        problems.append('不存在的题不应返回参考材料')
    return problems
