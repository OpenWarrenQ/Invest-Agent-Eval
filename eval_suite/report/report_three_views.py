"""Self-contained HTML report for the P0 / P1 / P2 scoring views."""
from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any, Iterable

from eval_suite.core import config
from eval_suite.report.three_views import VIEWS, VIEW_INFO


CSS = r"""
:root{--ink:#18212b;--muted:#657284;--line:#dce4ec;--paper:#fff;--navy:#12243a;--blue:#2463eb;--cyan:#16a3b8;--green:#14866d;--amber:#b7791f;--red:#c0392b;--violet:#7557c8;--shadow:0 14px 36px rgba(18,36,58,.09)}
*{box-sizing:border-box}html{scroll-behavior:smooth}
body{margin:0;color:var(--ink);background:#edf3f8;font-family:"Microsoft YaHei","PingFang SC","Noto Sans SC",Arial,sans-serif;line-height:1.65}
a{color:var(--blue);text-decoration:none}a:hover{text-decoration:underline}
.app{display:flex;min-height:100vh}
.sidebar{width:244px;flex:0 0 244px;background:linear-gradient(180deg,#12243a,#1d3b5c);color:#e8f1fb;padding:28px 18px;position:sticky;top:0;height:100vh;overflow:auto}
.brand{font-size:13px;letter-spacing:.16em;color:#8fd3e8;font-weight:700}.sidebar h2{font-size:19px;line-height:1.35;margin:10px 0 24px;color:#fff}
.sidebar nav a{display:block;color:#b9cbe0;padding:7px 10px;border-radius:8px;font-size:13px;margin:2px 0}.sidebar nav a:hover{background:rgba(255,255,255,.09);color:#fff;text-decoration:none}
.side-note{font-size:11px;color:#9db4cb;border-top:1px solid rgba(255,255,255,.16);margin-top:24px;padding-top:14px}
main{flex:1;min-width:0;padding:40px 46px 70px;max-width:1540px;margin:0 auto}
.hero{background:linear-gradient(116deg,#12243a 0%,#1d4268 58%,#1f7183 100%);color:#fff;border-radius:22px;padding:38px 42px;box-shadow:var(--shadow);position:relative;overflow:hidden}
.hero::after{content:"";position:absolute;width:360px;height:360px;border:1px solid rgba(255,255,255,.18);border-radius:50%;right:-130px;top:-150px}
.eyebrow{font-size:12px;letter-spacing:.14em;color:#83d9e9;font-weight:700;text-transform:uppercase}.hero h1{font-size:36px;line-height:1.25;margin:10px 0 13px;letter-spacing:-.02em}.hero p{max-width:960px;color:#d7e7f4;font-size:15px;margin:0}
.meta{display:flex;gap:10px;flex-wrap:wrap;margin-top:23px}.chip{font-size:12px;border:1px solid rgba(255,255,255,.22);background:rgba(255,255,255,.09);padding:5px 10px;border-radius:999px;color:#e6f2fb}
.notice{margin-top:22px;background:#fff8e8;border:1px solid #f1d39b;border-left:5px solid var(--amber);color:#65430a;padding:14px 17px;border-radius:10px;font-size:13px}.notice strong{color:#3d2800}
.section{margin-top:34px}.section h2{font-size:24px;letter-spacing:-.01em;margin:0 0 6px}.section .lead{color:var(--muted);font-size:14px;margin:0 0 18px}.section h3{font-size:17px;margin:24px 0 10px}
.grid{display:grid;gap:15px}.grid-4{grid-template-columns:repeat(4,minmax(0,1fr))}.grid-3{grid-template-columns:repeat(3,minmax(0,1fr))}.grid-2{grid-template-columns:repeat(2,minmax(0,1fr))}
.card{background:var(--paper);border:1px solid var(--line);border-radius:14px;padding:18px;box-shadow:0 5px 18px rgba(18,36,58,.04)}
.kpi .label{font-size:12px;color:var(--muted);font-weight:700;letter-spacing:.04em}.kpi .value{font-size:30px;font-weight:800;line-height:1.2;margin:6px 0 2px;letter-spacing:-.03em}.kpi .sub{font-size:12px;color:var(--muted)}
.kpi.blue .value{color:var(--blue)}.kpi.green .value{color:var(--green)}.kpi.red .value{color:var(--red)}.kpi.violet .value{color:var(--violet)}.mini{font-size:12px;color:var(--muted)}
.rank{display:inline-flex;align-items:center;justify-content:center;min-width:28px;height:28px;border-radius:50%;font-size:12px;font-weight:800;background:#e6eefc;color:#1b4ea8}.rank.r1{background:#fff0bf;color:#8a5b00}.rank.r2{background:#e7edf3;color:#3d5770}.rank.r3{background:#fae4d8;color:#8d3f22}
.table-wrap{overflow:auto;border:1px solid var(--line);border-radius:12px;background:#fff}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{padding:10px 11px;border-bottom:1px solid #edf1f5;vertical-align:top;text-align:left}th{background:#f2f6fa;color:#43546a;font-size:11px;letter-spacing:.04em;text-transform:uppercase;font-weight:800;position:sticky;top:0;z-index:1}
tr:last-child td{border-bottom:0}
/* 表头跟随同列内容的对齐：数值列右对齐、标签列左对齐。类名不是手写的，
   由 align_table_headers() 在成稿后按「表体首行同类名」补齐（见该函数）。 */
th.num{text-align:right}th.left{text-align:left}th.center{text-align:center}tbody tr:hover{background:#f8fbff}.num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}.muted{color:var(--muted)}.small{font-size:12px}.nowrap{white-space:nowrap}
.seq{margin-left:6px;padding:0 4px;border-radius:3px;background:#eef3f9;color:#657284;font-size:10px;font-weight:700;vertical-align:middle}
.pill{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;white-space:nowrap}.pill.green{background:#e2f4ef;color:#0d6d59}.pill.amber{background:#fff0cf;color:#8a5b00}.pill.red{background:#fde7e4;color:#a52d22}.pill.blue{background:#e7efff;color:#2450a6}.pill.grey{background:#edf1f5;color:#536277}.pill.violet{background:#eee9ff;color:#5b43a5}
.bar{height:8px;background:#edf2f7;border-radius:999px;overflow:hidden;min-width:96px;margin-top:7px}.bar span{display:block;height:100%;border-radius:999px;background:linear-gradient(90deg,#2463eb,#16a3b8)}.bar.green span{background:linear-gradient(90deg,#14866d,#53c5a1)}.bar.amber span{background:linear-gradient(90deg,#b7791f,#e6b84b)}.bar.red span{background:linear-gradient(90deg,#c0392b,#e47b6e)}
.view-tabs{display:flex;gap:8px;flex-wrap:wrap;margin:16px 0 18px}.view-tab{border:1px solid #cfdbea;background:#fff;color:#40566d;padding:9px 15px;border-radius:10px;font-size:13px;font-weight:700;cursor:pointer}.view-tab.active{background:var(--navy);color:#fff;border-color:var(--navy)}.view-panel{display:none}.view-panel.active{display:block}
.view-head{background:#fff;border:1px solid var(--line);border-radius:14px;padding:20px 22px;margin-bottom:16px}.view-head h3{font-size:21px;margin:0 0 5px}.view-head p{margin:0;color:var(--muted);font-size:13px}.formula{margin-top:12px;background:#f4f7fb;border:1px dashed #cbd9e8;border-radius:9px;padding:10px 12px;color:#31516e;font-family:Consolas,"SFMono-Regular",monospace;font-size:12px}
.callout{background:#f1f7ff;border:1px solid #cbdffb;border-left:5px solid var(--blue);padding:13px 16px;border-radius:10px;color:#264b78;font-size:13px;margin:15px 0}.callout.warn{background:#fff8e8;border-color:#f1d39b;border-left-color:var(--amber);color:#65430a}.callout.green{background:#effaf6;border-color:#b9e4d5;border-left-color:var(--green);color:#0c5a49}
.task-table td{font-size:12px}.task-table th{font-size:10px}.task-score{font-weight:800;font-variant-numeric:tabular-nums}.task-score.cap{color:var(--red)}
.source-list{display:grid;grid-template-columns:150px 1fr;gap:7px 12px;font-size:12px;color:#43546a}.source-list dt{font-weight:700;color:#25394f}.source-list dd{margin:0;word-break:break-all}
details{border:1px solid var(--line);border-radius:11px;background:#fff;padding:12px 14px;margin-top:11px}summary{cursor:pointer;font-weight:700;color:#2b4562}.footer{color:var(--muted);font-size:11px;margin-top:32px}
@media(max-width:1100px){.grid-4{grid-template-columns:repeat(2,1fr)}.grid-3{grid-template-columns:1fr}.sidebar{display:none}main{padding:22px 18px 50px}.hero{padding:28px 24px}.hero h1{font-size:28px}}
@media print{.sidebar,.view-tabs{display:none}body{background:#fff}main{padding:0}.view-panel{display:block!important;page-break-inside:avoid}.card,.hero,.view-head{box-shadow:none}.hero{background:#12243a!important;-webkit-print-color-adjust:exact;print-color-adjust:exact}}
"""


JS = r"""
document.querySelectorAll('.view-tab').forEach(function(btn){btn.addEventListener('click',function(){var view=btn.getAttribute('data-view');document.querySelectorAll('.view-tab').forEach(function(x){x.classList.toggle('active',x===btn);});document.querySelectorAll('.view-panel').forEach(function(x){x.classList.toggle('active',x.getAttribute('data-view')===view);});});});
document.querySelectorAll('a[href^="#"]').forEach(function(link){link.addEventListener('click',function(ev){var el=document.querySelector(link.getAttribute('href'));if(el){ev.preventDefault();el.scrollIntoView({behavior:'smooth',block:'start'});}});});
"""


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _n(value: Any, digits: int = 2) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return _e(value)


def _pct(value: Any) -> str:
    if value is None:
        return "—"
    try:
        return f"{float(value) * 100:.1f}%"
    except (TypeError, ValueError):
        return _e(value)


def _rank(rank: Any) -> str:
    if rank is None:
        return '<span class="muted">—</span>'
    cls = f"r{int(rank)}" if int(rank) in (1, 2, 3) else ""
    return f'<span class="rank {cls}">{int(rank)}</span>'


def _bar(value: Any, cls: str = "") -> str:
    try:
        width = max(0.0, min(100.0, float(value)))
    except (TypeError, ValueError):
        width = 0.0
    return f'<div class="bar {cls}"><span style="width:{width:.1f}%"></span></div>'


def _level_pill(level: str) -> str:
    if level == "P0":
        return '<span class="pill red">P0 · 归零</span>'
    if level == "P1":
        return '<span class="pill amber">P1 · 封顶</span>'
    return '<span class="pill grey">无</span>'


def _decision_pill(decision: str) -> str:
    return {"confirmed": '<span class="pill red">确认</span>', "rejected": '<span class="pill green">驳回</span>', "insufficient_evidence": '<span class="pill amber">证据不足</span>', "pending": '<span class="pill grey">待裁决</span>'}.get(decision, f'<span class="pill grey">{_e(decision)}</span>')


def _dimension_name(dimension: str) -> str:
    return config.DIMENSION_CN.get(dimension, dimension)


def _view_rows(model: dict[str, Any], view: str) -> list[dict[str, Any]]:
    return list(model["views"][view]["rows"])


def _row_for(model: dict[str, Any], view: str, harness: str) -> dict[str, Any] | None:
    return next((r for r in _view_rows(model, view) if r["harness"] == harness), None)


def _platform_order(model: dict[str, Any]) -> list[str]:
    """本批**实际参评**的平台。子集跑批（``--agents``）时不能按全部启用平台渲染。"""
    names = [str(name) for name in (model.get("harnesses") or []) if name]
    if not names:
        names = [str(row.get("harness") or "") for row in _view_rows(model, "P1")]
    return [name for name in names if name] or list(config.HARNESSES)


def _counts(rows: Iterable[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        value = str(row.get(key) or "未标注")
        out[value] = out.get(value, 0) + 1
    return out


def _tag_counts(values: Iterable[str]) -> str:
    counts = _counts([{"value": v} for v in values], "value")
    return "、".join(f"{k} {v}" for k, v in sorted(counts.items())) or "—"


def _score_cell(row: dict[str, Any] | None, *, show_raw: bool = False) -> str:
    if row is None:
        return '<span class="muted">—</span>'
    level = row["hardgate"]["level"]
    cls = " cap" if level in {"P0", "P1"} else ""
    text = f'<span class="task-score{cls}">{_n(row["score"], 2)}</span>'
    if show_raw and level in {"P0", "P1"} and row.get("raw") is not None:
        text += f'<div class="small muted">raw {_n(row["raw"], 2)}</div>'
    if level != "无":
        text += f'<div>{_level_pill(level)}</div>'
    return text


def _hero(model: dict[str, Any]) -> str:
    p1 = _view_rows(model, "P1")
    best = p1[0] if p1 else None
    common = len(model.get("common_tasks") or [])
    planned = model.get("planned_tasks") or 0
    platforms = len(_platform_order(model))
    same_count = len(model.get("p0p1_same_score_tasks") or [])
    if planned and same_count == planned:
        reason = "P1/P2 与 P0 的题集不同，三列分数不可逐位相减。"
    else:
        reason = (f"P0 覆盖全部 {planned} 题，P1/P2 只统计四平台共同可评的 {common} 题；"
                  f"共同题上 P0 与 P1 有 {same_count} 题逐题同分，差别只来自题集范围。")
    exclusion = model.get("exclusion") or {}
    excluded_tasks = list(exclusion.get("任务") or [])
    exclusion_chip = (f'<span class="chip">本版剔除：{len(excluded_tasks)} 道题</span>'
                      if excluded_tasks else "")
    exclusion_note = (
        f'<div class="notice"><strong>本版剔除：</strong>已剔除 {len(excluded_tasks)} 道题'
        f'（{_e("、".join(excluded_tasks))}），本页排名与逐题明细只覆盖剩下的 '
        f'{exclusion.get("本版任务数")} 道题；批次本身仍是 {exclusion.get("批次任务数")} 题，'
        f'两套分母不同源，不要互相加减。</div>'
        if excluded_tasks else ""
    )
    return f"""
    <section class="hero" id="top">
      <div class="eyebrow">ARCH ROUND 1 · {planned} TASKS · MANUAL CORRECTED</div>
      <h1>三个视角下的 Agent Harness 评测报告</h1>
      <p>本报告只输出三个结果视角：P0、P1、P2。两份人工校正 Excel 是输入数据，不是两个结果视角；raw、HardGate 后、TFP 只是同一视角内部的计分链路，也不是额外视角。P0 看平台自身全部可评维度，P1 看各平台同题共同维度，P2 在共同维度上排除执行效率。本报告不重跑 Judge，不覆盖原始 <code>eval_results.json</code>。</p>
      <div class="meta">
        <span class="chip">批次：{_e(model.get('batch_id') or '—')}</span>
        <span class="chip">评测平台：{platforms} 个（{_e('、'.join(_platform_order(model)))}）</span>
        <span class="chip">结果视角：3 个（P0/P1/P2）</span>
        <span class="chip">计划题数：{planned}</span>{exclusion_chip}
        <span class="chip">共同可评：{common}/{planned}</span>
        <span class="chip">P0/P1 同分题：{same_count}/{planned}</span>
        <span class="chip">生成：{_e(model.get('generated_at') or '')}</span>
      </div>
      <div class="notice"><strong>先看结论：</strong>{_e(best['harness'] if best else '—')} 在本批 P1（各平台同题共同维度）上排第一（最终分 {_n(best['final'] if best else None)}）。{reason}P2 在同一个交集上去掉执行效率，差值即效率维度本身的影响。</div>
      {exclusion_note}
    </section>
    """

def _kpis(model: dict[str, Any]) -> str:
    """一页看懂。

    **平台数不写死**：卡片按 P1 名次逐张生成，有几家出几张，名字取实际平台名。
    早先这里硬编码三张卡，平台集一变（例如加入 ``OpenClaw-Codex`` 这一家）就会
    把名次与平台名错配——报告里最显眼的那一排数字一旦张冠李戴，
    比缺一张卡难查得多。
    """
    p1 = _view_rows(model, "P1")
    hardgates = model.get("hardgates") or []
    confirmed = [h for h in hardgates if h["decision"] == "confirmed" and h["source"] == "P1"]

    accents = ["blue", "green", "red", "violet"]
    cards = []
    for index, row in enumerate(p1):
        gap = (row.get("raw_mean") or 0) - (row.get("final") or 0)
        cards.append(
            f'<div class="card kpi {accents[index % len(accents)]}">'
            f'<div class="label">P1 第 {index + 1} 名 · {_e(row["harness"])}</div>'
            f'<div class="value">{_n(row.get("final"))}</div>'
            f'<div class="sub">原始 {_n(row.get("raw_mean"))} · HardGate 后 '
            f'{_n(row.get("hardgate_mean"))} · 到最终损失 {_n(gap)}</div></div>'
        )
    cards.append(
        f'<div class="card kpi violet"><div class="label">人工裁决 · P1 来源</div>'
        f'<div class="value">{len(confirmed)}</div>'
        f'<div class="sub">确认 HardGate {len(confirmed)} 条；全部候选已关闭</div></div>'
    )

    gap_sentences = []
    for row in p1:
        gap = (row.get("raw_mean") or 0) - (row.get("final") or 0)
        gap_sentences.append(
            f'{_e(row["harness"])} 原始均分 {_n(row.get("raw_mean"))}，从原始到最终损失 '
            f'{_n(gap)}（HardGate 封顶 + 过程扣分；TFP 披露扣分 {_n(row.get("tfp_deduction"))}，不参与最终分）'
        )
    return f"""
    <section class="section" id="summary">
      <h2>一页看懂</h2>
      <p class="lead">最终分 = 封顶(max(0, 原始维度加权分 − 过程扣分))，与人工定稿工作簿 <code>03</code> 的 <code>正式最终分</code> 同式，因此 HTML 上的平台分与 Excel 逐位一致。TFP（λ={_n(model['tfp']['lambda'], 0)}，Dmax={_n(model['tfp']['cap'], 0)}）只作披露，不从最终分里减第二次。</p>
      <div class="grid grid-4">{''.join(cards)}</div>
      <div class="grid grid-3" style="margin-top:15px">
        <div class="card"><div class="label">共同样本</div><div class="value" style="font-size:26px">{len(model.get('common_tasks') or [])}/{model.get('planned_tasks')}</div><div class="mini">P1/P2 共用同一共同可评题目集合</div></div>
        <div class="card"><div class="label">共同维度</div><div class="value" style="font-size:26px">{min(model.get('common_size_distribution', {}) or [0])}–{max(model.get('common_size_distribution', {}) or [0])} 维</div><div class="mini">{_e('；'.join(f'{k} 维 {v} 题' for k, v in sorted(model.get('common_size_distribution', {}).items())))}</div></div>
        <div class="card"><div class="label">人工修订分歧</div><div class="value" style="font-size:26px">{model['manual_audit']['dimension_conflicts']} / {model['manual_audit']['gate_conflict_count']}</div><div class="mini">维度目标分歧 / HardGate 候选分歧；详见审计附录</div></div>
      </div>
      <div class="callout green"><b>差距拆解：</b>{_e('；'.join(gap_sentences))}。所以名次不仅来自“答得高”，也来自“没有被 HardGate 归零/封顶、也没有过程扣分”。</div>
    </section>
    """

def _scoreboard(model: dict[str, Any]) -> str:
    rows = []
    for harness in _platform_order(model):
        cells = [f"<td><strong>{_e(harness)}</strong><div class=\"small muted\">{_e(model.get('models', {}).get(harness, '模型未标注'))}</div></td>"]
        for view in VIEWS:
            row = _row_for(model, view, harness)
            score = _n(row['final'] if row else None)
            rank = _rank(row['rank'] if row else None)
            cells.append(f"<td class=\"num\"><strong class=\"task-score\">{score}</strong> {rank}{_bar(row['final'] if row else None, 'amber' if view == 'P2' else '')}</td>")
        rows.append("<tr>" + "".join(cells) + "</tr>")
    headers = "".join(f"<th>{_e(VIEW_INFO[view]['title'])}</th>" for view in VIEWS)
    return f"""
    <section class="section" id="scoreboard">
      <h2>最终结果：三个视角</h2>
      <p class="lead">本表就是最终结果，只有 P0 / P1 / P2 三列，每格一个最终分。两份 Excel 是输入数据，不是结果视角；原始分、HardGate 后分数和 TFP 扣分放在后面的“计分过程”里，不构成额外结果。</p>
      <div class="table-wrap"><table>
        <thead><tr><th>平台</th>{headers}</tr></thead>
        <tbody>{''.join(rows)}</tbody>
      </table></div>
      <div class="callout small"><b>读法：</b>P0 是平台自身可评维度下的结果；P1 是各平台同题共同维度下的结果；P2 是在共同维度上去掉执行效率后的结果。三列之外没有第四套结果。</div>
    </section>
    """


def _matrix(model: dict[str, Any]) -> str:
    rows = []
    for view in VIEWS:
        for row in _view_rows(model, view):
            rows.append(f"""
            <tr>
              <td><span class="pill blue">{_e(row['view'])}</span></td>
              <td><strong>{_e(row['harness'])}</strong></td>
              <td class="num">{_n(row['raw_mean'])}</td>
              <td class="num">{_n(row['hardgate_mean'])}</td>
              <td class="num">{row['tfp_failures']} 次<div class="small muted">D={_n(row['tfp_deduction'])}</div></td>
              <td class="num"><strong>{_n(row['final'])}</strong></td>
              <td class="num">{_rank(row['rank'])}</td>
              <td class="num">{row['tasks']}/{row['planned_tasks']}<div class="small muted">覆盖 {_pct(row['coverage'])}</div></td>
              <td class="num">{_n(row['average_dimensions'], 2)}</td>
            </tr>
            """)
    return f"""
    <section class="section" id="matrix">
      <h2>计分过程：同一视角内部的拆解</h2>
      <p class="lead">这里展示原始均分如何经过「扣过程分 → HardGate 封顶」得到最终分；TFP 只作披露，不参与最终分。它仍然只属于 P0 / P1 / P2 三个视角，不是另外三套结果。</p>
      <div class="table-wrap"><table><thead><tr><th>视角</th><th>平台</th><th>原始均分</th><th>HardGate 后</th><th>TFP</th><th>最终分</th><th>排名</th><th>题数 / 覆盖</th><th>平均维度</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
    </section>
    """


def _view_panel(model: dict[str, Any], view: str) -> str:
    info = VIEW_INFO[view]
    rows = _view_rows(model, view)
    cards = []
    for row in rows:
        cards.append(f"""
        <div class="card"><div class="label">{_e(row['harness'])} · {_rank(row['rank'])}</div>
          <div class="value" style="font-size:26px">{_n(row['final'])}</div>
          <div class="mini">raw {_n(row['raw_mean'])} · HardGate {_n(row['hardgate_mean'])} · {row['tasks']} 题</div>
          {_bar(row['final'], 'green' if row['harness']=='Codex' else '')}
        </div>
        """)
    platform_rows = []
    for row in rows:
        platform_rows.append(f"""
        <tr><td><strong>{_e(row['harness'])}</strong></td><td class="num">{_n(row['raw_mean'])}</td>
        <td class="num">{_n(row['hardgate_mean'])}</td><td class="num">{row['tfp_failures']} / D {_n(row['tfp_deduction'])}</td>
        <td class="num"><strong>{_n(row['final'])}</strong></td><td class="num">{row['tasks']}/{row['planned_tasks']}</td>
        <td class="num">{_n(row['average_dimensions'], 2)}</td><td class="num">{_rank(row['rank'])}</td></tr>
        """)
    # 表头必须与数据列同源：早先这里把几个平台名写死在
    # ``<th>`` 里，而数据行按 ``_platform_order(model)`` 逐家生成。平台集一变
    # （子集跑批 ``--agents``、或加入第四家）表头就少一列、名字还会张冠李戴，
    # 列数与行数对不上，整张表跟着错位。
    order = _platform_order(model)
    platform_headers = "".join(f"<th>{_e(harness)}</th>" for harness in order)
    task_rows = []
    for task in model["views"][view]["tasks"]:
        seq_html = f"<span class=\"seq\">{_e(task['seq'])}</span>" if task.get("seq") else ""
        cells = [f"<td><strong>{_e(task['task_id'])}</strong>{seq_html}</td>",
                 f"<td class=\"num\">{task['common_dimension_count']}</td>"]
        for harness in order:
            cells.append(f"<td class=\"num\">{_score_cell(task['platforms'].get(harness), show_raw=True)}</td>")
        levels = [
            f"{harness}:{task['platforms'][harness]['hardgate']['level']}"
            for harness in order
            if harness in task["platforms"] and task["platforms"][harness]["hardgate"]["level"] != "无"
        ]
        levels_html = "<br>".join(_e(x) for x in levels) or '<span class="muted">—</span>'
        cells.append(f"<td>{levels_html}</td>")
        task_rows.append("<tr>" + "".join(cells) + "</tr>")
    return f"""
    <div class="view-panel{' active' if view == 'P1' else ''}" data-view="{_e(view)}">
      <div class="view-head">
        <h3>{_e(info['title'])}</h3>
        <p>{_e(info['definition'])}</p>
        <div class="formula">{_e(info['formula'])}</div>
        <div class="small muted" style="margin-top:9px">评分与 HardGate 来源：{_e(info['source'])}；本视角可评 {rows[0]['tasks'] if rows else 0}/{model['planned_tasks']} 题。</div>
      </div>
      <div class="grid grid-3">{''.join(cards)}</div>
      <div class="table-wrap" style="margin-top:15px"><table>
        <thead><tr><th>平台</th><th>原始均分</th><th>HardGate 后</th><th>TFP（披露）</th><th>最终分</th><th>题数</th><th>平均维度</th><th>排名</th></tr></thead>
        <tbody>{''.join(platform_rows)}</tbody>
      </table></div>
      <h3>逐题明细</h3>
      <div class="callout small">表格中的分数是逐题 HardGate 后的分数；红色标记表示该题被 P0 归零或 P1 封顶。<b>共同维度数</b>是该题各平台交集的大小，不是所有九维。P0 的最终分不使用该交集，列在这里只作对照。</div>
      <div class="table-wrap"><table class="task-table">
        <thead><tr><th>题目 / 题号</th><th>共同维度</th>{platform_headers}<th>HardGate</th></tr></thead>
        <tbody>{''.join(task_rows)}</tbody>
      </table></div>
    </div>
    """


def _views_tabs(model: dict[str, Any]) -> str:
    return f"""
    <section class="section" id="views">
      <h2>三视角明细</h2>
      <p class="lead">这里只有 P0 / P1 / P2 三个视角。P0 覆盖完整题集、取各平台自身全部可评维度；P1/P2 只覆盖四平台共同可评题集，P2 在 P1 的共同维度上去掉执行效率，与 P1 的差值就是效率维度的影响。</p>
      <div class="view-tabs">
        <button class="view-tab" data-view="P0">P0 · 自身全视角</button>
        <button class="view-tab active" data-view="P1">P1 · 共同综合</button>
        <button class="view-tab" data-view="P2">P2 · 共同非效率</button>
      </div>
      {''.join(_view_panel(model, view) for view in VIEWS)}
    </section>
    """


def _p0p1_section(model: dict[str, Any]) -> str:
    dist = model.get("common_size_distribution") or {}
    dist_text = "；".join(f"{k} 维：{v} 题" for k, v in sorted(dist.items())) or "—"
    planned = int(model.get("planned_tasks") or 0)
    common = len(model.get("common_tasks") or [])
    same_tasks = len(model.get("p0p1_same_score_tasks") or [])
    cards = [
        ("P0 覆盖题数", f"{planned}", "各平台自身全部可评维度"),
        ("P1 / P2 共同题数", f"{common}", f"四平台同题均可评，占 {common}/{planned}"),
        ("P0 / P1 同分题", f"{same_tasks}/{common}", "共同题上同一份定稿分的逐题对照"),
    ]
    card_html = "".join(
        f'<div class="card"><div class="label">{label}</div>'
        f'<div class="value" style="font-size:26px">{value}</div>'
        f'<div class="mini">{note}</div></div>'
        for label, value, note in cards
    )
    return f"""
    <section class="section" id="p0p1">
      <h2>P0 与 P1 / P2 的口径差异</h2>
      <p class="lead">P0 统计完整 {planned} 题，用各平台自身全部可评维度；P1 / P2 只统计四平台同题都能评的 {common} 题，P1 取各平台交集维度，P2 在交集上去掉执行效率。三列题的题目范围不同，分数不能逐位相减。</p>
      <div class="grid grid-3">{card_html}</div>
      <div class="callout small">共同题上的共同维度分布：{_e(dist_text)}。P0 的分数不依赖这份交集，列出只作对照；P1/P2 的名次只在共同 {common} 题上成立。</div>
    </section>
    """


def _hardgate_section(model: dict[str, Any]) -> str:
    rows = model.get("hardgates") or []
    p1 = [r for r in rows if r["source"] == "P1"]
    p2 = [r for r in rows if r["source"] == "P2"]
    count1 = _counts(p1, "decision")
    count2 = _counts(p2, "decision")
    notable = [r for r in rows if r["decision"] == "confirmed" and r["source"] == "P1"][:10]
    notable_rows = []
    for r in notable:
        notable_rows.append(f"""<tr><td><strong>{_e(r['harness'])}</strong><div class="small muted">{_e(r['task_id'])}</div></td>
          <td>{_e(r['source_label'])}<div class="small muted">作用于 {_e(r['applies_to'])}</div></td>
          <td>{_e(r['label'])}<div class="small muted">{_e(r['rule_id'])}</div></td>
          <td>{_level_pill(r['level'])}</td><td>{_decision_pill(r['decision'])}</td>
          <td class="num">{_n(r['before'])}</td><td class="num">{_n(r['after'])}</td>
          <td>{_e(r.get('reviewer')) or '—'}<div class="small muted">{_e((r.get('note') or '')[:80])}</div></td></tr>""")
    other = [r for r in rows if r not in notable]
    p0_examples = [r for r in rows if r["decision"] == "confirmed" and r["level"] == "P0"]
    if p0_examples:
        _first = p0_examples[0]
        example_html = (
            '<div class="callout">一个直观例子：'
            f'{_e(_first["harness"])} 的 <code>{_e(_first["task_id"])}</code> 在 '
            f'{_e(_first["source_label"])} 被确认 P0，逐题分从 '
            f'{_n(_first.get("before"))} 归零；同一候选若在另一份表里被驳回，'
            '就会在 P1/P2 之间造成远大于「去掉效率」的差异。</div>'
        )
    else:
        example_html = (
            '<div class="callout">本批没有确认 P0 的候选；P1/P2 的差异只来自'
            '「去掉执行效率」与两表裁决口径。</div>'
        )
    all_rows = []
    for r in other:
        all_rows.append(f"<tr><td>{_e(r['run_id'])}</td><td>{_e(r['source_label'])}</td><td>{_e(r['label'])}</td><td>{_level_pill(r['level'])}</td><td>{_decision_pill(r['decision'])}</td><td>{_e(r.get('reviewer'))}</td><td>{_e((r.get('note') or '')[:100])}</td></tr>")
    return f"""
    <section class="section" id="hardgate">
      <h2>HardGate：为什么原始分和最终分会拉开</h2>
      <p class="lead">HardGate 是独立于加权维度的运行级处置：人工确认 P0 的运行该题归零，确认 P1 的运行该题封顶 {_n(config.HARDGATE_CAP_P1, 0)}。驳回或证据不足不额外处罚。候选在报告里全部保留，便于审计。</p>
      <div class="grid grid-3">
        <div class="card"><div class="label">审阅一工作簿 · {len(p1)} 条</div><div class="value" style="font-size:24px">{count1.get('confirmed', 0)} 确认</div><div class="mini">P0 {sum(1 for r in p1 if r['decision']=='confirmed' and r['level']=='P0')} · P1 {sum(1 for r in p1 if r['decision']=='confirmed' and r['level']=='P1')} · 驳回 {count1.get('rejected',0)} · 证据不足 {count1.get('insufficient_evidence',0)}</div></div>
        <div class="card"><div class="label">审阅二工作簿 · {len(p2)} 条</div><div class="value" style="font-size:24px">{count2.get('confirmed', 0)} 确认</div><div class="mini">P1 {sum(1 for r in p2 if r['decision']=='confirmed' and r['level']=='P1')} · 驳回 {count2.get('rejected',0)} · 证据不足 {count2.get('insufficient_evidence',0)}</div></div>
        <div class="card"><div class="label">两表候选级分歧</div><div class="value" style="font-size:24px">{model['manual_audit']['gate_conflict_count']}</div><div class="mini">同一候选被两位审核人给出不同最终处置</div></div>
      </div>
      {example_html}
      <h3>已确认的关键裁决</h3>
      <div class="table-wrap"><table><thead><tr><th>平台 / 题目</th><th>来源</th><th>规则</th><th>等级</th><th>决定</th><th>封顶前</th><th>封顶后</th><th>审核人 / 备注</th></tr></thead><tbody>{''.join(notable_rows) or '<tr><td colspan="8" class="muted">无</td></tr>'}</tbody></table></div>
      <details><summary>展开其余 HardGate 候选（{len(other)} 条）</summary><div class="table-wrap" style="margin-top:10px"><table><thead><tr><th>运行</th><th>来源</th><th>规则</th><th>等级</th><th>决定</th><th>审核人</th><th>备注</th></tr></thead><tbody>{''.join(all_rows)}</tbody></table></div></details>
    </section>
    """


_TFP_OUTCOME_CN = {
    "completed": "首发/同次重试即完成",
    "normal_recollection": "补采成功",
    "env_failure": "环境或服务故障",
    "user_interrupt": "被主动中断",
    "agent_failure": "平台自身失败",
    "unknown": "原因不明（待人工裁决）",
    "exhausted_zero": "跑满重试上限，已按 0 分收口",
}


def _tfp_section(model: dict[str, Any]) -> str:
    tfp = model["tfp"]
    planned = int(tfp.get("planned_tasks") or 0)
    summary_rows = []
    for harness in _platform_order(model):
        if harness not in tfp["by_harness"]:
            continue
        row = tfp["by_harness"][harness]
        summary_rows.append(f"<tr><td><strong>{_e(harness)}</strong></td><td class=\"num\">{row['failures']}</td><td class=\"num\">{_n(row['rate'], 4)}</td><td class=\"num\">{_n(row['deduction'])}</td></tr>")
    counted_rows = []
    excluded_rows = []
    for row in tfp["all_rows"]:
        if row["counted"]:
            counted_rows.append(f"<tr><td>{_e(row['run_id'])}</td><td>{_e(row['harness'])}</td><td>{_e(row['task_id'])}</td><td><span class=\"pill red\">{_e(row['status'] or '未标注')}</span></td><td>{_e(_TFP_OUTCOME_CN.get(row['outcome'], row['outcome']))}</td><td>{_e(row['evidence'])}</td></tr>")
        elif row["outcome"] != "unknown":
            excluded_rows.append(f"<tr><td>{_e(row['run_id'])}</td><td>{_e(row['harness'])}</td><td>{_e(row['task_id'])}</td><td>{_e(row['status'] or '未标注')}</td><td>{_e(_TFP_OUTCOME_CN.get(row['outcome'], row['outcome']))}</td><td>{_e(row['reason'])}</td></tr>")
    outcome_text = "、".join(
        f"{_TFP_OUTCOME_CN.get(k, k)} {v} 条"
        for k, v in sorted(tfp.get("outcome_counts", {}).items()) if k
    )
    undetermined_rows = []
    for item in tfp.get("undetermined", []):
        undetermined_rows.append(f"<tr><td>{_e(item['run_id'])}</td><td>{_e(item['harness'])}</td><td>{_e(item['task_id'])}</td><td>{_e(item['status'] or '未标注')}</td><td>{_e(item.get('reason') or '')}</td></tr>")
    excluded_note = ""
    if excluded_rows:
        excluded_note = ("<details><summary>未计入失败、但留下归因依据的运行（"
                         f"{len(excluded_rows)} 条）</summary>"
                         "<div class=\"table-wrap\" style=\"margin-top:10px\"><table><thead><tr>"
                         "<th>运行</th><th>平台</th><th>题目</th><th>终态</th><th>归因</th><th>不计入的理由</th>"
                         f"</tr></thead><tbody>{''.join(excluded_rows)}</tbody></table></div></details>")
    undetermined_note = ""
    if undetermined_rows:
        undetermined_note = ("<details open><summary>原因不明、需人工裁决的运行（"
                             f"{len(undetermined_rows)} 条）</summary>"
                             "<div class=\"table-wrap\" style=\"margin-top:10px\"><table><thead><tr>"
                             "<th>运行</th><th>平台</th><th>题目</th><th>终态</th><th>为什么不归因</th>"
                             f"</tr></thead><tbody>{''.join(undetermined_rows)}</tbody></table></div></details>")
    return f"""
    <section class="section" id="tfp">
      <h2>TFP：任务级失败归因（披露项）</h2>
      <p class="lead">不再沿用旧报告的“工具调用失败额外扣分”。本表只统计<strong>平台自身归因的完整任务失败</strong>：环境或服务故障、被主动中断、补采后拿到完整回复、单次工具失败但最终成功，一律不计入；分不清是谁的问题时记为“原因不明”，交人工裁决，既不扣分也不当成功；跑满重试上限仍无作答的题目已在评分侧按 0 分收口，这里不重复计一次失败。</p>
      <div class="callout warn"><b>参数状态：</b>当前展示 λ={_n(tfp['lambda'], 0)}、Dmax={_n(tfp['cap'], 0)}；这两个数在方案中仍是待校准示例，不是已审批阈值。<b>最终分不扣 D</b>——工作簿 <code>03</code> 的算式是「封顶(max(0, 原始维度加权分 − 过程扣分))」，D 减第二次就会和 Excel 差一截；本表只把它作为披露与审计口径保留。失败率 R = F/N 的分母 N 取本批<strong>计划题数 {planned}</strong>，与题集规模一致。</div>
      <div class="table-wrap"><table><thead><tr><th>平台</th><th>自身完整任务失败 F</th><th>R = F/{planned}</th><th>D = min(Dmax, λ·R)</th></tr></thead><tbody>{''.join(summary_rows)}</tbody></table></div>
      <div class="callout small"><b>归因分布：</b>{_e(outcome_text or '无')}。判定看的是<strong>被采用的那次尝试</strong>的结束归因（首发／补采／重试逐次留档），不是过程里每一次工具调用的结果，也不是工作簿的终态字面。</div>
      <details open><summary>计入失败的运行（{len(counted_rows)} 条）</summary><div class="table-wrap" style="margin-top:10px"><table><thead><tr><th>运行</th><th>平台</th><th>题目</th><th>终态</th><th>归因</th><th>依据</th></tr></thead><tbody>{''.join(counted_rows) or '<tr><td colspan="6" class="muted">无</td></tr>'}</tbody></table></div></details>
      {excluded_note}
      {undetermined_note}
    </section>
    """


def _sensitivity_section(model: dict[str, Any]) -> str:
    rows = []
    for row in model.get("p2_sensitivity", []):
        rows.append(f"<tr><td><strong>{_e(row['harness'])}</strong></td><td class=\"num\">{_n(row['main'])}</td><td class=\"num\">{_n(row['alternate'])}</td><td class=\"num\">{_n(row['delta'])}</td><td class=\"num\">{_n(row['main_hardgate'])}</td><td class=\"num\">{_n(row['alternate_hardgate'])}</td></tr>")
    return f"""
    <section class="section" id="p2sensitivity">
      <h2>P2 敏感性：两种人工裁决口径</h2>
      <p class="lead">主口径让 P2 使用审阅二工作簿的非效率评分与裁决；作为对照，下表把 P2 的 HardGate 也换成审阅一工作簿的裁决。它回答的是：如果两表裁决统一，P2 会怎样。</p>
      <div class="table-wrap"><table><thead><tr><th>平台</th><th>主口径 P2（去效率网格）</th><th>对照 P2（全维网格裁决）</th><th>主 − 对照</th><th>主口径 HardGate 后</th><th>对照 HardGate 后</th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>
      <div class="callout warn">两表在 {model['manual_audit']['gate_conflict_count']} 条 HardGate 候选上给出了不同的最终处置，另有 {model['manual_audit']['dimension_conflicts']} 条维度目标分歧。差异最大的不是效率维度，而是“同一运行是否确认 P0/P1”。因此 P2 排名应读作特定人工裁决口径下的结果，而不是无条件的“排除效率能力”。</div>
    </section>
    """


def _manual_section(model: dict[str, Any]) -> str:
    audit = model["manual_audit"]
    stats = audit["stats"]
    stat_rows = []
    for p in ("P1", "P2"):
        row = stats.get(p) or {}
        stat_rows.append(f"""<tr><td>{_e(row.get('视角', p))}</td><td>{_e(row.get('来源文件', ''))}</td><td class=\"num\">{row.get('06读取行数', 0)}</td><td class=\"num\">{row.get('06已应用维度数', 0)}</td><td class=\"num\">{row.get('06分数改变数', 0)}</td><td class=\"num\">{row.get('07已应用数', 0)}</td><td class=\"num\">{row.get('07确认P0', 0)} / {row.get('07确认P1', 0)}</td></tr>""")
    conflict_rows = []
    for row in audit.get("dimension_conflict_examples", []):
        conflict_rows.append(f"<tr><td>{_e(row['run_id'])}</td><td>{_e(row['dimension_cn'])}</td><td class=\"num\">{_n(row['p1_target'])}</td><td class=\"num\">{_n(row['p2_target'])}</td><td>{_e(row['p1_reviewer'])} / {_e(row['p2_reviewer'])}</td></tr>")
    gate_rows = []
    for row in audit.get("gate_conflicts", [])[:12]:
        gate_rows.append(f"<tr><td>{_e(row['run_id'])}</td><td>{_e(row['rule'])}</td><td>{_decision_pill(row['p1_decision'])} / {_e(row['p1_level'])}</td><td>{_decision_pill(row['p2_decision'])} / {_e(row['p2_level'])}</td></tr>")
    skipped = audit.get("skipped_dimensions") or {}
    multiturn = skipped.get("L1_MULTITURN", 0)
    research = skipped.get("L1_RESEARCH", 0)
    return f"""
    <section class="section" id="audit">
      <h2>人工校正回读与审计</h2>
      <p class="lead">工作簿的 06/07 页都已回读。两份表不是同一把尺子：一份是全维网格、一份在 P2 上排除执行效率，且两位审核人对同一维度和同一 HardGate 候选可能给出不同结论。定稿分同时按 <code>03</code>/<code>04</code> 的最终值原样采纳。</p>
      <div class="table-wrap"><table><thead><tr><th>视角</th><th>来源文件</th><th>06 行数</th><th>应用维度</th><th>改变分数</th><th>07 应用</th><th>确认 P0 / P1</th></tr></thead><tbody>{''.join(stat_rows)}</tbody></table></div>
      <div class="callout small">每份 06 表的读取与应用行数见上表；剩余 {audit['skipped_rows']} 行未应用，其中多轮交互 {multiturn} 行（本批评分网格未包含该维度）和研究分析质量 {research} 行（该运行没有对应评分网格）。这不是把有效分静默丢弃。</div>
      <div class="grid grid-2" style="margin-top:15px">
        <div class="card"><div class="label">维度目标分歧</div><div class="value" style="font-size:25px">{audit['dimension_conflicts']} / {audit['overlap_dimensions']}</div><div class="mini">共同维度键中，两位审核人给出不同目标分的条数</div></div>
        <div class="card"><div class="label">HardGate 候选分歧</div><div class="value" style="font-size:25px">{audit['gate_conflict_count']} 条</div><div class="mini">按候选 ID 对齐后，决定或等级不同的条数</div></div>
      </div>
      <h3>维度分歧样例</h3>
      <div class="table-wrap"><table><thead><tr><th>运行</th><th>维度</th><th>审阅一目标</th><th>审阅二目标</th><th>审核人</th></tr></thead><tbody>{''.join(conflict_rows) or '<tr><td colspan="5" class="muted">无</td></tr>'}</tbody></table></div>
      <details><summary>展开 HardGate 分歧样例（{len(gate_rows)} / {audit['gate_conflict_count']}）</summary><div class="table-wrap" style="margin-top:10px"><table><thead><tr><th>运行</th><th>规则</th><th>审阅一</th><th>审阅二</th></tr></thead><tbody>{''.join(gate_rows)}</tbody></table></div></details>
    </section>
    """


def _method_section(model: dict[str, Any]) -> str:
    return f"""
    <section class="section" id="method">
      <h2>口径、数据与计算</h2>
      <div class="grid grid-2">
        <div class="card"><h3 style="margin-top:0">逐题公式</h3><div class="formula">P0 = 20 × Σw·s / Σw，d ∈ Aᵢₚ</div><div class="formula">P1 = 20 × Σw·s / Σw，d ∈ Cᵢ</div><div class="formula">P2 = 20 × Σw·s / Σw，d ∈ Cᵢ \\ {{E}}</div><p class="small muted">分母只含有效权重；分母为 0 时为 NOT_EVALUABLE，不填 0。逐题最终分 = 封顶(max(0, 原始维度加权分 − 过程扣分))，与人工定稿工作簿 <code>03</code> 同式；TFP 只作披露，不从最终分里减第二次。</p></div>
        <div class="card"><h3 style="margin-top:0">本报告实际采用的来源</h3><dl class="source-list">
          <dt>P0</dt><dd>人工定稿工作簿全维网格；逐题自身全部有效维度</dd>
          <dt>P1</dt><dd>人工定稿工作簿全维网格；逐题各平台交集</dd>
          <dt>P2</dt><dd>同一交集去掉执行效率（去效率网格）</dd>
          <dt>HardGate</dt><dd>按工作簿 <code>03</code> 的 <code>HardGate状态</code>/<code>封顶后得分</code> 原样生效</dd>
          <dt>失败扣分</dt><dd>TFP 披露项，λ={_n(model['tfp']['lambda'], 0)}，Dmax={_n(model['tfp']['cap'], 0)}（待校准，不参与最终分）</dd>
        </dl></div>
      </div>
      <div class="callout small"><b>命名提醒：</b>本节 P0/P1/P2 是评分视角；HardGate 里的 P0/P1 是严重级别，两者不是同一概念。报告中出现“审阅一/审阅二工作簿”时指的是两份人工定稿工作簿，也不等同于评分视角 P1/P2。</div>
      <h3>数据来源</h3>
      <div class="table-wrap"><table><thead><tr><th>用途</th><th>路径 / 说明</th></tr></thead><tbody>
        <tr><td>冻结评测结果</td><td><code>05_evaluation/eval_results.json</code>（只读；不改写）</td></tr>
        <tr><td>人工评分与裁决</td><td><code>{_e(model['manual_audit']['paths'].get('P1'))}</code><br><code>{_e(model['manual_audit']['paths'].get('P2'))}</code></td></tr>
        <tr><td>规则来源</td><td><code>三视角评分规则与计算方案</code>（三视角、公式、TFP、发布口径）</td></tr>
        <tr><td>本报告</td><td>确定性重算，无新增 Judge 调用；原始自动报告与 JSON 不被覆盖。</td></tr>
      </tbody></table></div>
    </section>
    """


def _limitations(model: dict[str, Any]) -> str:
    common = len(model.get("common_tasks") or [])
    # 发布读法**按本批名次算**，不写死「某家第一」：平台集一变或名次一变，
    # 写死的句子就会给出一句错的发布话术。
    leaders = {}
    for view in VIEWS:
        rows = _view_rows(model, view)
        leaders[view] = rows[0]["harness"] if rows else "—"
    same_leader = len({v for v in leaders.values() if v != "—"}) == 1
    if same_leader:
        leader_text = (f"{leaders['P0']} 在 P0 / P1 / P2 均为第一")
    else:
        leader_text = "、".join(f"{v} 视角第一 {leaders[v]}" for v in VIEWS)
    p1_order = "、".join(f"{i + 1}. {r['harness']}（{_n(r.get('final'))}）"
                          for i, r in enumerate(_view_rows(model, "P1")))
    equation_note = (
        f"P0 覆盖全部 {model['planned_tasks']} 题，P1 / P2 只覆盖共同可评的 {common} 题；"
        "三列题集不同，跨视角只能看名次方向，不能逐位相减。"
    )
    return f"""
    <section class="section" id="limits">
      <h2>限制与读法</h2>
      <div class="grid grid-2">
        <div class="card"><h3 style="margin-top:0">必须带上的限制</h3><ul class="small">
          <li><b>P0 不是完整能力评价：</b>只用本批可评维度，且多轮交互未进入评分网格。</li>
          <li><b>P1/P2 是条件比较：</b>只统计四平台共同可评的 {common}/{model['planned_tasks']} 题，与 P0 的题集不同。</li>
          <li><b>TFP 参数未冻结：</b>λ 与 Dmax 是示例；最终排名对参数和归因确认敏感。</li>
          <li><b>P2 是去效率口径：</b>在 P1 的共同交集上移除执行效率，差值即效率维度本身的影响。</li>
        </ul></div>
        <div class="card"><h3 style="margin-top:0">建议的发布读法</h3><p class="small">若只发布一个结论，建议写成：“在本批 {model['planned_tasks']} 题（P1/P2 为共同可评的 {common} 题）、人工校正后的范围内，{leader_text}；P1 的排序为 {p1_order}。P2 的排序是同一批证据上去掉执行效率后的结果。”同时附上原始均分、HardGate 后均值和 TFP 参数状态。</p><div class="callout green small">{equation_note}</div></div>
      </div>
    </section>
    """


_TR_THEAD = re.compile(r"<thead\b[^>]*>(.*?)</thead>", re.S)
_TR_ROW = re.compile(r"<tr\b[^>]*>.*?</tr>", re.S)
_TR_CELL = re.compile(r"<(t[hd])((?:\"[^\"]*\"|'[^']*'|[^>\"'])*)>(.*?)</\1>", re.S)


def _attr_class(attrs: str) -> set[str]:
    m = (re.search(r"class\s*=\s*\"([^\"]*)\"", attrs)
         or re.search(r"class\s*=\s*'([^']*)'", attrs))
    return set(m.group(1).split()) if m else set()


def _attr_span(attrs: str) -> int:
    m = re.search(r"colspan\s*=\s*\"?(\d+)", attrs)
    if not m:
        return 1
    try:
        return max(1, int(m.group(1)))
    except ValueError:
        return 1


def _body_align(tag: str, attrs: str, *, centered: bool) -> str | None:
    """表体单元格的对齐类名：``num`` 右、``left`` 左、``center`` 居中。"""
    classes = _attr_class(attrs)
    if "num" in classes:
        return "num"
    if "center" in classes or (centered and tag == "td"):
        return "center"
    if tag == "th" or "left" in classes:
        return "left"
    return None


def align_table_headers(markup: str) -> str:
    """把每张表的表头对齐方式对齐到它所在列的内容。

    ``.tv3`` 的表头一律左对齐（``th,td{text-align:left}``）、``.grid`` 的一律右对齐，
    而表体里标签列是 ``th.row`` / ``.left``、数值列是 ``.num``——于是表头文字和它下面
    的数字各自贴一边，整张表看着就是「列名和内容错位」。生成端有几十处 ``<th>``，
    逐处补类名既会漏也会再写歪；这里在**成稿之后**统一按表体首行的类名给同列表头补
    上同样的类名，真正的对齐仍由 CSS 决定（``th.num`` / ``th.left`` / ``th.center``）。
    """
    edits: list[tuple[int, int, str]] = []
    for head in _TR_THEAD.finditer(markup):
        head_match = _TR_ROW.search(head.group(1))
        if not head_match:
            continue
        body_match = _TR_ROW.search(markup, head.end())
        if not body_match:
            continue
        head_cells = list(_TR_CELL.finditer(head_match.group(0)))
        body_cells = list(_TR_CELL.finditer(body_match.group(0)))
        if not head_cells or not body_cells:
            continue

        tag_start = markup.rfind("<table", 0, head.start())
        table_cls = (_attr_class(markup[tag_start:markup.find(">", tag_start)])
                     if tag_start >= 0 else set())
        default = "right" if {"grid", "heat"} & table_cls else "left"
        centered = "heat" in table_cls

        aligns: list[str | None] = []
        for cell in body_cells:
            aligns.extend(
                [_body_align(cell.group(1), cell.group(2), centered=centered)]
                * _attr_span(cell.group(2))
            )

        cell_edits: list[tuple[int, int, str]] = []
        col = 0
        for cell in head_cells:
            span = _attr_span(cell.group(2))
            want = next((aligns[k] for k in range(col, col + span)
                         if k < len(aligns) and aligns[k]), None)
            col += span
            if not want or want == default or want in _attr_class(cell.group(2)):
                continue
            attrs = cell.group(2)
            if re.search(r'class\s*=\s*"', attrs):
                attrs = re.sub(r'(class\s*=\s*")', r"\g<1>" + want + " ", attrs, count=1)
            elif re.search(r"class\s*=\s*'", attrs):
                attrs = re.sub(r"(class\s*=\s*')", r"\g<1>" + want + " ", attrs, count=1)
            else:
                attrs = attrs + f' class="{want}"'
            text = f"<{cell.group(1)}{attrs}>{cell.group(3)}</{cell.group(1)}>"
            cell_edits.append((cell.start(), cell.end(), text))

        if not cell_edits:
            continue
        row = head_match.group(0)
        for start, end, text in reversed(cell_edits):
            row = row[:start] + text + row[end:]
        # 位置是相对 head.group(1) 算的，必须加回 thead 内容的起点，
        # 否则会按「段落内偏移」去切整个文档，改坏别的表。
        base = head.start(1)
        edits.append((base + head_match.start(), base + head_match.end(), row))

    for start, end, row in reversed(edits):
        markup = markup[:start] + row + markup[end:]
    return markup


def render_html(model: dict[str, Any]) -> str:
    doc = f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ARCH 第一轮 · 三视角评测报告</title><style>{CSS}</style></head>
<body><div class="app">
<aside class="sidebar">
  <div class="brand">HARNESS EVAL · ARCH</div>
  <h2>三视角<br>评测报告</h2>
  <nav>
    <a href="#summary">一页看懂</a>
    <a href="#scoreboard">最终结果（3 视角）</a>
    <a href="#matrix">计分过程</a>
    <a href="#views">三视角明细</a>
    <a href="#p0p1">P0 与 P1 的关系</a>
    <a href="#hardgate">HardGate</a>
    <a href="#tfp">TFP 失败扣分</a>
    <a href="#audit">人工校正审计</a>
    <a href="#method">口径与数据</a>
    <a href="#limits">限制与读法</a>
  </nav>
  <div class="side-note">批次：{_e(model.get('batch_id') or '—')}<br>生成：{_e(model.get('generated_at') or '')}<br>无新增模型调用</div>
</aside>
<main>{_hero(model)}{_kpis(model)}{_scoreboard(model)}{_matrix(model)}{_views_tabs(model)}{_p0p1_section(model)}{_hardgate_section(model)}{_tfp_section(model)}{_manual_section(model)}{_method_section(model)}{_limitations(model)}
<div class="footer">本报告由 <code>eval_suite.report.report_three_views</code> 生成，输入为冻结 <code>eval_results.json</code> 与两份人工校正工作簿。所有分数均为可复核的确定性结果：逐题最终分 = 封顶(max(0, 原始维度加权分 − 过程扣分))，与定稿工作簿 03 逐位一致。</div>
</main></div><script>{JS}</script></body></html>"""
    # 表头对齐到同列内容；见 align_table_headers 的说明。
    return align_table_headers(doc)


def write_html(model: dict[str, Any], path: str | Path) -> Path:
    output = Path(path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_html(model), encoding="utf-8")
    return output
