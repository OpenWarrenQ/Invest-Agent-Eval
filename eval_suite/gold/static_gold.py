'''历史（静态）Gold 参考材料：前三轮评分资产包里的非题集资产。

用户 2026-11-09 明确的边界：**这些历史 Gold 是静态的**——按构建时点取数落盘。
题面里凡带「最新／当前／今日／近 N 日／今年」这类会随运行时点变化的取数，静态 Gold
与当批真正可得的口径并不同源；拿它当「正确答案」比没有更危险。Claude 在本批同一时刻
作答生成的动态 Gold（:mod:`eval_suite.gold.dynamic_gold`）才是本批时点的对照。

所以本模块把历史 Gold 一律**降级标注**，写死 ``applies_to_current_run = False``，
只作「取数口径 + 历史锚点」给评委参照；对应的纪律写在
``eval_suite.layer1.judge.SYSTEM_PROMPT`` 第 9 条：

  1. 口径参照——当年这道题的字段、期间、单位、边界是怎么划的（``cautions``）；
  2. 历史锚点——这些字段在构建时点的取值长什么样（``facts``）；
  3. 时点证据——每条材料自己的 ``as_of``（``point_in_time``），供评委判断它是否
     还适用于本批运行时点。

数据源：:data:`eval_suite.core.config.SCORING_ASSETS_DIR` 下的三个历史评分资产包
（ROUND1/2/3）。包目录名带日期与版本号，按前缀匹配取版本最大的那个；读不到就是
没有，不报错。
'''
from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from eval_suite.core import config

#: 单题注入 Judge 包的静态历史 Gold 字符上限。历史候选文件有到 75KB 的（R3 的
#: ``V22-006_新能源车事实候选`` 等），原样塞进包会把它变成一份「历史档案附录」，
#: 既烧 token 又把真正要看的口径与锚点淹掉。超限按顺序截断，并如实记 ``truncated``。
MAX_TOTAL_CHARS = 8000
#: 单条取值 / 口径文本的字符上限。
MAX_VALUE_CHARS = 600
#: 单题最多带多少条事实。
MAX_FACTS = 80

#: ``(轮次, 包目录名前缀, 要扫的相对目录, 目录深度)``；深度 0 = 该目录下的文件，
#: 1 = 该目录下一层子目录里的文件（题号从子目录名取）。
#:
#: 只扫这三个目录是刻意的：包内 ``01_COLLECTION_BLIND`` 是**空白回收模板**
#: （事件轨迹全 0 字节、采集质检 status=pending），``source_evidence`` 是聚源原始
#: 回包（几十 KB 一坨，且是构建侧证据不是计分口径），``scripts``/``tests`` 是
#: 实现与测试。把它们当「Gold」送进评委包，等于用一堆来路无关的文本稀释判断。
_PACK_SCAN: tuple[tuple[str, str, str, int], ...] = (
    ('R1', 'ARCH-SCORING-ASSET-ROUND1-30-',
     '02_评分依据_保持项目相对路径/build/ARCH-ROUND1-30-GOLD-WORK-20261010/gold_assets', 0),
    ('R2', 'ARCH-SCORING-ASSET-ROUND2-30-', '02_SCORING_PRIVATE/tasks', 1),
    ('R3', 'ARCH-SCORING-ASSET-ROUND3-29-', '02_SCORING_PRIVATE', 0),
)

#: 文件 / 目录名里的题号前缀。题号形态：``LEG-002`` / ``IRAB-001`` / ``V22-004``
#: / ``NEW-003`` / ``PRE-001``，第三轮还出现过段里带字母的 ``V22-V02``。
_TID_RE = re.compile(r'^((?:LEG|IRAB|V22|NEW|PRE)[-_][A-Za-z0-9]{2,})')
#: 摊平后的键尾 ``[3]`` 这类下标，取「键名」时要先剥掉。
_INDEX_RE = re.compile(r'\[\d+\]$')

#: 时点类键名（小写精确匹配）-> ``point_in_time`` 里的显示名。
_TIME_KEYS: dict[str, str] = {
    'reference_as_of': '参考时点',
    'accepted_as_of': '验收时点',
    'source_reviewed_on': '来源复核日',
    'build_date': '构建日',
    'question_as_of_date': '题面时点',
    'report_released_date': '报告发布日',
    'report_period': '报告期',
    'holding_period_end': '持仓期末',
    'safe_available_from': '保守可用起点',
    'disclosure_date': '披露日',
    'published_date': '发布日',
    'as_of': '时点',
    'data_as_of': '数据时点',
    'asof_date': '时点',
    'asof_builder_date': '构建日',
}
#: 口径 / 边界类键名（包含匹配）——历史材料里写「这个数不能当什么用」的地方。
_CAUTION_HINTS = ('caution', 'warning', 'boundary', 'note', 'scope',
                  '口径', '边界', '注意', '限制', '说明')
#: 来源类键名（含 URL 的值一律进 ``sources``）。
_SOURCE_HINTS = ('source', 'url', 'ref', 'path', '链接', '来源')
#: 这些键是完整性元数据，不是「事实」，重复列一遍只会让评委以为有两条独立证据。
_SKIP_FACT_HINTS = ('sha256', 'schema_version', 'hash', 'digest')
#: 记录自身的标识 / 计数：它本来就在材料的文件名与题号里，再列一遍只是噪音。
_SKIP_KEYS = ('task_id', 'sequence', 'schema_version', 'task_count')
#: 状态类键名：值往往正是这份材料的自述——``historical_samples_verified_runtime_
#: refresh_required`` / ``bounded_reference_candidate_pending_signoff`` 这类字符串
#: 直接告诉评委「我按构建时点落盘、按运行时点须重取」，必须原样带给评委，不能当
#: 普通事实埋进 facts 里。
_STATUS_HINTS = ('status',)

NOTE = (
    '静态历史 Gold：按构建时点取数的历史材料（独立重拓参考／有界候选／事实探查与候选／'
    '取数合同）。仅作取数口径与历史锚点——题面涉及会随时点变化的取数（最新／当前／'
    '近 N 日／年度最新）时，它的取值与本批运行时点不同源。不得据此判正确性：命中不加分、'
    '未命中不扣分，也不得与 dynamic_gold（本批动态 Gold）同权。'
)


def _revision_key(name: str) -> tuple[int, ...]:
    """目录名里的 ``-v3`` 版本号；没有版本号当 0。同族多版本共存时取最大的。"""
    match = re.search(r'[-_]v(\d+(?:[.\-]\d+)*)', name)
    if not match:
        return (0,)
    return tuple(int(part) for part in re.split(r'[.\-]', match.group(1)) if part.isdigit())


def _pack_dirs() -> dict[str, Path]:
    """``轮次 -> 包目录``。包目录名带日期与版本号，所以只钉前缀、取版本最大的那个。"""
    root = Path(config.SCORING_ASSETS_DIR)
    out: dict[str, Path] = {}
    if not root.is_dir():
        return out
    for round_name, prefix, _rel, _depth in _PACK_SCAN:
        hits = [d for d in root.iterdir() if d.is_dir() and d.name.startswith(prefix)]
        if hits:
            out[round_name] = max(hits, key=lambda path: _revision_key(path.name))
    return out


def _tid_of(name: str) -> str:
    """文件名或目录名开头的题号；认不出来返回空串。"""
    match = _TID_RE.match(str(name or '').strip())
    return match.group(1) if match else ''


def _scan() -> dict[str, list[tuple[str, Path]]]:
    """``题号 -> [(轮次, 文件)]``。只读白名单目录，且只收认得出题号的文件。"""
    packs = _pack_dirs()
    index: dict[str, list[tuple[str, Path]]] = {}
    for round_name, _prefix, rel, depth in _PACK_SCAN:
        pack = packs.get(round_name)
        if pack is None:
            continue
        base = pack / rel
        if not base.is_dir():
            continue
        for pattern in ('*.json', '*.md'):
            found = base.glob(pattern) if depth == 0 else base.glob('*/' + pattern)
            for path in sorted(found):
                tid = _tid_of(path.name if depth == 0 else path.parent.name)
                if tid:
                    index.setdefault(tid, []).append((round_name, path))
    for items in index.values():
        items.sort(key=lambda item: (item[0], str(item[1])))
    return index


def _flatten(node: Any, out: list[tuple[str, Any]], path: str = '', depth: int = 0) -> None:
    """把嵌套 JSON 摊平成 ``[(键路径, 标量), …]``。深度封顶，防病态结构。"""
    if depth > 6:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            _flatten(value, out, f'{path}.{key}' if path else str(key), depth + 1)
    elif isinstance(node, list):
        for pos, value in enumerate(node):
            _flatten(value, out, f'{path}[{pos}]', depth + 1)
    else:
        out.append((path, node))


def _leaf_key(path: str) -> str:
    return _INDEX_RE.sub('', path.split('.')[-1]).strip().lower()


def _clean(value: Any, limit: int = MAX_VALUE_CHARS) -> str:
    text = str(value).strip()
    if len(text) > limit:
        text = text[:limit] + '…'
    return text


def _is_url(text: str) -> bool:
    return text.startswith(('http://', 'https://'))


def _material(round_name: str, path: Path) -> dict[str, Any] | None:
    """读一份材料 -> ``{round,file,point_in_time,cautions,sources,facts,contract}``。"""
    try:
        raw = path.read_text(encoding='utf-8')
    except (OSError, UnicodeDecodeError):
        return None
    if path.suffix.lower() == '.md':
        text = raw.strip()
        if not text:
            return None
        # 第三轮的「…评分合同_v0.md」就是取数口径本身：整篇太长，取开头一段
        # （概况 + 边界）当口径参照，比只给文件名有用得多。
        return {'round': round_name, 'file': path.name, 'contract': _clean(text)}
    try:
        data = json.loads(raw)
    except ValueError:
        return None

    leaves: list[tuple[str, Any]] = []
    _flatten(data, leaves)
    point_in_time: dict[str, str] = {}
    cautions: list[str] = []
    sources: list[str] = []
    status: list[str] = []
    facts: list[dict[str, str]] = []
    for key_path, value in leaves:
        if value is None or isinstance(value, bool):
            continue
        text = _clean(value)
        if not text:
            continue
        key = _leaf_key(key_path)
        if _is_url(text):
            if text not in sources:
                sources.append(text)
            continue
        if key in _SKIP_KEYS or any(hint in key for hint in _SKIP_FACT_HINTS):
            continue
        display = _TIME_KEYS.get(key) or (
            '时点' if key.endswith(('_as_of', '_asof')) else None)
        if display:
            point_in_time.setdefault(display, text)
            continue
        if any(hint in key for hint in _STATUS_HINTS):
            if text not in status:
                status.append(text)
            continue
        if any(hint in key for hint in _CAUTION_HINTS):
            entry = f'{key_path}: {text}'
            if entry not in cautions:
                cautions.append(entry)
            continue
        facts.append({'field': key_path, 'value': text})

    return {
        'round': round_name,
        'file': path.name,
        'point_in_time': point_in_time,
        'cautions': cautions,
        'sources': sources,
        'status': status,
        'facts': facts,
    }


def _budget(payload: dict[str, Any]) -> bool:
    """把超限的 facts 从尾部削到预算内；返回是否发生了截断。"""
    def size() -> int:
        return len(json.dumps(payload, ensure_ascii=False))

    truncated = False
    while len(payload['facts']) > MAX_FACTS:
        payload['facts'].pop()
        truncated = True
    while payload['facts'] and size() > MAX_TOTAL_CHARS:
        payload['facts'].pop()
        truncated = True
    return truncated


def _record(items: list[tuple[str, Path]]) -> dict[str, Any] | None:
    """把一道题的各轮历史材料并成一块降级标注的静态 Gold。"""
    point_in_time: dict[str, str] = {}
    cautions: list[str] = []
    sources: list[str] = []
    status: list[str] = []
    facts: list[dict[str, str]] = []
    materials: list[dict[str, str]] = []
    seen_contract: set[str] = set()
    seen_fact: set[tuple[str, str]] = set()
    for round_name, path in items:
        entry = _material(round_name, path)
        if not entry:
            continue
        materials.append({'round': entry['round'], 'file': entry['file']})
        for name, value in (entry.get('point_in_time') or {}).items():
            point_in_time.setdefault(name, value)
        for text in entry.get('cautions') or []:
            if text not in cautions:
                cautions.append(text)
        for text in entry.get('status') or []:
            if text not in status:
                status.append(text)
        for text in entry.get('sources') or []:
            if text not in sources:
                sources.append(text)
        contract = entry.get('contract')
        if contract and entry['file'] not in seen_contract:
            seen_contract.add(entry['file'])
            facts.append({'field': f"{entry['file']}（合同/说明）", 'value': contract})
        for fact in entry.get('facts') or []:
            key = (fact['field'], fact['value'])
            if key in seen_fact:
                continue
            seen_fact.add(key)
            facts.append(fact)

    payload: dict[str, Any] = {
        'kind': 'static_historical_gold',
        'confidence': 'downgraded_reference_only',
        'applies_to_current_run': False,
        'note': NOTE,
        'point_in_time': point_in_time,
        'status': status,
        'cautions': cautions,
        'sources': sources[:40],
        'facts': facts,
        'materials': materials,
    }
    payload['truncated'] = _budget(payload)
    # 空字段不进 Judge 包：与 ``reference_answers.for_task`` 同一口径。
    return {key: value for key, value in payload.items()
            if value or key == 'applies_to_current_run'}


_INDEX: dict[str, dict[str, Any]] = {}


def _index() -> dict[str, dict[str, Any]]:
    """``题号 -> 静态历史 Gold``。整批只扫一遍；资产在跑批期间不变。"""
    if not _INDEX:
        for tid, items in _scan().items():
            record = _record(items)
            if record:
                _INDEX[tid] = record
    return _INDEX


def reset_cache() -> None:
    """清空索引（测试 / 中途换资产根时用）。"""
    _INDEX.clear()


def for_task(task_id: str) -> dict[str, Any] | None:
    """该题的**静态**历史 Gold；没有就返回 ``None``。

    返回的是副本：调用方（Judge 包组装）不该改到缓存里的那份。
    """
    record = _index().get(str(task_id or ''))
    return copy.deepcopy(record) if record else None


def summary() -> dict[str, Any]:
    index = _index()
    return {
        'packs': {name: str(path) for name, path in _pack_dirs().items()},
        'tasks': len(index),
        'task_ids': sorted(index),
        'materials': sum(len(rec.get('materials') or []) for rec in index.values()),
        'with_point_in_time': sum(1 for rec in index.values() if rec.get('point_in_time')),
        'with_cautions': sum(1 for rec in index.values() if rec.get('cautions')),
        'with_facts': sum(1 for rec in index.values() if rec.get('facts')),
    }


def selftest() -> list[str]:
    """离线自检；评分资产包不在时只报告「无可查」，不算失败。"""
    problems: list[str] = []
    if not _pack_dirs():
        return problems
    index = _index()
    if not index:
        problems.append('评分资产包在，但一份静态历史 Gold 也没读到')
    if for_task('__missing__') is not None:
        problems.append('不存在的题不应返回静态历史 Gold')
    for tid, record in list(index.items())[:20]:
        if record.get('applies_to_current_run') is not False:
            problems.append(f'{tid}：静态历史 Gold 没有写死 applies_to_current_run=False')
        if record.get('kind') != 'static_historical_gold':
            problems.append(f'{tid}：静态历史 Gold 的 kind 标注不对')
    return problems
