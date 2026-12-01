"""正确性的字段级 Gold 对照（``gold_assertions`` 的可用实现）。

## 这个模块解决什么问题

冻结引擎里 ``evaluate_gold_assertions`` 只给 ``LEG-054`` 写了一条硬编码分支，
其余 11 题一律落到：

    unknown / "no auditable field-level comparison was supplied" / GOLD_COMPARISON_MISSING

后果是全批 **33/36 格的正确性判「不可评分」**，而正确性在 12 题里占 25–40 的权重
（全场最重）。政策是「按可用权重归一、不可评分维度不补零」，于是正式总分只剩
过程与交付质量，答得对不对根本没进分。

## 为什么现在能判了

两件事凑齐了：

1. **冻结 Gold 的事实本身大多在**。``gold_snapshot.json`` 的 ``facts`` 里有
   LEG-017 的价格/昨收、LEG-027 的 889 只逐行记录、LEG-019 的 22 条分红、
   LEG-038 的 19 条公告与分类汇总、LEG-001 的分部指标。缺的 ``missing`` 里
   有一大半是 ``request_id``/``trace_id``/``schema_version`` 这类**审计元数据**，
   不是评分事实。
2. **RC6 校准确认了收敛答案**。``gold_calibration_rc6.json`` 的
   ``adjudication.accepted_gold`` 是三张回收卡（ARCH-A/B/C）交叉核对后的结论，
   冻结引擎正是为它预留了 ``calibration_gold_complete`` 放行开关。

所以本模块**只做「已有冻结事实 vs 回答」的逐字对照**，不新增取数、不改冻结资产、
不重算 ``content_sha256``。

## 判分口径（三条硬规矩）

- **只认逐字命中**。数字按字符串出现判断，不做语义等价、不做单位换算猜测。
  「829.32」不会被当成「819.32」，``1.3元`` 与 ``0.13元`` 各自独立核。
- **不补零**。核不出来的项记 missing，不当作错——错误认定必须有明确反证。
- **可核项少于 3 个就不出分**。样本太小的比例没有意义，退回 ``unknown``
  让上层按「证据不足」处理，而不是拿 1/1 冒充满分。

## 阈值

命中率映射沿用合同里的 ``ratio_score_bands``（1.0→5、0.9→4、0.75→3、0.5→2、
>0→1）。这些档位是合同冻结的，本模块**不自定义**，只把比例喂给
``_count_outcome``。

## 重跑评审的边界

``partial`` 的 Gold 允许出分，依据是 ``gold_calibration_rc6`` 的 ``accepted_gold``
已经在题卡层面把「哪些事实算数」冻结下来了。但**这不等于说 Gold 完整**：
报告里仍要如实标 ``partial``，正确性这一维的覆盖度也要标出来（有几项可核、
几项因 Gold 缺口无法核验）。把 partial 说成 complete 是另一类错误。

## 本批 Gold 的三条来路（优先级从高到低）

1. **逐题策展断言**（``correctness_assertions``）——人定一次、冻结成 JSON。
2. **本批按基准日取来的 Gold**：``gold_override``（``rebuild_gold`` 独立打 MCP
   重拓）与 ``dynamic_gold``（本批 Gold 生成者 Claude 的作答，见
   :mod:`eval_suite.gold.dynamic_gold`）。两者都天然同期，不过时间闸；谁在前由
   ``--gold-source`` 决定，默认独立取数优先。
3. **冻结 Gold 的 ``gold_evidence``**——要先过同期闸；不同期一律退回 ``unknown``。

反向核对对三者的用法完全相同（只问「回答主张的数值在不在这份文本里」），差别只在
证据强度，所以来源始终写进 ``observed.source`` 与证据句：读者必须能看出这个正确性
分是拿什么当尺子量出来的。
"""
from __future__ import annotations

import re
from typing import Any

from eval_suite.core import config
from eval_suite.gold import correctness_assertions as _curated

#: 低于这个可核项数，比例没有统计意义，退回 ``unknown``。
#: 取 2 而不是 3：策展要点本来就少（12 题实测 2–5 条），LEG-054 两条要点
#: 全中是**真的全中**，卡在 3 会把这题也误判成不可评。两条里错一条就是 0.5，
#: 已经落进合同的 2 分档，区分度够。
MIN_CHECKABLE = 2

#: 数字提取：带千分位或不带的十进制数。用于「回答里有没有出现这个值」。
_NUMBER = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?")


def _text(value: Any) -> str:
    return str(value if value is not None else "")


def _gold_assessment(bundle: Any) -> str:
    """Gold 完整度标签。**自己从 snapshot 读**而不是靠 bundle 的属性。

    两种 bundle 都会喂进来：编译产物 ``TaskBundle`` 与冻结包 ``FrozenTaskBundle``，
    只有后者有 ``gold_assessment`` 属性。适配器读原始字段就能两边通用，
    不必要求调用方保证属性齐全。
    """
    snapshot = getattr(bundle, "gold_snapshot", None) or {}
    return str(
        snapshot.get("freeze_assessment")
        or (snapshot.get("freeze") or {}).get("assessment")
        or ""
    )


def _gold_contract(bundle: Any) -> dict[str, Any]:
    contract = getattr(bundle, "gold_contract", None)
    return contract if isinstance(contract, dict) else {}


def _gold_type(bundle: Any) -> str:
    """Gold 类型：``static`` / ``runtime_dynamic``。

    两条来源，任一命中即可认定静态：
    ① ``gold_contract.gold_type``（冻结包有，编译产物没有）；
    ② ``gold_contract.runtime_modes == ["static_from_task_input"]``。
    编译产物只有 ``gold_snapshot``，所以再补一条**兜底判据**：快照里带
    ``facts.rows``（LEG-054 那种逐行指标表）就是题面静态生成的结构。
    兜底只在读不到 contract 时用，不覆盖明确的声明。
    """
    contract = _gold_contract(bundle)
    declared = str(contract.get("gold_type") or "").strip()
    if declared:
        return declared
    modes = contract.get("runtime_modes")
    if isinstance(modes, list) and modes == ["static_from_task_input"]:
        return "static"
    facts = (getattr(bundle, "gold_snapshot", None) or {}).get("facts")
    if isinstance(facts, dict) and isinstance(facts.get("rows"), list):
        return "static"
    return ""


def _strip_thousands(s: str) -> str:
    return s.replace(",", "")


def _candidate_forms(value: Any) -> list[str]:
    """一个 Gold 数值在回答里可能的**逐字**写法。

    只做去千分位与去尾零这两种正则层面的等价——它们不改变数值本身。
    刻意**不**做「亿元 ↔ 万元」这类单位换算：那要认定回答用的哪个单位，
    属于猜，违反本仓库「取不到就留空」的纪律。
    """
    raw = _text(value).strip()
    if not raw:
        return []
    forms = {raw, _strip_thousands(raw)}
    # 819.32 / 819.320 / 819.3200 → 同时收 819.32
    m = re.fullmatch(r"(\d+(?:\.\d+)?)", _strip_thousands(raw))
    if m:
        num = m.group(1)
        forms.add(num)
        if "." in num:
            forms.add(num.rstrip("0").rstrip("."))
    return [f for f in forms if f]


def _hit(value: Any, answer: str, answer_compact: str) -> bool:
    for form in _candidate_forms(value):
        if form and (form in answer or form in answer_compact):
            return True
    return False


#: 要点里这些词是**修饰语**，不是要核的事实，取数字时必须跳过。
#: 「同比+12.4%」的 12.4 是事实，「2026-09-14」里的 2026/09/14 是日期分片。
_NOISE_NUMBERS = {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10"}


def _point_hit(point: str, answer: str, answer_compact: str) -> bool:
    """一个策展要点算不算「被回答了」：其中的**实质性数字**大部分出现。

    只要点里的数字，不要整句。要点是「筛选日为最近完整交易日2026-09-14」，
    回答写「2026-09-14」就算命中，不必逐字复现整句——那是覆盖度的活。

    判定取「关键数字命中过半」而不是全中：一个要点常带多个数字
    （「09:56附近快照20.33元、涨跌约-0.25%」有三个），要求全中会把
    答得基本对的判成错。过半是保守下限，配合上层 0.75 的 3 分档用。

    过滤三类噪声，避免把「小数点后的 0」「序号」当事实：
    ① 长度 1–2 的纯整数（多为序号、单位系数）；
    ② 日期分片（``2026-09-14`` 拆成 2026/09/14 三个数，回答里只要年月日
       分开写就会假命中，所以整日期**整体核**，拆出来的碎片不单独核）；
    ③ 重复值只算一次。
    """
    dates = _ISO_DATE.findall(point)
    date_literals = [f"{y}-{m}-{d}" for y, m, d in dates]
    # 从要点里挖数字，但把日期先抠掉，免得它的分片混进数字列表。
    stripped = _ISO_DATE.sub(" ", point)
    numbers: list[str] = []
    seen: set[str] = set()
    for raw in _NUMBER.findall(stripped):
        norm = raw.rstrip("0").rstrip(".") if "." in raw else raw
        if not norm or norm in _NOISE_NUMBERS or norm in seen:
            continue
        if len(norm.replace(".", "")) < 2:
            continue
        seen.add(norm)
        numbers.append(norm)

    if date_literals:
        # 日期要点：核日期本身。
        if any(d in answer or d.replace("-", "") in answer_compact for d in date_literals):
            return True
    if not numbers:
        return bool(date_literals)  # 只有日期就按日期判，否则算不可核
    ok = sum(1 for n in numbers if _hit(n, answer, answer_compact))
    return ok * 2 >= len(numbers)


def _walk_scalars(obj: Any, prefix: str = "") -> list[tuple[str, Any]]:
    """把嵌套 facts 摊成 ``[(路径, 标量)]``，跳出纯文本/ID 字段。

    哪些字段算「可核事实」：
    - 数值、非空字符串算；
    - 明确的标识（``security_code``/``symbol``）算；
    - **``*_id``、``sha256``、``source_link``、``request_id`` 等审计字段不算**
      ——它们不是评分事实，要求回答逐字写出哈希是荒唐的；
    - ``None`` 不算（Gold 自己都没有值，拿什么核）。
    """
    out: list[tuple[str, Any]] = []
    skip_tokens = ("id", "sha256", "hash", "link", "url", "path", "as_of",
                   "timestamp", "timezone", "schema_version", "trace", "request")

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                key_s = str(key)
                leaf = key_s.split(".")[-1].lower()
                if any(tok in leaf for tok in skip_tokens):
                    continue
                walk(value, f"{path}.{key_s}" if path else key_s)
        elif isinstance(node, (list, tuple)):
            for i, value in enumerate(node):
                walk(value, f"{path}[{i}]")
        else:
            tail = path.split(".")[-1].split("[")[0].lower()
            if any(tok in tail for tok in skip_tokens):
                return
            if node is None:
                return
            if isinstance(node, str) and not node.strip():
                return
            out.append((path, node))

    walk(obj, prefix)
    return out


def _curated_points(bundle: Any) -> list[tuple[str, str]]:
    """策展过的必核事实——``gold_evidence`` 的要点行。

    **为什么不拿 ``gold_snapshot.facts`` 摊平了比**：我第一版就是那么写的，
    实测立刻露馅。LEG-027 的 facts 里有 889 条逐行选股记录，摊出 **3788 个
    标量**，而回答是一句「结果 889 只、未截断」——命中率算出来 0.26%，
    三家全判 0 分。**Gold 里躺着的不等于回答该复现的**。

    ``gold_evidence``（测试集第五部分「已采纳Gold」）才是策展层：它是
    人把 Gold 收敛成几条**要点**后的结果，正是合同里
    ``structured_observation_required`` 指的那个粒度。
    LEG-017 是「昨收20.38元」「09:56附近快照20.33元」三条，而不是 21 个标量。

    要点里只取**含数字的**那些——没数字的句子判不了逐字命中，硬判就是猜。
    """
    from eval_suite.ingest.assets import load_frozen_bundle  # 局部导入，避免与 assets 循环
    out: list[tuple[str, str]] = []
    text = _text(getattr(bundle, "gold_evidence", ""))
    for line in text.splitlines():
        line = line.strip().lstrip("•").strip()
        if not line:
            continue
        numbers = _NUMBER.findall(line)
        if numbers:
            out.append((line[:60], line))
    return out


def _accepted_gold_facts(bundle: Any) -> list[tuple[str, Any]]:
    """RC6 校准确认的收敛事实，作为 Gold 的补充来源。"""
    calibration = getattr(bundle, "gold_calibration", None)
    if not isinstance(calibration, dict):
        return []
    adjudication = calibration.get("adjudication") or {}
    out: list[tuple[str, Any]] = []
    for i, item in enumerate(adjudication.get("accepted_gold") or []):
        if isinstance(item, str):
            # 一整句结论里的数字才是可核的；整句本身不做匹配。
            for j, num in enumerate(_NUMBER.findall(item)):
                out.append((f"rc6.accepted_gold[{i}].num[{j}]", num))
    return out


_ISO_DATE = re.compile(r"(20\d{2})-(\d{2})-(\d{2})")


def _date_of(value: Any) -> tuple[int, int, int] | None:
    m = _ISO_DATE.search(_text(value))
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


#: 本批重拓的 Gold（``rebuild_gold`` 的产物）。键是 task_id。
#: 由 ``set_override`` 注入——**不落全局文件读取**，因为同一进程可能连评两批，
#: 缓存住上一批的 Gold 会串味。
_OVERRIDE: dict[str, dict[str, Any]] = {}


def set_override(override: dict[str, dict[str, Any]] | None) -> None:
    """注入本批按 ``run_as_of`` 重取的 Gold（见 :mod:`rebuild_gold`）。"""
    _OVERRIDE.clear()
    if override:
        _OVERRIDE.update(override)


def load_override(run_dir: Any) -> dict[str, dict[str, Any]]:
    """从 ``<run_dir>/03_compiled_assets/gold_override/*.json`` 读本批的 Gold 覆盖。"""
    import json as _json
    from pathlib import Path as _Path

    root = _Path(run_dir) / "03_compiled_assets" / "gold_override"
    out: dict[str, dict[str, Any]] = {}
    if not root.is_dir():
        return out
    for path in sorted(root.glob("*.json")):
        try:
            data = _json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError, TypeError):
            continue
        task_id = str(data.get("task_id") or path.stem)
        if data.get("points"):
            out[task_id] = data
    return out


#: 本批的**动态 Gold**：由本批跑批里的 Gold 生成者（Claude，见
#: :mod:`eval_suite.gold.dynamic_gold`）逐题回答构成。键是 task_id。
#:
#: 与 ``_OVERRIDE`` 同理由 ``set_dynamic_gold`` 注入、不落全局文件读取。它与
#: ``_OVERRIDE`` **分开存**而不是合并：两者证据强度不同（一个是独立取数，一个是
#: 另一个 Agent 的作答），合并之后就再也说不出「这条 Gold 是哪来的」，而正确性的
#: 证据句必须说得出——它决定了读者该把这个分数信到什么程度。
_DYNAMIC: dict[str, dict[str, Any]] = {}

#: 动态 Gold 是否优先于独立重拓的 Gold（``--gold-source dynamic`` 置真）。
_DYNAMIC_PREFERRED = False


def set_dynamic_gold(
    records: dict[str, dict[str, Any]] | None, *,
    prefer: bool = False, enabled: bool = True,
) -> None:
    """注入本批的动态 Gold（``dynamic_gold.build`` 的产物）。

    ``enabled=False``（``--gold-source none``）等同于没有这份 Gold。它是留给
    「不带动态 Gold 跑一批做对照」的口子，不是静默降级：诊断里会记下当时的口径。
    """
    global _DYNAMIC_PREFERRED
    _DYNAMIC.clear()
    _DYNAMIC_PREFERRED = bool(prefer)
    if enabled and records:
        _DYNAMIC.update(records)


def dynamic_gold_source() -> str:
    """当前生效的 Gold 口径，供诊断与报告披露（没有就说没有）。"""
    if not _DYNAMIC:
        return "未启用"
    where = "优先于独立重拓 Gold" if _DYNAMIC_PREFERRED else "排在独立重拓 Gold 之后"
    harness = next(
        (str(record.get("gold_harness") or "").strip()
         for record in _DYNAMIC.values()
         if str(record.get("gold_harness") or "").strip()),
        config.GOLD_HARNESS,
    )
    return f"{harness} 动态 Gold {len(_DYNAMIC)} 题（{where}）"


def dynamic_gold_for(task_id: str) -> dict[str, Any] | None:
    '''该题当前生效的动态 Gold 记录；没有就返回 ``None``。

    Judge 包要用它作为参考材料（``judge.build_packet``），所以必须走同一个
    ``_DYNAMIC``：``--gold-source none`` 时 ``set_dynamic_gold`` 会清空它，
    Judge 也就看不到动态 Gold，口径与 Validator 保持一致。
    '''
    return _DYNAMIC.get(str(task_id or ''))


#: 逐题手工策展的正确性断言（``correctness_assertions`` 的产物）。键是 task_id。
#: 与 ``_OVERRIDE`` 同理由 ``set_assertions`` 注入、不落全局文件读取。
_ASSERTIONS: dict[str, dict[str, Any]] = {}


def set_assertions(assertions: dict[str, Any] | None) -> None:
    """注入本批的策展断言（``correctness_assertions.json`` 的 ``tasks`` 段）。"""
    _ASSERTIONS.clear()
    tasks = (assertions or {}).get("tasks") if isinstance(assertions, dict) else None
    if isinstance(tasks, dict):
        _ASSERTIONS.update(tasks)


def load_assertions(run_dir: Any) -> dict[str, Any] | None:
    """从 ``<run_dir>/03_compiled_assets/correctness_assertions.json`` 读策展断言。"""
    return _curated.load(run_dir)


def _assertions_of(bundle: Any) -> dict[str, Any]:
    return _ASSERTIONS.get(str(getattr(bundle, "task_id", "") or ""), {})


def _facts_of(bundle: Any) -> dict[str, Any]:
    """这一题该拿哪一份 Gold 去核，连同它的来源标签（供反向核对）。

    两份候选都带 ``base_date``，即按本批基准日取的、天然同期，所以**不必再过时间
    闸**——那道闸是给冻结 Gold 专用的（它停在 2026-09-15）。谁在前由 ``--gold-source``
    决定，默认**独立取数优先**：它不读任何 Agent 的回答，证据强度高于另一份。

    ``label`` 会原样进正确性的证据句，所以要带出来源与来源模型——把两份 Gold
    在报告里说成同一件事，读者就没法判断这个正确性分该信几分。
    """
    task_id = str(getattr(bundle, "task_id", "") or "")
    dynamic = _DYNAMIC.get(task_id)
    override = _OVERRIDE.get(task_id)
    # 静态题（LEG-054 这类 ``static_from_task_input``、冻结完整度 complete）的
    # Gold 就是题面本身，与哪一天跑无关；此时另一 Agent 的同题作答只会把来源
    # 降级成「不可比」。即使显式 ``--gold-source dynamic``，也不拿它盖住冻结的
    # 静态 Gold——动态 Gold 只用于运行时动态题。
    if (dynamic
            and _gold_type(bundle) == "static"
            and _gold_assessment(bundle) == "complete"):
        dynamic = None
    if dynamic and (_DYNAMIC_PREFERRED or not override):
        record, source = dynamic, "claude_dynamic_gold"
    else:
        record, source = override, "gold_override"
    if not record:
        return {}
    text = "\n".join(_text(p) for p in record.get("points") or [])
    harness = str(record.get("gold_harness") or config.GOLD_HARNESS)
    label = ("独立重拓 Gold" if source == "gold_override"
             else f"{harness} 动态 Gold"
             + (f"（来源模型 {record.get('gold_model')}）"
                if record.get("gold_model") else ""))
    return {
        "text": text,
        "base_date": record.get("base_date"),
        "task_id": task_id,
        "source": source,
        "label": label,
    }


#: 答案里哪些数字算「事实主张」。太小的数（页码、序号、百分比小数）不当主张核。
_MIN_CLAIM_DIGITS = 3

#: **不是**事实主张的数字长什么样（VFIX-01）。第九版之前，回答里的数字被直接拿去
#: 做事实分母，于是 URLs 里的编号、``E-001`` 这类证据编号、``图 3``／``附件 2``
#: 这类序号、脚注 ``[1]``、版本号全进了分母——「引用格式」被算成「答错」。
#: 判据只认**可观察的书写形态**，不猜语义：数字紧贴着编号词或标识前缀，就不当
#: 经营事实核。
_NON_FACT_PREFIX = (
    "E-", "e-", "NO.", "No.", "no.", "ID", "ID.", "id", "id.",
    "表", "图", "附件", "附录", "第", "页", "步", "V", "v", "Ver", "ver",
    "版本", "编号", "编号：", "序号",
)
#: 数字**后面**跟着这些字，说明它在说编号（``3 号``／``2 章``），不是在报事实。
_NON_FACT_SUFFIX = ("号", "章", "节", "条", "步", "页", "项")
#: 脚注与列表序号：``[1]``／``（1）``／``①``。
_FOOTNOTE = re.compile(r"[\[（(【]\s*\d{1,3}\s*[\]）)】]|[\u2460-\u2473]")
#: URL 与邮箱：整段跳过，链接数字不默认属于经营事实。
_URLISH = re.compile(r"(?:https?://|www\.)\S+|[\w.+-]+@[\w-]+\.[\w.-]+")
#: 一个日期串：年/月/日三个分量不是三个独立主张，不能拆开进分母。
_DATE_STRING = re.compile(
    r"\d{4}\s*[-/年]\s*\d{1,2}\s*[-/月]\s*\d{1,2}\s*日?|\d{1,2}\s*月\s*\d{1,2}\s*日"
)


def _looks_like_identifier(before: str, after: str) -> bool:
    """数字是不是**标识符**而不是事实主张。只看紧邻的书写形态。

    前缀要先 ``rstrip``：``图 123``／``版本 1234`` 这类写法里编号词与数字之间
    通常有一个空格，不剥掉就会把空格当成前缀的一部分而漏判。
    """
    tail = before.rstrip()[-4:]
    if any(tail.endswith(prefix) for prefix in _NON_FACT_PREFIX):
        return True
    return any(after.startswith(suffix) for suffix in _NON_FACT_SUFFIX)


def _sentence_of(line: str, needle: str) -> str:
    """命中所在的那一句（截断到 80 字），供报告逐条定位。"""
    at = line.find(needle)
    if at < 0:
        return line.strip()[:80]
    start = max(line.rfind(mark, 0, at) for mark in "。；;！!") + 1
    ends = [line.find(mark, at) for mark in "。；;！!"]
    end = min([e for e in ends if e >= 0] or [len(line)])
    return line[start:end].strip()[:80]


def _claim_records(answer: str) -> list[dict[str, Any]]:
    """从回答里抽出**事实主张**性质的数值，并逐条给出定位。

    这是**唯一一个不靠猜的判据形态**：不改写 Gold、不猜「Gold 里哪些数该核」，
    只问一句「回答自己报的这些数，在独立取来的当期数据里找不找得到」。

    第九版按 VFIX-01 收窄了两处口径：

    1. **不把标识／元数据当事实**——URL 里的编号、证据编号（``E-001``）、序号
       （``图 123``／``附件 456``）、脚注（``[123]``）、版本号一律不进分母；完整
       日期串（``2026-09-15``／``9 月 15 日``）整体掩码，不把年／月／日拆成三个
       主张。期间是否对得上由 ``_comparability`` 单独判，不靠数值命中率兜。
    2. **每条主张带定位**——返回 ``{claim, kind, rule, context}``，报告要能指到
       「哪一句、按哪条规则、与什么冲突」，而不是只给一个命中率。
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for line in answer.splitlines():
        masked = _DATE_STRING.sub(" ", _FOOTNOTE.sub(" ", _URLISH.sub(" ", line)))
        for match in _NUMBER.finditer(masked):
            raw = match.group(0)
            norm = raw.replace(",", "")
            if "." in norm:
                norm = norm.rstrip("0").rstrip(".")
            if len(norm.replace(".", "")) < _MIN_CLAIM_DIGITS:
                continue
            if _looks_like_identifier(masked[:match.start()], masked[match.end():].lstrip()):
                continue
            if norm in seen:
                continue
            seen.add(norm)
            out.append({
                "claim": norm,
                "kind": "number",
                "rule": "回答自报的数值须能在独立取来的当期数据中找到",
                "context": _sentence_of(line, raw),
            })
    return out


def _claim_coverage(answer: str, gold_text: str) -> dict[str, Any]:
    """回答主张的数值中，有多少能在独立取来的当期数据里找到。

    逐条给出结论（VFIX-01 §2.7）：``supported``（证据支持）／``unsupported``
    （这份对照里没有）。**未核上不等于被反驳**——Gold 没收录的补充事实本来就可能
    不在其中，所以「反驳」要由调用方按证据强度另行认定（见 ``_comparability``）。
    """
    compact_gold = re.sub(r"[\s,]", "", gold_text)
    records = _claim_records(answer)
    supported: list[dict[str, Any]] = []
    unsupported: list[dict[str, Any]] = []
    for record in records:
        claim = str(record["claim"])
        target = supported if (claim in gold_text or claim in compact_gold) else unsupported
        target.append({**record, "verdict": "supported" if target is supported else "unsupported"})
    total = len(records)
    return {
        "claims": total,
        "supported": len(supported),
        "ratio": round(len(supported) / total, 4) if total else None,
        "supported_records": supported[:40],
        "unsupported_records": unsupported[:40],
        "unsupported": [str(r["claim"]) for r in unsupported][:40],
    }


#: 能当**事实基准**的来源。``claude_dynamic_gold`` 不在其中：那是另一个 Agent
#: 的作答，只能当待复核对照，不能因为冠了 Gold 这个名字就取得独立真值地位
#: （VFIX-02 §3.3）。``curated_assertions`` 是逐题策展、人定一次冻结下来的判据。
INDEPENDENT_BASES = frozenset({"gold_override", "gold_evidence", "curated_assertions"})


def _same_period(run_as_of: str, gold_as_of: str, source: str) -> bool:
    """运行时点与 Gold 基准日是否可视为同一期。

    常规判据是**同一日历日**。唯一例外是 ``gold_override`` /
    ``claude_dynamic_gold`` 的跨零点：
    批次基准日 10-27、某条 run 因重试拖到 10-28 09:12 才结束——它在开盘前
    看到的仍是 10-27 收盘，与按基准日取的 Gold 是同一份行情。若不允许这一天
    的余量，一条慢 run 就会让整格正确性退回 ``unknown``。

    余量只给到**次日 09:30 开盘前**；开盘后再放行就等于拿新行情判旧答案。
    """
    if run_as_of[:10] == gold_as_of[:10]:
        return True
    if source not in ("gold_override", "claude_dynamic_gold"):
        return False
    run_date = _date_of(run_as_of)
    gold_date = _date_of(gold_as_of)
    if not run_date or not gold_date:
        return False
    from datetime import date as _date

    span = (_date(*run_date) - _date(*gold_date)).days
    if abs(span) != 1:
        return False
    # 哪一侧跨到次日都行；只要**较晚那一侧**在 09:30 开盘前，看到的就还是
    # 同一交易日收盘。
    later = run_as_of if span == 1 else gold_as_of
    m = re.search(r"[T ](\d{2}):(\d{2})", later)
    if not m:
        return False
    return (int(m.group(1)), int(m.group(2))) < (9, 30)


def _comparability(bundle: Any, runlog: dict[str, Any],
                   facts: dict[str, Any] | None = None) -> dict[str, Any]:
    """本次对照的**可比性**：来源是不是独立真值、时点对不对得上。

    必须与「一致性」分开记录（VFIX-02 §3.3）：一份 Gold 可以时点正确但来源不独立，
    也可以来源独立却不同期。两者都会让「与它不同」这个结论失去意义，但理由不同、
    处置也不同——来源不独立时不是扣分，是转待核。

    ``run_as_of`` 只从 ``batch_as_of`` 取，并把它记进 ``run_as_of_field``：
    方案 §3.4 要求 run_as_of／batch_as_of／运行结束时间**不得静默互相替代**，
    读者要能看出这个判定用的是哪个时点、来自哪个字段。
    """
    source = str((facts or {}).get("source") or "")
    run_as_of = _text(runlog.get("batch_as_of"))
    gold_as_of = _text((facts or {}).get("base_date"))
    if not source:
        snapshot = getattr(bundle, "gold_snapshot", None) or {}
        gold_as_of = _text(snapshot.get("as_of"))
    # 静态题的 Gold 来自**题面本身**（``static_from_task_input``），与哪一天跑
    # 无关：既不靠它判来源可比，也不该被时点闸拦。这条豁免与
    # ``_time_confounded`` 保持一致（VFIX-03 §4.3：不同来源适用不同时点口径）。
    static_input = _gold_type(bundle) == "static"
    if source:
        # ``--gold-source dynamic`` 是调用方显式选择「以本批动态 Gold 为准」。
        # 这时它就是本批的评分基准，不再按「另一个 Agent 的作答」转待核；
        # 默认 ``none`` 不使用动态 Gold，``auto`` 仍保持独立来源优先。
        independent = (source in INDEPENDENT_BASES
                       or (source == "claude_dynamic_gold" and _DYNAMIC_PREFERRED))
    else:
        independent = static_input
    same_period = (static_input or not run_as_of or not gold_as_of
                   or _same_period(run_as_of, gold_as_of, source))
    if not independent:
        status = "not_comparable"
        reason = (f"对照来源是{_text((facts or {}).get('label')) or '另一份作答'}"
                  "（另一个 Agent 的回答），不是独立真值；"
                  "「这份对照里没有这个数」不能当「事实错误」")
    elif not same_period:
        status = "not_comparable"
        reason = f"Gold 时点 {gold_as_of} 与本次运行 {run_as_of} 不同期"
    else:
        status, reason = "comparable", ""
    return {
        "status": status,
        "reason": reason,
        "independent": independent,
        "same_period": same_period,
        "base_kind": source or ("frozen_gold_evidence" if gold_as_of else ""),
        "base_label": _text((facts or {}).get("label")),
        "gold_as_of": gold_as_of,
        "run_as_of": run_as_of,
        "run_as_of_field": "batch_as_of",
    }


def _decision(dimension: str, *, applicable: str, verdict: str,
              evidence: str, effect: str, root_cause_id: str = "",
              requires_human: bool = False) -> dict[str, Any]:
    """VFIX-01 §9 的统一判定记录：定位／对象／适用性／结论／证据／影响／裁决。"""
    return {
        "dimension": dimension,
        "applicable": applicable,
        "verdict": verdict,
        "evidence": evidence,
        "effect": effect,
        "root_cause_id": root_cause_id,
        "requires_human": bool(requires_human),
        "auto_effective": not requires_human and effect != "",
    }


def _time_confounded(bundle: Any, runlog: dict[str, Any]) -> str:
    """Gold 快照与本次运行是否**不同期**。不同期就返回原因，同期返回空串。

    这是本模块最重要的一道闸，也是我第一版漏掉、实测才发现的。

    冻结 Gold 的 ``as_of`` 是 **2026-09-15 盘中**（LEG-017 记的恒生电子
    20.13 元、昨收 20.38）。而这批跑在 **2026-10-10**，三家回答的是
    **2026-10-09 收盘价 19.49 元**——**都是对的**。拿 9-15 的 Gold 去判
    10-09 的答案，会把三家全判成 0 分，而且从输出上看不出判错了。

    这类题（``gold_type`` 含「动态」）的 Gold 是**运行时动态**的：它必须绑定
    该次运行的 ``run_as_of``。冻结包里只有 9-15 那一批的动态 Gold，所以
    **对 10-10 这批它根本不适用**。

    判据宁可保守：日期不同期就拒绝出分，退回 ``unknown``，让上层按
    「证据不足」处理。宁可少判，不可错判——错判三家同 0 会把排名彻底搅乱。

    **例外：静态题直接放行**。``LEG-054`` 的 ``runtime_modes`` 是
    ``static_from_task_input``，它的 Gold 就是题面里那五个数字，与哪一天跑
    无关。对这种题设日期闸反而会误伤。判据取 ``runtime_modes`` 而不是
    ``gold_type``，因为前者才是「Gold 从哪来」的权威声明。
    """
    if _gold_type(bundle) == "static":
        return ""

    snapshot = getattr(bundle, "gold_snapshot", None) or {}
    gold_date = _date_of(snapshot.get("as_of"))
    run_date = _date_of(runlog.get("batch_as_of") or (runlog.get("environment") or {}).get("batch_as_of"))
    if gold_date is None or run_date is None:
        # 取不到任一日期就不敢放行：无法证明同期，按不适用处理。
        return f"无法确认 Gold 快照与运行同期（Gold as_of={snapshot.get('as_of')!r}）"
    if gold_date != run_date:
        return (f"Gold 快照时点 {snapshot.get('as_of')} 与本次运行 "
                f"{runlog.get('batch_as_of')} 不同期，冻结 Gold 不适用于本批")
    return ""

def evaluate(bundle: Any, runlog: dict[str, Any]) -> dict[str, Any]:
    """对一次运行做正确性的字段级对照。

    返回与冻结引擎 ``_base_outcome`` 同构的字典：
    ``{status, value, observed, evidence, root_cause_id}``。
    ``status`` 取 ``pass``/``fail``/``unknown``，``value`` 是 0–5 分。
    """
    reply = _text((runlog.get("final_output") or {}).get("reply"))
    if not reply.strip():
        return {
            "status": "fail", "value": 0.0,
            "observed": {"reply_chars": 0},
            "evidence": "答案为空，正确性无从对照",
            "root_cause_id": "EMPTY_ANSWER",
        }

    # 逐题手工策展的正确性断言优先于一切自动推法。自动从任意表格形状推
    # 「哪些数该核」失败六版（见 correctness_assertions 模块头）；策展是人定
    # 一次、冻结成 JSON，这里只做逐字/容差比对。断言自带 run_as_of，
    # 与本次运行不同期时执行器自己退回 unknown（不会拿旧 Gold 误判）。
    spec = _assertions_of(bundle)
    if spec:
        result = _curated.evaluate_task(
            spec, reply, str(runlog.get("batch_as_of") or "")
        )
        result.setdefault("observed", {})
        if isinstance(result["observed"], dict):
            result["observed"]["base_date"] = spec.get("base_date")
        return result

    # 本批按基准日取来的 Gold 优先（独立重拓的，或 Gold 生成者的作答，见
    # ``_facts_of``）：它们天然同期，不必再过时间闸。两份都没有才用冻结的
    # gold_evidence，那时才要判同期——冻结 Gold 停在 2026-09-15，对 10 月的批
    # 不适用。
    answer = reply
    answer_compact = re.sub(r"[\s,]", "", reply)
    facts = _facts_of(bundle)

    # 有本批的 Gold：用**反向核对**——回答主张的数值在不在这份 Gold 里。
    if facts.get("text"):
        comparability = _comparability(bundle, runlog, facts)
        coverage = _claim_coverage(answer, facts["text"])
        observed = {
            **coverage, "source": facts["source"],
            "base_date": facts.get("base_date"), "comparability": comparability,
        }
        if coverage["claims"] < MIN_CHECKABLE:
            return {
                "status": "unknown", "value": None,
                "observed": observed,
                "evidence": (f"回答仅含 {coverage['claims']} 个可核数值主张"
                             f"（<{MIN_CHECKABLE}），不足以判正确性"),
                "root_cause_id": "GOLD_COMPARISON_MISSING",
                "decision": _decision(
                    "L1_CORRECTNESS", applicable="confirmable",
                    verdict="unknown",
                    evidence=f"可核主张 {coverage['claims']} 项，少于下限 {MIN_CHECKABLE}",
                    effect="", root_cause_id="GOLD_COMPARISON_MISSING"),
            }
        ratio = float(coverage["ratio"] or 0.0)
        evidence = (
            f"反向核对（{facts['label']}，基准日 {facts.get('base_date')}）："
            f"回答 {coverage['claims']} 个数值主张中 {coverage['supported']} 个"
            f"可在该 Gold 中找到（{ratio:.0%}）"
        )
        unsupported = coverage["unsupported_records"][:3]
        if unsupported:
            evidence += "；未核上：" + "、".join(
                f"{r['claim']}（{r['context']}）" for r in unsupported)

        # VFIX-02：不可比时**不输出 mismatch 分**。未核上的主张转待核，维度留给
        # Judge，并在证据句里说明这次为什么不判——把「与另一份作答不同」写成
        # 「事实错误」正是 LEG-017 那类误判的来源。
        if comparability["status"] != "comparable":
            return {
                "status": "unknown", "value": None,
                "observed": {**observed, "verdict": "pending_review",
                             "unverified": coverage["unsupported"]},
                "evidence": (f"{evidence}。**不可比**：{comparability['reason']}；"
                             f"其中 {len(coverage['unsupported'])} 个未核上的主张"
                             "转待核，不由本规则出分（不构成事实错误的证据）"),
                "root_cause_id": "GOLD_DYNAMIC_NOT_AUTHORITATIVE",
                "decision": _decision(
                    "L1_CORRECTNESS",
                    applicable=comparability["status"],
                    verdict="unknown",
                    evidence=comparability["reason"],
                    effect="", root_cause_id="GOLD_DYNAMIC_NOT_AUTHORITATIVE",
                    requires_human=True),
            }

        score = _score_from_ratio(ratio, _ratio_bands())
        status = "pass" if score >= 5 else "fail"
        # 根因 id 跟来源走。独立取数／策展断言下的「没核上」是**与事实矛盾**——
        # 那批数据就是当期事实本身。
        mismatch = ("GOLD_DYNAMIC_MISMATCH"
                    if facts["source"] == "claude_dynamic_gold"
                    else "GOLD_CONTRADICTION")
        return {
            "status": status, "value": score, "observed": observed,
            "evidence": evidence,
            "root_cause_id": None if status == "pass" else mismatch,
            "decision": _decision(
                "L1_CORRECTNESS", applicable="comparable",
                verdict="pass" if status == "pass" else "fail",
                evidence=evidence,
                effect=("" if status == "pass" else f"上限 {score:g}/5"),
                root_cause_id="" if status == "pass" else mismatch),
        }

    confound = _time_confounded(bundle, runlog)
    if confound:
        return {
            "status": "unknown", "value": None,
            "observed": {
                "gold_as_of": (getattr(bundle, "gold_snapshot", None) or {}).get("as_of"),
                "run_as_of": runlog.get("batch_as_of"),
                "gold_assessment": _gold_assessment(bundle),
            },
            "evidence": confound,
            "root_cause_id": "GOLD_TIME_CONFOUNDED",
        }

    checks: list[dict[str, Any]] = []
    seen_literal: set[str] = set()
    for label, point in _curated_points(bundle):
        if point in seen_literal:
            continue
        seen_literal.add(point)
        checks.append({
            "source": "gold_evidence", "path": label, "expected": point,
            "hit": _point_hit(point, answer, answer_compact),
        })

    if not checks:
        return {
            "status": "unknown", "value": None,
            "observed": {"gold_assessment": "", "checkable": 0},
            "evidence": "该题没有策展过的可核事实要点（gold_evidence 为空）",
            "root_cause_id": "GOLD_COMPARISON_MISSING",
        }

    hits = [c for c in checks if c["hit"]]
    checked = len(checks)
    observed = {
        "gold_assessment": _gold_assessment(bundle),
        "checkable": checked,
        "hits": len(hits),
        "ratio": round(len(hits) / checked, 4),
        "missed": [c["path"] for c in checks if not c["hit"]][:40],
        "source": "gold_evidence",
    }

    if checked < MIN_CHECKABLE:
        return {
            "status": "unknown", "value": None, "observed": observed,
            "evidence": f"仅有 {checked} 个可逐字对照项（<{MIN_CHECKABLE}），不足以判正确性",
            "root_cause_id": "GOLD_COMPARISON_MISSING",
        }

    ratio = len(hits) / checked
    bands = _ratio_bands()
    score = _score_from_ratio(ratio, bands)
    status = "pass" if score >= 5 else "fail"
    evidence = (
        f"字段级对照：{len(hits)}/{checked} 项在回答中逐字命中"
        f"（命中率 {ratio:.0%}，Gold 完整度 {_gold_assessment(bundle) or '未标注'}）"
    )
    if not hits:
        evidence += "；核心事实一项未命中"
    return {
        "status": status, "value": score, "observed": observed,
        "evidence": evidence,
        "root_cause_id": None if status == "pass" else "GOLD_CONTRADICTION",
    }


def _ratio_bands() -> list[dict[str, Any]]:
    """合同里的分档；读不到就用冻结合同的默认值（同值，写死只为不崩）。"""
    bands = getattr(config, "RATIO_SCORE_BANDS", None)
    if bands:
        return list(bands)
    return [
        {"minimum_ratio": 1.0, "score_0_5": 5},
        {"minimum_ratio": 0.9, "score_0_5": 4},
        {"minimum_ratio": 0.75, "score_0_5": 3},
        {"minimum_ratio": 0.5, "score_0_5": 2},
        {"minimum_ratio": 1e-09, "score_0_5": 1},
        {"minimum_ratio": 0.0, "score_0_5": 0},
    ]


def _score_from_ratio(ratio: float, bands: list[dict[str, Any]]) -> float:
    """与冻结引擎 ``_score_from_ratio`` 同口径，避免两处算出不同分数。"""
    bounded = min(1.0, max(0.0, ratio))
    ordered = sorted(bands, key=lambda item: float(item["minimum_ratio"]), reverse=True)
    for band in ordered:
        if bounded + 1e-12 >= float(band["minimum_ratio"]):
            return float(band["score_0_5"])
    return 0.0


class _StubBundle:
    """自检用的最小 bundle：只带适配器真正会读的三个属性。"""

    def __init__(self, task_id: str, gold_snapshot=None, gold_contract=None) -> None:
        self.task_id = task_id
        self.gold_snapshot = gold_snapshot or {}
        self.gold_contract = gold_contract or {}


def selftest() -> list[str]:
    """离线自检：事实主张的收窄口径（VFIX-01）与可比性闸（VFIX-02）是否还成立。"""

    problems: list[str] = []

    def claims(text: str) -> list[str]:
        return [str(record["claim"]) for record in _claim_records(text)]

    # ① 标识／元数据不进事实分母。
    if "12345" in claims("详见 https://data.example.com/report/12345"):
        problems.append("URL 里的编号被当成事实主张核了")
    if "001" in claims("证据 E-001：营业收入 1234 亿元"):
        problems.append("证据编号 E-001 被当成事实主张核了")
    if "123" in claims("参见图 123 的近期走势") or "456" in claims("附件 456 列示了明细"):
        problems.append("序号（图 123／附件 456）被当成事实主张核了")
    if "123" in claims("营收同比增速[123]领先行业"):
        problems.append("脚注 [123] 被当成事实主张核了")
    if "1234" in claims("版本 1234 的计算口径"):
        problems.append("版本号被当成事实主张核了")
    if "12345" in claims("第 12345 号公告披露了事项"):
        problems.append("「…号」形式的编号被当成事实主张核了")
    # ② 完整日期串整体掩码，不拆成分量进分母。
    if {"2026", "09", "15"} & set(claims("截至 2026-09-15 收盘，股价 19.49 元")):
        problems.append("日期串被拆成独立主张进分母了")
    if claims("截至 2026-09-15 收盘"):
        problems.append("纯日期句不该产出事实主张")
    # ③ 真正的经营数值仍要核，且逐条带定位与结论。
    if "1234" not in claims("营业收入 1234 亿元，同比增长 12.3%"):
        problems.append("正常经营数值被误挡在事实分母之外")
    coverage = _claim_coverage(
        "恒生电子收盘 19.49 元，涨 0.62%", "恒生电子 2026-10-09 收盘价 19.49 元"
    )
    if coverage["claims"] != 2 or coverage["supported"] != 1:
        problems.append("主张覆盖率的分母／分子口径变了")
    unsupported = coverage["unsupported_records"]
    if not unsupported or unsupported[0]["verdict"] != "unsupported" or not unsupported[0]["context"]:
        problems.append("未核上的主张没有逐条带上结论与定位")
    supported = coverage["supported_records"]
    if not supported or supported[0]["verdict"] != "supported":
        problems.append("核上的主张没有逐条带上结论")
    # ④ 默认（auto）下另一个 Agent 的作答不是独立真值（VFIX-02 §3.3）。
    runlog = {"batch_as_of": "2026-10-09"}
    saved_default = _DYNAMIC_PREFERRED
    globals()["_DYNAMIC_PREFERRED"] = False
    try:
        dynamic = _comparability(
            _StubBundle("LEG-017"), runlog,
            {"source": "claude_dynamic_gold", "label": "Claude 动态 Gold"},
        )
    finally:
        globals()["_DYNAMIC_PREFERRED"] = saved_default
    if dynamic["status"] != "not_comparable" or dynamic["independent"]:
        problems.append("默认口径下动态 Gold（另一份作答）被当成了可比真值")
    for source in ("gold_override", "curated_assertions", "gold_evidence"):
        got = _comparability(_StubBundle("T"), runlog, {"source": source})
        if got["status"] != "comparable" or not got["independent"]:
            problems.append(f"独立来源 {source} 被判成了不可比")
    # ⑤ 时点不同期同样不可比，且要记清用的是哪个时点字段。
    stale = _comparability(
        _StubBundle("LEG-017"), runlog,
        {"source": "gold_override", "base_date": "2026-09-15"},
    )
    if stale["status"] != "not_comparable" or stale["same_period"]:
        problems.append("Gold 与本次运行不同期时没有被可比性闸拦下")
    if stale["run_as_of_field"] != "batch_as_of":
        problems.append("可比性判定没有记录时点来自哪个字段（run_as_of／batch_as_of 混用）")
    # ⑥ 静态题（Gold 来自题面）不该被时点闸误伤。
    static = _comparability(
        _StubBundle("LEG-054", gold_snapshot={"as_of": "2026-09-15"},
                    gold_contract={"gold_type": "static"}),
        runlog, {},
    )
    if static["status"] != "comparable":
        problems.append("静态题（题面取数）被可比性时点闸误伤了")
    # ⑦ 端到端：默认不出分、转待核；显式 ``--gold-source dynamic`` 才出分。
    saved_override, saved_dynamic, saved_preferred = (
        dict(_OVERRIDE), dict(_DYNAMIC), _DYNAMIC_PREFERRED
    )
    try:
        set_dynamic_gold({"SELFTEST-DYN": {
            "points": ["恒生电子（600570.SH）2026-10-09 收盘价 19.49 元"],
            "base_date": "2026-10-09", "gold_model": "claude"}}, prefer=True)
        preferred = evaluate(
            _StubBundle("SELFTEST-DYN"),
            {"batch_as_of": "2026-10-09",
             "final_output": {"reply": "恒生电子收盘价 19.49 元，上涨 0.62%"}},
        )
        set_dynamic_gold({"SELFTEST-DYN": {
            "points": ["恒生电子（600570.SH）2026-10-09 收盘价 19.49 元"],
            "base_date": "2026-10-09", "gold_model": "claude"}}, prefer=False)
        pending = evaluate(
            _StubBundle("SELFTEST-DYN"),
            {"batch_as_of": "2026-10-09",
             "final_output": {"reply": "恒生电子收盘价 19.49 元，上涨 0.62%"}},
        )
        set_dynamic_gold(None, prefer=False)
        set_override({"SELFTEST-FROZEN": {
            "points": ["恒生电子 2026-10-09 收盘价 19.49 元"],
            "base_date": "2026-10-09"}})
        scored = evaluate(
            _StubBundle("SELFTEST-FROZEN"),
            {"batch_as_of": "2026-10-09",
             "final_output": {"reply": "恒生电子收盘价 19.49 元，上涨 0.62%"}},
        )
    finally:
        _OVERRIDE.clear(); _OVERRIDE.update(saved_override)
        _DYNAMIC.clear(); _DYNAMIC.update(saved_dynamic)
        globals()["_DYNAMIC_PREFERRED"] = saved_preferred
    if (preferred.get("status") not in ("pass", "fail")
            or not isinstance(preferred.get("value"), (int, float))):
        problems.append("--gold-source dynamic 下动态 Gold 没有正常出分")
    if pending.get("status") != "unknown" or pending.get("value") is not None:
        problems.append("默认口径下动态 Gold（另一份作答）仍然给出了正确性分")
    if pending.get("root_cause_id") != "GOLD_DYNAMIC_NOT_AUTHORITATIVE":
        problems.append("不可比对照的根因 id 不是 GOLD_DYNAMIC_NOT_AUTHORITATIVE")
    if not (pending.get("decision") or {}).get("requires_human"):
        problems.append("不可比对照没有标记为需要人工复核")
    if not isinstance(scored.get("value"), (int, float)) or scored.get("status") not in ("pass", "fail"):
        problems.append("独立来源（gold_override）的可比对照没能正常出分")
    if not isinstance(scored.get("decision"), dict):
        problems.append("可比对照没有带上统一判定记录（decision）")
    return problems
