#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf2docx-spec :: verify.py  (v3)
------------------------------------------------------------
渲染校验 + 结构健康度: 把产物 docx 导回 PDF, 与原 PDF 逐页比对, 量化"还原度";
同时跑 structure_audit 给出纯结构指标(无外部依赖), 形成约束闭环的最后一环 (D9)。

三级能力:
  [A] 有 LibreOffice (soffice): 真·视觉比对
      - 逐页文本相似度 (difflib ratio)
      - 页数/尺寸一致性
      - 栅格视觉相似度 (v3 降级为辅助, 只进 notes 不进 failures)
  [B] 无 LibreOffice (本机当前状态): 降级校验
      - 直接比 docx 抽取文本 vs 原 pdf 文本 的相似度
      - 明确报告: 需装 LibreOffice 才能做像素级视觉比对
  [C] v3 新增 structure_audit: 纯结构指标, 始终运行
      - 短碎片率 / 段前距分布 / tab 残留 / 孤立页码 / 节数 / 空段 / 公式碎片表
      - 默认只报告不卡硬门; --structure-thresholds 启用硬门

返回 dict (可被 convert.py --verify 调用, 也可独立运行)。

用法:
  python verify.py original.pdf converted.docx [--spec spec.json]
  python verify.py original.pdf converted.docx --structure-thresholds  # 启用结构硬门
"""
import argparse
import difflib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout

try:
    import numpy as np
except Exception:  # noqa
    np = None

try:
    import fitz  # PyMuPDF
except Exception:  # noqa
    fitz = None

from docx import Document
from docx.oxml.ns import qn


# v3: 结构健康度阈值常量(默认 off, --structure-thresholds 启用)
DEFAULT_STRUCTURE_THRESHOLDS = {
    "max_short_fragment_rate": 0.05,
    "max_space_before_pt": 24,
    "max_tab_residual": 0,
    "max_page_number_paragraphs": 0,
    "max_section_count": 3,
}


def _find_soffice():
    """定位 LibreOffice，可用环境变量覆盖或使用项目内提取版本。"""
    override = os.environ.get("PDF2DOCX_SOFFICE")
    cand = [override] if override else []
    project_root = pathlib.Path(__file__).resolve().parents[1]
    for local in sorted(project_root.glob("tools/libreoffice-*/program/soffice.com")):
        cand.append(str(local))
    for local in sorted(project_root.glob("tools/libreoffice-*/program/soffice.exe")):
        cand.append(str(local))
    cand.extend([
        r"C:\Program Files\LibreOffice\program\soffice.com",
        r"C:\Program Files\LibreOffice\program\soffice.exe",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.com",
        r"C:\Program Files (x86)\LibreOffice\program\soffice.exe",
        "soffice", "libreoffice",
    ])
    for c in cand:
        if not c:
            continue
        if os.path.exists(c):
            return c
        found = shutil.which(c)
        if found:
            return found
    return None


def _docx_text(docx_path: str) -> str:
    d = Document(docx_path)
    buf = []
    for p in d.paragraphs:
        buf.append(p.text)
    for t in d.tables:
        # 直接迭代 XML 的 tr/tc: row.cells 对合并单元格会重复返回同一个
        # 格子(文本被多算, 词袋虚低), 而按 id(c._tc) 去重又不稳定 —— lxml
        # 的元素代理会被 GC 回收, 不同元素可能复用同一内存地址, 会把好
        # 单元格误吞(实测整段简历文本"消失")。tr.tc_lst 天然每格一次。
        for tr in t._tbl.tr_lst:
            cells = ["".join(n.text or "" for n in tc.iter(qn("w:t")))
                     for tc in tr.tc_lst]
            buf.append(" | ".join(cells))
    return "\n".join(buf)


def audit_docx(docx_path: str) -> dict:
    """XML 级硬指标审计(跨渲染器稳定性口径, 与批测 run_tests 同一套)。

    这些是"LibreOffice 渲染通过 ≠ Word 没问题"的防线:
    LaTeX 泄漏(m:t 里的 \\命令)/ trHeight exact / lineRule exact / wp:anchor
    —— 任何一个非 0 都会在真 Word 里出问题。
    """
    import zipfile
    z = zipfile.ZipFile(docx_path)
    xml = z.read("word/document.xml").decode("utf-8", "ignore")
    media = [n for n in z.namelist() if n.startswith("word/media/")]
    styles = re.findall(r'w:pStyle w:val="([^"]+)"', xml)
    head_styles = [s for s in styles if "eading" in s or s in ("1", "2", "3", "4")]
    wts = re.findall(r"<w:t(?:\s[^>]*)?>(.*?)</w:t>", xml, re.S)
    leaks = sum(len(re.findall(r"\\[a-zA-Z]{2,}", t)) for t in wts)
    n_par = len(re.findall(r"<w:p[ >]", xml))
    empty = 0
    for m in re.finditer(r"<w:p(?:\s[^>]*)?>(.*?)</w:p>", xml, re.S):
        body = m.group(1)
        if "<w:t" not in body and "<w:drawing" not in body and "<w:pict" not in body:
            empty += 1
    return {
        "paras": n_par,
        "empty_paras": empty,
        "tables": xml.count("<w:tbl>"),
        "headings": len(head_styles),
        "omath": xml.count("<m:oMath>") + xml.count("<m:oMath "),
        "images": len(media),
        "latex_leaks": leaks,
        "trH_exact": xml.count('w:hRule="exact"'),
        "line_exact": xml.count('w:lineRule="exact"'),
        "anchors": xml.count("<wp:anchor"),
        "sectPr": xml.count("<w:sectPr"),
    }


def _normalize_text(text: str) -> str:
    """规范化 PDF/Word 文本差异，但保留拉丁词之间的必要空格。

    '|' 是 _docx_text 提取表格时的单元格连接符，不是文档内容 ——
    不剔掉它会污染顺序相似度（A8 arXiv 单栏实测 Word 侧多出 374 个 '|'，
    字符数 33368 vs 33424 几乎一致，相似度却被压到 0.91）。
    """
    text = unicodedata.normalize("NFKC", text or "")
    text = text.replace("|", "")          # 表格单元格连接符, 非内容
    list_prefix = re.compile(r"^\s*(?:[-\u2022\u25cf\u25a0]|\d+[.)]|[a-zA-Z][.)])\s+")
    lines = [list_prefix.sub("", line) for line in text.splitlines()]
    text = re.sub(r"\s+", " ", "\n".join(lines)).strip()
    cjk = r"\u3400-\u9fff\uf900-\ufaff"
    # PDF 文本提取常在中英文、中文标点和数字之间插入布局空格。
    text = re.sub(fr"(?<=[{cjk}])\s+(?=[{cjk}A-Za-z0-9])", "", text)
    text = re.sub(fr"(?<=[A-Za-z0-9])\s+(?=[{cjk}])", "", text)
    text = re.sub(r"\s+([，。！？；：、（）【】《》“”‘’％%.,!?;:()\[\]<>])", r"\1", text)
    text = re.sub(r"([，。！？；：、（）【】《》“”‘’％%.,!?;:()\[\]<>])\s+", r"\1", text)
    return text

def _bag_similarity(left: str, right: str) -> float:
    """顺序无关的词袋相似度(CJK 按单字, 拉丁/数字按词, Counter 交并比)。

    双栏 PDF 的文本抽取顺序(按内容流)和 docx 段落顺序可以完全不同,
    SequenceMatcher 会把 100% 保真的内容打成 0.25(实测双栏简历);
    词袋只看"每个 token 出现了几次", 内容丢一个它就掉一分, 顺序错乱不掉。
    CJK 必须按单字切: 双栏抽取常把左右栏两段文字连成一个无空格长串,
    按词切会产生假 token 差异(实测把 100% 保真压到 0.82)。
    """
    from collections import Counter
    tok = re.compile(r"[0-9A-Za-z_]+|[\u3400-\u9fff\uf900-\ufaff]")
    ca = Counter(tok.findall(_normalize_text(left)))
    cb = Counter(tok.findall(_normalize_text(right)))
    total = sum(ca.values()) + sum(cb.values())
    if not total:
        return 1.0
    return 2.0 * sum((ca & cb).values()) / total


def text_similarity(left: str, right: str) -> float:
    """版式无关的文本相似度, 返回 max(顺序相似度, 词袋相似度)。

    内容丢失时两个指标一起掉, 闸门不弱化; 纯顺序错乱(双栏读序差异)
    只掉顺序项, 由词袋兜住 —— 不再因栏序差异误报。
    """
    seq = difflib.SequenceMatcher(
        None, _normalize_text(left), _normalize_text(right)
    ).ratio()
    return round(max(seq, _bag_similarity(left, right)), 3)


def text_similarity_parts(left: str, right: str) -> dict:
    """两个分项, 供报告里展示诊断: 哪个指标在决策、差在顺序还是内容。"""
    seq = difflib.SequenceMatcher(
        None, _normalize_text(left), _normalize_text(right)
    ).ratio()
    bag = _bag_similarity(left, right)
    return {"seq": round(seq, 3), "bag": round(bag, 3)}


def _pdf_text(pdf_path: str, pages=None) -> str:
    if fitz is None:
        return ""
    doc = fitz.open(pdf_path)
    selected = range(doc.page_count) if pages is None else pages
    txt = "\n".join(doc[i].get_text("text") for i in selected)
    doc.close()
    return txt


def _pixmap_similarity(left, right, scale: float = 1.0) -> float:
    """比较两页栅格图像，返回 0 到 1 的像素相似度。"""
    if np is None:
        return None
    matrix = fitz.Matrix(scale, scale)
    left_pix = left.get_pixmap(matrix=matrix, alpha=False)
    right_pix = right.get_pixmap(matrix=matrix, alpha=False)
    left_arr = np.frombuffer(left_pix.samples, dtype=np.uint8).reshape(
        left_pix.height, left_pix.width, left_pix.n
    )
    right_arr = np.frombuffer(right_pix.samples, dtype=np.uint8).reshape(
        right_pix.height, right_pix.width, right_pix.n
    )
    channels = min(left_arr.shape[2], right_arr.shape[2])
    height = max(left_arr.shape[0], right_arr.shape[0])
    width = max(left_arr.shape[1], right_arr.shape[1])
    left_canvas = np.full((height, width, channels), 255, dtype=np.uint8)
    right_canvas = np.full((height, width, channels), 255, dtype=np.uint8)
    left_canvas[:left_arr.shape[0], :left_arr.shape[1], :] = left_arr[:, :, :channels]
    right_canvas[:right_arr.shape[0], :right_arr.shape[1], :] = right_arr[:, :, :channels]
    error = np.abs(left_canvas.astype(np.int16) - right_canvas.astype(np.int16)).mean()
    return round(float(1.0 - error / 255.0), 4)


def compare_rendered_pdfs(original_pdf: str, rendered_pdf: str,
                           dpi: int = 96, original_pages=None) -> dict:
    """逐页比较两个 PDF 的尺寸和栅格视觉差异。

    ``original_pages`` 使用 0 基页码选择原 PDF 页面，便于校验 ``--pages``
    产生的部分转换结果；不传时比较原 PDF 全部页面。
    """
    if fitz is None:
        return {
            "page_match": None,
            "page_size_match": None,
            "visual_similarity": None,
            "visual_similarity_per_page": [],
        }
    original = fitz.open(original_pdf)
    rendered = fitz.open(rendered_pdf)
    try:
        selected = (list(range(original.page_count))
                    if original_pages is None else list(original_pages))
        if any(i < 0 or i >= original.page_count for i in selected):
            raise ValueError("original_pages 包含超出原 PDF 页数的页码")
        page_match = len(selected) == rendered.page_count
        # 尺寸匹配独立于页数: 即使重排导致页数不同, 只要每页物理尺寸一致应为 True
        size_match = True
        pairs = zip((original[i] for i in selected), rendered)
        pairs = list(pairs)
        for left, right in pairs:
            if (abs(left.rect.width - right.rect.width) > 0.5 or
                    abs(left.rect.height - right.rect.height) > 0.5):
                size_match = False
                break
        similarities = []
        scale = dpi / 72.0
        for left, right in pairs:
            similarity = _pixmap_similarity(left, right, scale)
            if similarity is not None:
                similarities.append(similarity)
        return {
            "page_match": page_match,
            "page_size_match": size_match,
            "visual_similarity": (
                round(sum(similarities) / len(similarities), 4)
                if similarities else None
            ),
            "visual_similarity_per_page": similarities,
        }
    finally:
        original.close()
        rendered.close()


def _render_docx_to_pdf(docx_path: str, soffice: str) -> str:
    """用 LibreOffice 把 docx 导成 pdf, 返回临时 PDF 路径。"""
    out_dir = tempfile.mkdtemp(prefix="pdf2docx_verify_")
    profile_dir = os.path.join(out_dir, "profile")
    os.makedirs(profile_dir, exist_ok=True)
    try:
        profile_uri = pathlib.Path(profile_dir).as_uri()
        subprocess.run(
            [soffice, "--headless", f"-env:UserInstallation={profile_uri}",
             "--convert-to", "pdf", "--outdir", out_dir, docx_path],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        base = os.path.splitext(os.path.basename(docx_path))[0]
        rendered = os.path.join(out_dir, base + ".pdf")
        if not os.path.isfile(rendered):
            raise FileNotFoundError(f"LibreOffice 未生成预期 PDF: {rendered}")
        return rendered
    except Exception:
        shutil.rmtree(out_dir, ignore_errors=True)
        raise


# =====================================================================
# v3: 结构健康度审计(纯结构指标, 无 LibreOffice/numpy 依赖)
# =====================================================================

def _iter_body_paragraphs_el(doc):
    """body 直接子级段落元素(非全树)。"""
    body = doc.element.body
    for el in body.iterchildren():
        if el.tag == qn("w:p"):
            yield el


def _p_text(el) -> str:
    """合并段落所有 w:t 文本。"""
    return "".join(t.text or "" for t in el.iter(qn("w:t")))


def _p_has_drawing(el) -> bool:
    return any(el.iter(qn("w:drawing"))) or any(el.iter(qn("w:pict")))


def _p_style(el) -> str:
    pPr = el.find(qn("w:pPr"))
    if pPr is None:
        return ""
    pStyle = pPr.find(qn("w:pStyle"))
    if pStyle is None:
        return ""
    return pStyle.get(qn("w:val")) or ""


def _to_pt(twips_or_emu) -> float:
    """把 docx 的 spacing 值(单位: twentieths of a point)转 pt。"""
    if twips_or_emu is None:
        return 0.0
    try:
        return float(twips_or_emu) / 20.0
    except (TypeError, ValueError):
        return 0.0


def _p_space_before_pt(el) -> float:
    pPr = el.find(qn("w:pPr"))
    if pPr is None:
        return 0.0
    spacing = pPr.find(qn("w:spacing"))
    if spacing is None:
        return 0.0
    return _to_pt(spacing.get(qn("w:before")))


def _is_isolated_number(text: str) -> bool:
    """孤立纯数字段(页码): 仅数字(可含前后空白/罗马数字/连字符)。"""
    s = (text or "").strip()
    if not s:
        return False
    # 纯阿拉伯 / 罗马数字, 可能 1-3 位页码或 i/ii/iii
    return bool(re.match(r"^[0-9]{1,4}$|^[ivxlcdm]{1,6}$|^[0-9]+[-–—][0-9]+$", s, re.I))


def _is_short_fragment(text: str, has_drawing: bool, style: str) -> bool:
    """短碎片: ≤5 字非图非图题非孤立数字非标题。"""
    if has_drawing:
        return False
    s = (text or "").strip()
    if not s or len(s) > 5:
        return False
    if _is_isolated_number(s):
        return False
    if style and "Heading" in style:
        return False
    # 图题/图例: 图N/表N/Fig N/Table N
    if re.match(r"^\s*(图|表|Figure|Table|Fig\.?)\s*\d", s, re.I):
        return False
    return True


def _is_formula_fragment_table(table) -> bool:
    """启发式: 单行表被 pdf2docx 用来模拟行内公式/断句排版。仅报告。

    两类形态:
      A. 窄公式碎片: 每格 ≤3 字且含数学符号
      B. 断句碎片: ≥2 个非空格且存在 ≥4 字的正文片段
         (句子被行内公式框切断, 如 "模型最敏感的输入是 2027 | [图] | 、进口均价")
    首个非空格是图表题注的不算(那是真表格)。"""
    try:
        rows = table.rows
        if len(rows) != 1:
            return False
        cells = rows[0].cells
        if not 1 <= len(cells) <= 9:
            return False
        texts = [(c.text or "").strip() for c in cells]
        nonempty = [t for t in texts if t]
        if not nonempty:
            return False
        if re.match(r"^\s*(图|表|Figure|Table|Fig\.?)\s*\d", nonempty[0], re.I):
            return False
        math_pat = re.compile(r"[=+\-±×÷∑∫√∞α-ωΑ-Ω∂∇≈≠≤≥πλμσ∈∉∀∃]")
        if len(cells) <= 6 and all(
                t and len(t) <= 3 and math_pat.search(t) for t in texts):
            return True
        if len(cells) >= 2 and len(nonempty) >= 2 and any(len(t) >= 4 for t in nonempty):
            return True
        return False
    except Exception:
        return False


def _percentile(values, p):
    """简单 p 百分位(0-100), values 非空 list of float。"""
    if not values:
        return 0.0
    s = sorted(values)
    k = (len(s) - 1) * (p / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return float(s[f])
    return float(s[f] + (s[c] - s[f]) * (k - f))


def structure_audit(doc) -> dict:
    """v3: 纯结构健康度指标, 不依赖 LibreOffice/numpy。

    返回 dict:
      - total_paragraphs, short_fragments, short_fragment_rate
      - max_space_before_pt, median_space_before_pt, p95_space_before_pt
      - section_count, continuous_section_breaks
      - tab_residual_count, page_number_paragraphs
      - empty_paragraphs, formula_fragment_tables(只报告)
      - dot_line_residuals
    """
    body = doc.element.body
    paragraphs = list(_iter_body_paragraphs_el(doc))

    total = len(paragraphs)
    short_frags = 0
    space_befores = []
    page_nums = 0
    empties = 0

    for el in paragraphs:
        text = _p_text(el)
        has_drawing = _p_has_drawing(el)
        style = _p_style(el)

        if _is_short_fragment(text, has_drawing, style):
            short_frags += 1
        if _is_isolated_number(text) and not has_drawing:
            page_nums += 1
        if not text.strip() and not has_drawing:
            empties += 1
        sb = _p_space_before_pt(el)
        if sb > 0:
            space_befores.append(sb)

    # 全树 tab 残留
    tab_residual = sum(1 for _ in body.iter(qn("w:tab")))

    # 节数: body 下的 sectPr 数 + body 末尾 sectPr
    sect_prs = list(body.iter(qn("w:sectPr")))
    section_count = len(sect_prs)
    continuous = 0
    for sp in sect_prs:
        st = sp.find(qn("w:type"))
        if st is not None and (st.get(qn("w:val")) or "").lower() == "continuous":
            continuous += 1

    # 目录点线残留
    dot_pattern = re.compile(r"[·．.]{3,}")
    dot_residuals = 0
    for el in body.iter(qn("w:t")):
        t = el.text or ""
        if dot_pattern.search(t):
            dot_residuals += 1

    # 公式碎片表(只报告)
    formula_frags = sum(1 for t in doc.tables if _is_formula_fragment_table(t))

    short_rate = round(short_frags / total, 4) if total > 0 else 0.0

    return {
        "total_paragraphs": total,
        "short_fragments": short_frags,
        "short_fragment_rate": short_rate,
        "max_space_before_pt": round(max(space_befores), 2) if space_befores else 0.0,
        "median_space_before_pt": round(_percentile(space_befores, 50), 2) if space_befores else 0.0,
        "p95_space_before_pt": round(_percentile(space_befores, 95), 2) if space_befores else 0.0,
        "section_count": section_count,
        "continuous_section_breaks": continuous,
        "tab_residual_count": tab_residual,
        "page_number_paragraphs": page_nums,
        "empty_paragraphs": empties,
        "formula_fragment_tables": formula_frags,
        "dot_line_residuals": dot_residuals,
    }


def evaluate_report(report: dict, text_threshold: float = 0.98,
                    visual_threshold: float = 0.80,
                    structure_thresholds: dict = None) -> dict:
    """将原始校验指标转换为明确的通过/失败结论。

    v3 变更(兼容性优先):
      - 新增 ``structure_thresholds`` 可选参数; 默认 None=不卡结构门, 现有测试不受影响
      - ``visual_similarity`` 不再硬卡 failures, 改为追加到 notes (辅助指标)
      - ``text_threshold`` 默认保留 0.98 (现有行为不变)

    没有 LibreOffice 时，page_match=None 只表示未完成视觉验收，
    不因环境缺失直接判失败；文本相似度仍必须达到阈值。
    """
    result = dict(report or {})
    thresholds = dict(result.get("thresholds") or {})
    thresholds["text_similarity"] = float(text_threshold)
    thresholds["visual_similarity"] = float(visual_threshold)
    if structure_thresholds:
        thresholds["structure"] = dict(structure_thresholds)
    result["thresholds"] = thresholds

    failures = []
    similarity = result.get("text_similarity")
    if similarity is None or similarity < text_threshold:
        failures.append("text_similarity_below_threshold")

    if result.get("engine") == "libreoffice" and result.get("page_match") is not True:
        failures.append("page_count_mismatch")
    if result.get("engine") == "libreoffice" and result.get("page_size_match") is not True:
        failures.append("page_size_mismatch")

    # v3: visual_similarity 降级为辅助指标(只进 notes 不进 failures)
    if result.get("engine") == "libreoffice":
        visual_similarity = result.get("visual_similarity")
        per_page = result.get("visual_similarity_per_page") or []
        page_below_threshold = any(
            score is None or score < visual_threshold for score in per_page
        )
        notes = list(result.get("notes") or [])
        if visual_similarity is None:
            notes.append("visual_similarity 不可用(辅助指标, 未卡硬门)")
        elif visual_similarity < visual_threshold or page_below_threshold:
            notes.append(
                f"visual_similarity {visual_similarity} 低于 {visual_threshold}"
                f"(辅助指标, 未卡硬门)"
            )
        if notes != list(result.get("notes") or []):
            result["notes"] = notes

    font_alignment = result.get("font_alignment")
    if (font_alignment and font_alignment.get("target_body_font")
            and font_alignment.get("all_body_match_target") is not True):
        failures.append("body_font_mismatch")

    # v3: 结构健康度硬门(仅当 structure_thresholds 非空时启用)
    if structure_thresholds and result.get("structure"):
        st = result["structure"]
        th = structure_thresholds
        if st.get("short_fragment_rate", 0) > th.get("max_short_fragment_rate", 0.05):
            failures.append("structure_short_fragment_rate_exceeded")
        if st.get("max_space_before_pt", 0) > th.get("max_space_before_pt", 24):
            failures.append("structure_space_before_abuse")
        if st.get("tab_residual_count", 0) > th.get("max_tab_residual", 0):
            failures.append("structure_tab_residual")
        if st.get("page_number_paragraphs", 0) > th.get("max_page_number_paragraphs", 0):
            failures.append("structure_page_number_residual")
        if st.get("section_count", 0) > th.get("max_section_count", 3):
            failures.append("structure_section_bloat")

    result["failure_reasons"] = failures
    result["passed"] = not failures
    if result.get("engine") == "text-only (无 LibreOffice)":
        notes = list(result.get("notes") or [])
        notes.append("当前结论为文本级验收，未完成 LibreOffice 视觉/页数验收。")
        result["notes"] = notes
    return result

def verify(original_pdf: str, converted_docx: str, spec: dict = None,
           original_pages=None) -> dict:
    soffice = _find_soffice()
    report = {"engine": None, "text_similarity": None, "page_match": None,
              "font_alignment": None, "notes": [],
              "original_pages": ("all" if original_pages is None else list(original_pages))}

    docx_text = _docx_text(converted_docx)
    orig_text = _pdf_text(original_pdf, original_pages)

    if soffice and fitz is not None:
        # ---- 真·视觉比对 ----
        report["engine"] = "libreoffice"
        rendered = None
        try:
            rendered = _render_docx_to_pdf(converted_docx, soffice)
            rdoc = fitz.open(rendered)
            odoc = fitz.open(original_pdf)
            try:
                visual = compare_rendered_pdfs(
                    original_pdf, rendered, original_pages=original_pages
                )
                report.update(visual)
                # 内容级文本相似度: 直接比"原 PDF 文本" vs "DOCX 抽取文本"。
                # 不比 LibreOffice 渲染后的 PDF 文本 —— 渲染会逐字形插入空格,
                # 且重排后页数与原文不同会导致逐页错位, 产生虚假低分(如 0.10)。
                report["text_similarity"] = round(
                    text_similarity(orig_text, docx_text), 3)
                report["text_similarity_parts"] = text_similarity_parts(
                    orig_text, docx_text)
            finally:
                rdoc.close()
                odoc.close()
        except Exception as e:  # noqa
            report["notes"].append(f"LibreOffice 渲染失败, 降级: {e}")
            soffice = None
        finally:
            if rendered:
                shutil.rmtree(os.path.dirname(rendered), ignore_errors=True)

    if not (soffice and fitz is not None):
        # ---- 降级: 直接文本比对 ----
        report["engine"] = "text-only (无 LibreOffice)"
        report["notes"].append(
            "未检测到 LibreOffice, 仅做文本层相似度比对;"
            "装 LibreOffice 后可做逐页像素级视觉比对。"
        )
        if orig_text and docx_text:
            report["text_similarity"] = round(
                text_similarity(orig_text, docx_text), 3)
            report["text_similarity_parts"] = text_similarity_parts(
                orig_text, docx_text)
        else:
            report["notes"].append("原始 PDF 无文本层(扫描件?), 无法比对。")

    # ---- 字体对齐检查 (若有 SPEC): 只校验正文(非标题)是否对齐目标 ----
    if spec:
        d = Document(converted_docx)
        target = spec.get("normal", {}).get("font")
        body_fonts = set()
        for p in d.paragraphs:
            if p.style and "Heading" in p.style.name:
                continue
            for r in p.runs:
                if r.font.name:
                    body_fonts.add(r.font.name)
        report["font_alignment"] = {
            "target_body_font": target,
            "body_fonts_present": sorted(body_fonts),
            "all_body_match_target": (target is not None and body_fonts == {target}),
        }

    # v3: 结构健康度(始终运行, 无外部依赖)
    try:
        d = Document(converted_docx)
        report["structure"] = structure_audit(d)
    except Exception as e:  # noqa
        report["notes"].append(f"structure_audit 失败: {e}")

    return report


def main():
    ap = argparse.ArgumentParser(description="PDF<->Word 渲染校验 + 结构健康度")
    ap.add_argument("original_pdf")
    ap.add_argument("converted_docx")
    ap.add_argument("--spec", help="SPEC json (检查字体对齐)")
    ap.add_argument("--text-threshold", type=float, default=0.98,
                    help="文本相似度验收阈值 (默认 0.98)")
    ap.add_argument("--visual-threshold", type=float, default=0.80,
                    help="视觉相似度验收阈值 (默认 0.80, v3 降为辅助指标)")
    ap.add_argument("--structure-thresholds", action="store_true",
                    help="启用结构健康度硬门 (默认 off, 只报告不卡)")
    args = ap.parse_args()
    if not 0 <= args.text_threshold <= 1:
        ap.error("--text-threshold 必须在 0 到 1 之间")
    if not 0 <= args.visual_threshold <= 1:
        ap.error("--visual-threshold 必须在 0 到 1 之间")

    spec = None
    if args.spec and os.path.exists(args.spec):
        with open(args.spec, encoding="utf-8") as f:
            spec = json.load(f)

    rep = verify(args.original_pdf, args.converted_docx, spec)
    st = DEFAULT_STRUCTURE_THRESHOLDS if args.structure_thresholds else None
    print(json.dumps(evaluate_report(rep, args.text_threshold, args.visual_threshold, st),
                      ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
