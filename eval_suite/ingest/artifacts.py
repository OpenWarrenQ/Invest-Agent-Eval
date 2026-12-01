"""把 Agent 产出的**交付物文件**读成可以送进 Judge 的文本。

为什么需要它
------------
动态 Gold 记录里原先只有 Gold 生成者的**对话回答**。可题目要是要求交付文件
（``artifact_required``），真正的交付物在工作簿「产物文件」清单指向的那些文件里，
对话文本里往往只有一句「已生成某表」。只把对话送进 Judge，等于让评委对着一份
「说要交一张表」的描述去判「交付物质量」，而那张表从没进过评分包。

边界（宁可少说，不要假装）
--------------------------
* **只抽取，不解读**：``.md/.txt/.csv/.json/.yaml/.py`` 等按文本原样读；
  ``.xlsx/.xlsm`` 用 openpyxl 把单元格铺成制表符分隔的文本表；其余
  ``.docx/.pptx``（装了对应库时）抽段落、表格与幻灯片正文；其余
  （图片、以及没装解析库的 ``.pdf``）**只登记文件名、大小与「未内联」**。
  为二进制编一段摘要是最坏的选择：它看起来像证据，实际是模型自己的想象。
* **有上限**：文件数、单文件字符数、总字符数都可配（``[dynamic_gold]``）。
  超限就截断，并在文本末尾写明 ``…（已截断）``——沉默地砍掉一半内容，会让
  评委以为自己看全了。
* **读不出不是错误**：路径不存在、权限、格式坏，都记成 ``missing``/``binary``
  条目并写明原因，不抛异常。这一层是「锦上添花的证据」，不该能打死一批评测。
"""
from __future__ import annotations

import html as _html
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from eval_suite.core import config, settings

#: 按文本直读的后缀。
TEXT_SUFFIXES = frozenset({
    ".md", ".markdown", ".txt", ".text", ".csv", ".tsv", ".json", ".jsonl",
    ".yaml", ".yml", ".py", ".sql", ".html", ".htm", ".xml", ".log", ".ini",
    ".toml", ".cfg", ".rst",
})

#: 用 openpyxl 铺成文本表的后缀。
SHEET_SUFFIXES = frozenset({".xlsx", ".xlsm"})

#: 用 python-docx / python-pptx 抽正文的文档后缀。库缺失时退化成 binary，
#: 只登记元信息——「送不进去」要如实写出来，不能编一段摘要冒充证据。
DOC_SUFFIXES = frozenset({".docx", ".pptx"})

#: PDF：装了 pypdf 才抽正文，否则与其它二进制一样只登记元信息。
PDF_SUFFIXES = frozenset({".pdf"})

#: 一个工作表最多铺多少行、多少列。够评委判断「有没有交、交得对不对」，
#: 又不至于把一份几万行的工作簿整份塞进评分包。
MAX_SHEET_ROWS = 200
MAX_SHEET_COLUMNS = 20

TRUNCATED = "…（已截断）"

#: 网页/XML 式文档（Word 另存的 ``.docx`` 常常是这种）的去标签用正则。
_TAG_BLOCK = re.compile(r"<(script|style|head)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_BLOCK_END = re.compile(r"</(p|div|tr|h[1-6]|li|table)\s*>|<br\s*/?>", re.I)
_TAG = re.compile(r"<[^>]+>")
_INLINE_WS = re.compile(r"[ \t\r\f\v]+")
_HTML_HEAD = re.compile(r"^\s*(<\?xml|<\?mso|<!doctype|<html|<w:)", re.I)


def _html_to_text(raw: str) -> str:
    """把网页/Word-HTML 去标签抽成正文。只做抽取，不做解读。"""
    raw = _TAG_BLOCK.sub(" ", raw)
    raw = _BLOCK_END.sub("\n", raw)
    text = _html.unescape(_TAG.sub("", raw))
    lines = [_INLINE_WS.sub(" ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _textual_fallback(path: Path, limit: int) -> str:
    """结构化解析失败时的兜底：按文本读一遍；像网页/XML 就去标签抽正文。

    真正读不出（含 NUL 的二进制、IO 失败）返回空串，由调用方如实记为 binary。
    """
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    if not raw.strip() or "\x00" in raw:
        return ""
    if _HTML_HEAD.match(raw[:512]):
        raw = _html_to_text(raw)
    return _clip(raw, limit)


def _limits() -> dict[str, int]:
    return {
        "max_files": max(0, settings.integer("dynamic_gold.max_artifact_files", 6)),
        "max_total_chars": max(0, settings.integer("dynamic_gold.max_artifact_chars", 20000)),
        "max_file_chars": max(0, settings.integer(
            "dynamic_gold.max_artifact_file_chars", 6000)),
    }


def _clip(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "\n" + TRUNCATED


def _read_text_file(path: Path, limit: int) -> tuple[str, str]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return "", f"读不出：{exc}"
    return _clip(raw, limit), ""


def _read_sheet(path: Path, limit: int) -> tuple[str, str]:
    try:
        from openpyxl import load_workbook

        workbook = load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001 - 读不出就如实记，不阻断
        return "", f"工作簿读不出：{exc}"
    try:
        chunks: list[str] = []
        for name in workbook.sheetnames:
            sheet = workbook[name]
            chunks.append(f"### 工作表：{name}")
            for row_index, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                if row_index > MAX_SHEET_ROWS:
                    chunks.append(TRUNCATED)
                    break
                cells = [
                    "" if value is None else str(value)
                    for value in row[:MAX_SHEET_COLUMNS]
                ]
                if any(cell.strip() for cell in cells):
                    chunks.append("\t".join(cells).rstrip())
            if len("\n".join(chunks)) > limit:
                break
    finally:
        workbook.close()
    return _clip("\n".join(chunks), limit), ""


def _read_docx(path: Path, limit: int) -> tuple[str, str]:
    """``.docx`` 的段落与表格正文。没装 python-docx 就退回「只登记」。"""
    try:
        import docx
    except Exception:  # noqa: BLE001 - 可选依赖，缺了不算错
        return "", "未安装 python-docx，只登记元信息、未内联内容"
    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001 - 文件坏了也如实记，不阻断
        return "", f"docx 读不出：{exc}"
    chunks: list[str] = []
    for paragraph in document.paragraphs:
        text = (paragraph.text or "").strip()
        if text:
            chunks.append(text)
        if len("\n".join(chunks)) > limit:
            break
    for index, table in enumerate(document.tables, start=1):
        chunks.append(f"### 表格 {index}")
        for row in table.rows:
            cells = [(cell.text or "").strip().replace("\n", " ") for cell in row.cells]
            if any(cells):
                chunks.append("\t".join(cells).rstrip())
        if len("\n".join(chunks)) > limit:
            break
    return _clip("\n".join(chunks), limit), ""


def _read_pptx(path: Path, limit: int) -> tuple[str, str]:
    """``.pptx`` 逐页抽文本框正文。没装 python-pptx 就退回「只登记」。"""
    try:
        from pptx import Presentation
    except Exception:  # noqa: BLE001 - 可选依赖，缺了不算错
        return "", "未安装 python-pptx，只登记元信息、未内联内容"
    try:
        deck = Presentation(str(path))
    except Exception as exc:  # noqa: BLE001 - 文件坏了也如实记，不阻断
        return "", f"pptx 读不出：{exc}"
    chunks: list[str] = []
    for index, slide in enumerate(deck.slides, start=1):
        chunks.append(f"### 幻灯片 {index}")
        for shape in slide.shapes:
            if not getattr(shape, "has_text_frame", False):
                continue
            for paragraph in shape.text_frame.paragraphs:
                text = (paragraph.text or "").strip()
                if text:
                    chunks.append(text)
        if len("\n".join(chunks)) > limit:
            break
    return _clip("\n".join(chunks), limit), ""


def _read_pdf(path: Path, limit: int) -> tuple[str, str]:
    """``.pdf`` 逐页抽文本。没装 pypdf 就退回「只登记」。"""
    try:
        from pypdf import PdfReader
    except Exception:  # noqa: BLE001 - 可选依赖，缺了不算错
        return "", "未安装 pypdf，PDF 只登记元信息、未内联内容"
    try:
        reader = PdfReader(str(path))
        pages = reader.pages
    except Exception as exc:  # noqa: BLE001 - 文件坏了也如实记，不阻断
        return "", f"PDF 读不出：{exc}"
    chunks: list[str] = []
    for index, page in enumerate(pages, start=1):
        try:
            text = (page.extract_text() or "").strip()
        except Exception:  # noqa: BLE001 - 单页抽不出不拖垮整份
            text = ""
        if text:
            chunks.append(f"### 第 {index} 页\n{text}")
        if len("\n".join(chunks)) > limit:
            break
    return _clip("\n".join(chunks), limit), ""


def read_artifact_text(path: Path, limit: int) -> tuple[str, str, str]:
    """读一个文件，返回 ``(文本, 类型, 说明)``。类型 ∈ text / sheet / binary / missing。"""
    if not path.exists():
        return "", "missing", "文件不存在（轨迹里声明了，但盘上没有）"
    suffix = path.suffix.lower()
    if suffix in SHEET_SUFFIXES:
        text, note = _read_sheet(path, limit)
        return text, "sheet", note
    if suffix in DOC_SUFFIXES:
        reader = _read_docx if suffix == ".docx" else _read_pptx
        text, note = reader(path, limit)
        if text:
            return text, "doc", note
        fallback = _textual_fallback(path, limit)
        if fallback:
            return fallback, "text", (note + " 结构化解析失败，已按文本抽取正文").strip()
        return "", "binary", note or "文档读不出正文，只登记元信息、未内联内容"
    if suffix in PDF_SUFFIXES:
        text, note = _read_pdf(path, limit)
        if text:
            return text, "doc", note
        fallback = _textual_fallback(path, limit)
        if fallback:
            return fallback, "text", (note + " 结构化解析失败，已按文本抽取正文").strip()
        return "", "binary", note or "PDF 读不出正文，只登记元信息、未内联内容"
    if suffix in TEXT_SUFFIXES:
        text, note = _read_text_file(path, limit)
        return text, "text", note
    # 未知后缀：先当文本试一次（很多交付物其实是无后缀的文本），失败就退成二进制。
    text, note = _read_text_file(path, limit)
    if text and "\x00" not in text:
        return text, "text", note or "按纯文本读取（后缀未登记）"
    return "", "binary", "二进制或未支持的格式，只登记元信息、未内联内容"


def collect(
    paths: Iterable[str],
    *,
    base_dir: Path | str | None = None,
    max_files: int | None = None,
    max_total_chars: int | None = None,
    max_file_chars: int | None = None,
) -> list[dict[str, Any]]:
    """把一组产物路径读成 Judge 可用的条目。

    ``base_dir`` 用于解析相对路径（跑批时 runner 收到的是 ``--artifact-dir``，
    清单里写的常常是相对名）。
    """
    limits = _limits()
    file_cap = limits["max_files"] if max_files is None else max(0, int(max_files))
    total_cap = limits["max_total_chars"] if max_total_chars is None else max(0, int(max_total_chars))
    per_file_cap = (
        limits["max_file_chars"] if max_file_chars is None else max(0, int(max_file_chars))
    )

    out: list[dict[str, Any]] = []
    used = 0
    for raw in paths:
        declared = str(raw or "").strip()
        if not declared:
            continue
        if len(out) >= file_cap:
            out.append({
                "name": "（其余产物未列出）",
                "declared_path": "",
                "kind": "skipped",
                "size_bytes": None,
                "text": "",
                "note": f"产物数量超过上限 {file_cap}，其余只登记不内联",
            })
            break
        candidate = Path(declared)
        resolved = candidate if candidate.is_absolute() else (
            Path(base_dir) / candidate if base_dir else candidate
        )
        remaining = max(0, total_cap - used)
        budget = min(per_file_cap, remaining) if total_cap else per_file_cap
        text, kind, note = read_artifact_text(resolved, budget)
        used += len(text)
        entry: dict[str, Any] = {
            "name": resolved.name,
            "declared_path": declared,
            "kind": kind,
            "size_bytes": resolved.stat().st_size if resolved.exists() else None,
            "text": text,
        }
        if kind in ("binary", "doc"):
            # binary 只登记不进文本；doc 抽了正文但也留后缀，读者一眼能看出
            # 「这是个 docx / pptx / pdf」。两种都记 format。
            entry["format"] = resolved.suffix.lower().lstrip(".") or "unknown"
        if note:
            entry["note"] = note
        if total_cap and used >= total_cap and not text.endswith(TRUNCATED):
            entry["note"] = (entry.get("note", "") + " 已达总长度上限").strip()
        out.append(entry)
    return out


def summary(entries: Sequence[Mapping[str, Any]]) -> str:
    """一句话描述这批产物（给终端输出与报告用）。"""
    if not entries:
        return "无产物"
    counts: dict[str, int] = {}
    for entry in entries:
        counts[str(entry.get("kind") or "?")] = counts.get(str(entry.get("kind") or "?"), 0) + 1
    parts = "、".join(f"{kind} {count}" for kind, count in sorted(counts.items()))
    return f"{len(entries)} 个（{parts}）"


def selftest() -> list[str]:
    """离线自检：不写盘、不联网。"""
    problems: list[str] = []
    if not TEXT_SUFFIXES or not SHEET_SUFFIXES:
        problems.append("文本/表格后缀集合为空，产物抽取会全部落到 binary 分支")
    if not DOC_SUFFIXES:
        problems.append("DOC_SUFFIXES 为空：.docx/.pptx 会退回 binary，正文送不进评分包")
    overlap = (DOC_SUFFIXES | PDF_SUFFIXES) & (TEXT_SUFFIXES | SHEET_SUFFIXES)
    if overlap:
        problems.append(f"后缀同时落在多个读取分支（分支顺序决定读法）：{sorted(overlap)}")
    limits = _limits()
    if limits["max_files"] <= 0:
        problems.append("[dynamic_gold] max_artifact_files <= 0：产物内容不会进评分包")
    if limits["max_file_chars"] > limits["max_total_chars"] > 0:
        problems.append("[dynamic_gold] max_artifact_file_chars > max_artifact_chars："
                        "单文件上限永远达不到，实际只受总上限约束")
    # 用一个**必定不存在**的绝对路径做探针：相对路径可能撞上当前工作目录里的同名文件。
    probe = Path(__file__).resolve().with_name("__no_such_artifact_probe__")
    unknown, kind, _note = read_artifact_text(probe, 10)
    if kind != "missing" or unknown:
        problems.append("不存在的路径没有被判成 missing")
    return problems
