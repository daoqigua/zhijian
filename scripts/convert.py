#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf2docx-spec :: convert.py  (v3 hybrid)
------------------------------------------------------------
引擎: pdf2docx (布局/表格/段落重建，已被多年验证)
结构重整层 (v3 新增,源自 fix.py 去硬编码后回灌,scripts/restructure.py):
  - 清 <w:tab/> / 目录点线 / 字面 tab
  - 合并冗余分节符(无 header/footer 引用的中间节)
  - 删孤立纯数字页码段
  - 合并断行段(非结束标点结尾 + 下段非列表/标题/图题 + 无分页符)
  - 删空段(保留含图)
  - 二级小标题(^N.N+ 形式) → Heading 3
  - 旧目录段 → Word 自动 TOC 域
  - 钳制滥用排版(space_before>50pt 等,救援模式)
  - 图题/图/短标注居中无缩进
薄约束层 (本文件保留,针对 LobeHub skill 的 D1/D2/D5/D6/D7/D10 缺陷):
  - 字体健壮性: 剥离 PDF 子集前缀(ABCDEF+宋体), 映射到系统真实字体
  - 中英文混排: 同时设置 ascii/eastAsia 字体 (D6 关键修复)
  - 标题提升: 把"大字号短文本"从 Normal 提升为 Word Heading 样式 (D1)
  - 列表识别: 把 "-/•/1./a)" 行识别为 Word 列表样式
  - 参考模板对齐(D10): 给一个参考 .docx, 自动抽 SPEC, 强制输出对齐

用法:
  python convert.py --pdf in.pdf --out out.docx
  python convert.py --pdf in.pdf --out out.docx --reference ref.docx
  python convert.py --pdf in.pdf --out out.docx --apply-default-layout --verify
  python convert.py --pdf in.pdf --out out.docx --pages 0-2,5   # 仅前3页+第6页
"""
import argparse
import json
import os
import re
import sys
import difflib
from copy import deepcopy
from collections import Counter
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout

# ---------- 依赖 (pdf2docx 引擎 + python-docx 后处理) ----------
try:
    from pdf2docx import Converter
except Exception as e:  # noqa
    sys.stderr.write(
        "[convert] 缺少 pdf2docx。请在受管 venv 安装:\n"
        "  <venv>/Scripts/python.exe -m pip install pdf2docx\n"
        f"  原始错误: {e}\n"
    )
    raise


def _fix_lone_surrogates(obj):
    """递归清洗文本里的孤立代理对。数学字母数字区字符(𝐀 U+1D400 块)在
    部分 PDF 的 ToUnicode 映射坏掉时, PyMuPDF 会给出落单的代理项
    (U+D835 高位代理), pdf2docx 写 XML 编码 UTF-8 时整页解析失败(wps中文 OMML
    公式 PDF 8 页全灭实测)。坏字符替换成 '?': 这些字形本就该走裁图,
    文本层丢它不伤版面。"""
    if isinstance(obj, str):
        try:
            obj.encode("utf-8")
            return obj
        except UnicodeEncodeError:
            return obj.encode("utf-8", "replace").decode("utf-8")
    if isinstance(obj, dict):
        return {k: _fix_lone_surrogates(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fix_lone_surrogates(v) for v in obj]
    return obj


def _install_safe_get_text():
    import fitz
    if getattr(fitz.Page, "_spec_safe_text", False):
        return
    _orig = fitz.Page.get_text

    def safe_get_text(self, *a, **k):
        return _fix_lone_surrogates(_orig(self, *a, **k))

    safe_get_text._spec_safe_text = True
    fitz.Page.get_text = safe_get_text


_install_safe_get_text()

import docx
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, Cm
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.text.paragraph import Paragraph

# v3: 结构重整层
from restructure import (
    restructure, apply_layout_body, apply_layout_specials,
    DEFAULTS_CJK, DEFAULTS_LATIN, _detect_profile,
)

# =====================================================================
# 1. 字体映射表 (PDF 子集字体名 -> 系统真实显示名)
# =====================================================================
FONT_MAP = {
    "simsun": "宋体", "song": "宋体", "nsimsun": "宋体", "新宋体": "宋体",
    "simhei": "黑体", "hei": "黑体", "微软雅黑": "微软雅黑", "yahei": "微软雅黑",
    "microsoft yahei": "微软雅黑", "fangsong": "仿宋", "fang": "仿宋", "仿宋": "仿宋",
    "kaiti": "楷体", "kai": "楷体", "stkaiti": "楷体", "楷体": "楷体",
    "lishu": "隶书", "youshe": "幼圆",
    "times": "Times New Roman", "tinos": "Times New Roman",
    "arial": "Arial", "helvetica": "Arial", "liberation sans": "Arial",
    "calibri": "Calibri", "cambria": "Cambria", "consola": "Consolas",
    "courier": "Courier New", "liberation serif": "Times New Roman",
}
CJK_FONTS = {"宋体", "黑体", "仿宋", "楷体", "隶书", "幼圆", "微软雅黑"}
KNOWN_FONTS = CJK_FONTS | {
    "Times New Roman", "Arial", "Calibri", "Cambria", "Consolas",
    "Courier New", "Georgia", "Verdana", "Tahoma",
}
CJK_FALLBACK = "宋体"

SUBSET_RE = re.compile(r"^[A-Z]{6}\+")


def strip_subset(name: str) -> str:
    if not name:
        return name
    return SUBSET_RE.sub("", name)


def resolve_font(raw: str):
    raw = strip_subset(raw)
    if not raw:
        return None, None
    low = raw.lower()
    for key, disp in FONT_MAP.items():
        if key in low:
            if disp in CJK_FONTS:
                return disp, disp
            return disp, CJK_FALLBACK
    if any(ord(c) > 0x2E80 for c in raw):
        return raw, raw
    return raw, CJK_FALLBACK


def set_run_fonts(run, ascii_font, eastasia_font):
    if not ascii_font:
        return
    run.font.name = ascii_font
    if eastasia_font:
        rpr = run._element.get_or_add_rPr()
        rfonts = rpr.find(qn("w:rFonts"))
        if rfonts is None:
            rfonts = rpr.makeelement(qn("w:rFonts"), {})
            rpr.append(rfonts)
        rfonts.set(qn("w:eastAsia"), eastasia_font)


# =====================================================================
# 2. 扫描件检测
# =====================================================================
def is_scanned(pdf_path: str) -> bool:
    try:
        import fitz
    except Exception:
        return False
    try:
        doc = fitz.open(pdf_path)
        text = ""
        for i, page in enumerate(doc):
            text += page.get_text("text")
            if i >= 5:
                break
        doc.close()
        return len(text.strip()) < 30
    except Exception:
        return False


# =====================================================================
# 3. 字体后处理 (D5/D6)
# =====================================================================
def postprocess_fonts(doc, warnings: list):
    used_fonts = Counter()
    for p in doc.paragraphs:
        for run in p.runs:
            raw = run.font.name
            if not raw:
                continue
            ascii_f, east_f = resolve_font(raw)
            if ascii_f:
                set_run_fonts(run, ascii_f, east_f)
                used_fonts[ascii_f] += 1
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for p in cell.paragraphs:
                    for run in p.runs:
                        raw = run.font.name
                        if not raw:
                            continue
                        ascii_f, east_f = resolve_font(raw)
                        if ascii_f:
                            set_run_fonts(run, ascii_f, east_f)
                            used_fonts[ascii_f] += 1
    for f, _ in used_fonts.items():
        if f not in KNOWN_FONTS and not any(ord(c) > 0x2E80 for c in f):
            warnings.append(f"未识别字体 '{f}' 已原样保留, 建议检查显示效果")
    return used_fonts


# =====================================================================
# 3.5 上标提升 (保版式路线: pdf2docx 把上标排成基线小字 run, 不设
#     vertAlign —— 作者行的引用角标 "秦胜飞 1" 在 Word 里是 5pt 基线字,
#     WPS 是真上标。判据: 段内相对字号(≤0.75×段内最大字号) + 短数字/
#     字母串(≤6 字符, 角标/化学式下标的形态) + 未设过 vertAlign。
#     按段内比例判, 页脚小字块整段同字号不会被误伤。
# =====================================================================
SUPER_RE = re.compile(r"^[0-9A-Za-z†‡,，\-+()（）]{1,6}$")


def promote_superscripts(doc):
    n = 0
    for p in doc.paragraphs:
        runs = p.runs
        if len(runs) < 2:
            continue
        big = 0.0
        for r in runs:
            if r.font.size and len(r.text.strip()) >= 2:
                big = max(big, r.font.size.pt)
        if big < 9:                      # 没有可信的"正文字号"参照
            continue
        for r in runs:
            if not r.text.strip() or r.font.superscript or r.font.subscript:
                continue
            if not r.font.size or r.font.size.pt > 0.75 * big:
                continue
            if not SUPER_RE.match(r.text.strip()):
                continue
            r.font.superscript = True
            n += 1
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                n += promote_superscripts(cell)
    return n


# =====================================================================
# 4. 标题提升 (D1)
# =====================================================================
def _median_body_size(doc):
    sizes = []
    for p in doc.paragraphs:
        for run in p.runs:
            if run.font.size:
                sizes.append(run.font.size.pt)
    if not sizes:
        return 10.5
    sizes.sort()
    return sizes[len(sizes) // 2]


CHAPTER_HEADING_RE = re.compile(r"^[一二三四五六七八九十]{1,3}\s*、\s*\S{1,20}$")
ABSTRACT_HEADING_RE = re.compile(r"^(摘要|Abstract)$", re.I)


def promote_headings(doc, body_size=None, promoted_log: list = None):
    if body_size is None:
        body_size = _median_body_size(doc)
    for p in doc.paragraphs:
        if p.style and p.style.name not in ("Normal", "Normal (Web)", "Default Paragraph Font"):
            continue
        sizes = [r.font.size.pt for r in p.runs if r.font.size]
        if not sizes:
            continue
        dom = max(sizes)
        txt = p.text.strip()
        if not txt:
            continue
        # 模式规则: 章节标题(一、…)与"摘要"不看字号比例——
        # 实测黑体 14pt 标题 vs 12pt 正文 = 1.17,会被 1.2 门槛整批漏掉,
        # 且 apply_spec 压平字号后更无从判定
        is_pattern_heading = len(txt) <= 25 and (
            bool(CHAPTER_HEADING_RE.match(txt)) or bool(ABSTRACT_HEADING_RE.match(txt)))
        if not is_pattern_heading and dom < body_size * 1.2:
            continue
        if len(txt) > 50:
            continue
        if txt[-1] in "。.，,；;：:、）)】”\"'":
            continue
        if is_pattern_heading:
            lvl = 1
        elif dom >= body_size * 1.9 or dom >= 18:
            lvl = 1
        elif dom >= body_size * 1.5 or dom >= 15:
            lvl = 2
        elif dom >= body_size * 1.25 or dom >= 13:
            lvl = 3
        else:
            continue
        p.style = doc.styles[f"Heading {lvl}"]
        if promoted_log is not None:
            promoted_log.append({"level": lvl, "text": txt[:40], "size": round(dom, 1)})


# =====================================================================
# 5. 列表识别
# =====================================================================
LIST_RE = re.compile(r"^\s*([\-\u2022\u25cf\u25a0]|\d+[.)]|[a-zA-Z][.)])\s+\S")
LIST_PREFIX_RE = re.compile(r"^\s*(?:[\-\u2022\u25cf\u25a0]|\d+[.)]|[a-zA-Z][.)])\s+")


def _remove_run_prefix(paragraph, prefix_length: int):
    remaining = prefix_length
    for run in paragraph.runs:
        if remaining <= 0:
            break
        text = run.text or ""
        if not text:
            continue
        take = min(remaining, len(text))
        run.text = text[take:]
        remaining -= take
    if remaining > 0:
        paragraph.text = paragraph.text[prefix_length:]


def _first_run_rpr(paragraph):
    for run in paragraph.runs:
        if run._element.rPr is not None:
            return deepcopy(run._element.rPr)
    return None


def _set_paragraph_text_with_rpr(paragraph, text: str, rpr):
    paragraph.clear()
    run = paragraph.add_run(text)
    if rpr is not None:
        run._element.insert(0, deepcopy(rpr))


def _insert_paragraph_after(paragraph, text: str, style, rpr):
    new_p = OxmlElement("w:p")
    paragraph._p.addnext(new_p)
    new_paragraph = Paragraph(new_p, paragraph._parent)
    if style is not None:
        new_paragraph.style = style
    _set_paragraph_text_with_rpr(new_paragraph, text, rpr)
    return new_paragraph


def _classify_list_line(text: str):
    match = LIST_PREFIX_RE.match(text)
    if not match:
        return None, text.strip()
    marker = text[:match.end()]
    numbered = bool(re.match(r"^\s*\d+[.)]", text))
    return ("List Number" if numbered else "List Bullet"), text[match.end():].strip()


def _split_paragraph_by_lines(paragraph, doc, log: list = None):
    lines = [line.strip() for line in paragraph.text.splitlines() if line.strip()]
    if len(lines) <= 1 or not any(LIST_PREFIX_RE.match(line) for line in lines):
        return False

    original_style = paragraph.style
    rpr = _first_run_rpr(paragraph)
    current = paragraph
    for idx, line in enumerate(lines):
        list_style_name, clean_text = _classify_list_line(line)
        target_style = doc.styles[list_style_name] if list_style_name else original_style
        if idx == 0:
            current.style = target_style
            _set_paragraph_text_with_rpr(current, clean_text, rpr)
        else:
            current = _insert_paragraph_after(current, clean_text, target_style, rpr)
        if list_style_name and log is not None:
            log.append(clean_text[:40])
    return True


def detect_lists(doc, log: list = None):
    for p in list(doc.paragraphs):
        if p.style and "Heading" in p.style.name:
            continue
        if "\n" in p.text and _split_paragraph_by_lines(p, doc, log):
            continue
        match = LIST_PREFIX_RE.match(p.text)
        if not match:
            continue
        original = p.text
        numbered = bool(re.match(r"^\s*\d+[.)]", original))
        _remove_run_prefix(p, match.end())
        p.style = doc.styles["List Number" if numbered else "List Bullet"]
        if log is not None:
            log.append(p.text[:40])


# =====================================================================
# 6. 参考模板对齐 (D10)
# =====================================================================
def _set_style_fonts(style, ascii_font, eastasia_font):
    if not ascii_font:
        return
    style.font.name = ascii_font
    rpr = style.element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = OxmlElement("w:rFonts")
        rpr.append(rfonts)
    rfonts.set(qn("w:ascii"), ascii_font)
    rfonts.set(qn("w:hAnsi"), ascii_font)
    if eastasia_font:
        rfonts.set(qn("w:eastAsia"), eastasia_font)


def _alignment_value(value):
    if value is None:
        return None
    if isinstance(value, int):
        return value
    normalized = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    values = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "start": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "end": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
        "both": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }
    distribute = getattr(WD_ALIGN_PARAGRAPH, "DISTRIBUTE", None)
    if normalized == "distribute" and distribute is not None:
        return distribute
    return values.get(normalized)


def _apply_paragraph_format(paragraph_format, values):
    if not values:
        return
    if values.get("line_spacing") is not None:
        paragraph_format.line_spacing = float(values["line_spacing"])
    for key, attr in (("first_line_indent_cm", "first_line_indent"),
                      ("left_indent_cm", "left_indent"),
                      ("right_indent_cm", "right_indent")):
        if values.get(key) is not None:
            setattr(paragraph_format, attr, Cm(float(values[key])))
    for key, attr in (("space_before_pt", "space_before"),
                      ("space_after_pt", "space_after")):
        if values.get(key) is not None:
            setattr(paragraph_format, attr, Pt(float(values[key])))


def _apply_run_spec(run, values):
    font = values.get("font")
    if font:
        set_run_fonts(run, font, values.get("eastasia_font", font))
    if values.get("size") is not None:
        run.font.size = Pt(float(values["size"]))
    if "bold" in values and values["bold"] is not None:
        run.bold = bool(values["bold"])


def _iter_all_paragraphs(doc):
    yield from doc.paragraphs
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                yield from cell.paragraphs


def _apply_paragraph_spec(paragraph, values):
    _apply_paragraph_format(paragraph.paragraph_format, values)
    alignment = _alignment_value(values.get("alignment", values.get("align")))
    if alignment is not None:
        paragraph.alignment = alignment
    for run in paragraph.runs:
        _apply_run_spec(run, values)


def apply_spec(doc, spec: dict, warnings: list):
    normal = spec.get("normal", {}) or {}
    style = doc.styles["Normal"]
    _set_style_fonts(style, normal.get("font"), normal.get("eastasia_font"))
    if normal.get("size") is not None:
        style.font.size = Pt(float(normal["size"]))
    _apply_paragraph_format(style.paragraph_format, normal)
    normal_alignment = _alignment_value(normal.get("alignment", normal.get("align")))
    if normal_alignment is not None:
        style.paragraph_format.alignment = normal_alignment

    heading_specs = {}
    for lvl in (1, 2, 3):
        h = spec.get("headings", {}).get(str(lvl)) or spec.get("headings", {}).get(lvl)
        if not h:
            continue
        heading_specs[str(lvl)] = h
        try:
            hs = doc.styles[f"Heading {lvl}"]
            _set_style_fonts(hs, h.get("font"), h.get("eastasia_font"))
            if h.get("size") is not None:
                hs.font.size = Pt(float(h["size"]))
            if "bold" in h and h["bold"] is not None:
                hs.font.bold = bool(h["bold"])
            _apply_paragraph_format(hs.paragraph_format, h)
            heading_alignment = _alignment_value(h.get("alignment", h.get("align")))
            if heading_alignment is not None:
                hs.paragraph_format.alignment = heading_alignment
        except KeyError:
            warnings.append(f"参考模板缺少 Heading {lvl} 样式, 已跳过")

    for paragraph in _iter_all_paragraphs(doc):
        is_heading = bool(paragraph.style and "Heading" in paragraph.style.name)
        if is_heading:
            match = re.search(r"(\d+)", paragraph.style.name)
            values = heading_specs.get(match.group(1)) if match else None
            if values:
                _apply_paragraph_spec(paragraph, values)
        else:
            _apply_paragraph_spec(paragraph, normal)
            # v3.1: 长正文段被 pdf2docx 从版面坐标误判为"居中"的, 修为两端对齐。
            # 真题注/短行(≤30字)保留原判; 模板没给对齐时长正文也不该是 center。
            txt = paragraph.text.strip()
            if len(txt) > 30 and paragraph.alignment == WD_ALIGN_PARAGRAPH.CENTER:
                paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY

    table_style = spec.get("table_style")
    if table_style:
        try:
            doc.styles[table_style]
            for table in doc.tables:
                table.style = table_style
        except (KeyError, ValueError):
            warnings.append(f"参考模板表格样式 '{table_style}' 在输出文档中不存在, 已跳过")

    margins = spec.get("margins", {}) or {}
    for section in doc.sections:
        if margins.get("top") is not None:
            section.top_margin = Cm(float(margins["top"]))
        if margins.get("bottom") is not None:
            section.bottom_margin = Cm(float(margins["bottom"]))
        if margins.get("left") is not None:
            section.left_margin = Cm(float(margins["left"]))
        if margins.get("right") is not None:
            section.right_margin = Cm(float(margins["right"]))


# =====================================================================
# 7. 主流程
# =====================================================================
def parse_pages(arg: str):
    if not arg or arg.strip().lower() == "all":
        return None
    pages = []
    for raw_part in arg.split(","):
        part = raw_part.strip()
        if not part:
            raise ValueError("页码范围中不能包含空项")
        if "-" in part:
            pieces = part.split("-")
            if len(pieces) != 2 or not all(piece.strip().isdigit() for piece in pieces):
                raise ValueError(f"无效页码范围: {part}")
            start, end = (int(piece.strip()) for piece in pieces)
            if start > end:
                raise ValueError(f"页码范围起点不能大于终点: {part}")
            pages.extend(range(start, end + 1))
        elif part.isdigit():
            pages.append(int(part))
        else:
            raise ValueError(f"无效页码: {part}")
    return sorted(set(pages))


def _load_legend_map(path: str) -> dict:
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser(description="PDF->Word (pdf2docx 引擎 + 结构重整层 + 薄约束层)")
    ap.add_argument("--pdf", required=True, help="输入 PDF")
    ap.add_argument("--out", required=True, help="输出 docx")
    ap.add_argument("--reference", help="参考 .docx (抽 SPEC 并对齐)")
    ap.add_argument("--spec", help="直接给 SPEC json 路径")
    ap.add_argument("--pages", default="all", help="页范围, 如 0-2,5 或 all")
    ap.add_argument("--no-headings", action="store_true", help="关闭标题提升")
    ap.add_argument("--no-lists", action="store_true", help="关闭列表识别")
    ap.add_argument("--verify", action="store_true", help="转完做渲染校验")
    ap.add_argument("--text-threshold", type=float, default=0.90,
                    help="文本相似度验收阈值 (v3 默认 0.90, LaTeX 论文 0.789 是预期)")
    ap.add_argument("--visual-threshold", type=float, default=0.80,
                    help="视觉相似度验收阈值 (v3 降级为辅助,只报告不硬卡)")
    # v3 新增:结构重整层参数
    ap.add_argument("--apply-default-layout", action="store_true",
                    help="无 spec 时施加 CJK/Latin 合理默认排版(选项 C 逃生口)")
    ap.add_argument("--list-num-max", type=int, default=20,
                    help="列表编号上限,超过不视为列表项(默认 20)")
    ap.add_argument("--toc-mode", choices=["anchor", "auto", "off"],
                    default="anchor", help="TOC 重建模式(默认 anchor 保守)")
    ap.add_argument("--toc-count-threshold", type=int, default=5,
                    help="looks_like_toc 阈值(默认 5,从 fix.py 的 3 收紧)")
    ap.add_argument("--enable-tail-cleanup", action="store_true",
                    help="启用切词残尾清理(表后+N.N 小节前的 ≤2 字碎片)")
    ap.add_argument("--tail-max-len", type=int, default=2,
                    help="切词残尾最大长度(默认 2)")
    ap.add_argument("--subsec-level", type=int, default=3,
                    help="二级小标题升到的 Heading 级别(默认 3)")
    ap.add_argument("--section-policy",
                    choices=["collapse_continuous", "collapse_all_to_one", "off"],
                    default="collapse_continuous",
                    help="分节符合并策略(默认 collapse_continuous 保守)")
    ap.add_argument("--legend-map", help="图例补全映射 json 路径(默认空,不补全)")
    args = ap.parse_args()
    if not 0 <= args.text_threshold <= 1:
        ap.error("--text-threshold 必须在 0 到 1 之间")
    if not 0 <= args.visual_threshold <= 1:
        ap.error("--visual-threshold 必须在 0 到 1 之间")

    warnings, info = [], {}

    if is_scanned(args.pdf):
        warnings.append(
            "检测到扫描件/无文本层: pdf2docx 不做 OCR, 输出可能为空。"
            "请先 OCR(如 ocrmypdf/tesseract), 或接 VLM 识别层。"
        )

    pages = parse_pages(args.pages)
    cv = Converter(args.pdf)
    if pages is None:
        cv.convert(args.out)
    else:
        cv.convert(args.out, pages=pages)
    cv.close()
    info["pages_requested"] = "all" if pages is None else pages

    # v3: spec 加载前移(restructure 和排版施加都需要)
    spec = None
    if args.reference:
        from extract_spec import extract_spec
        spec = extract_spec(args.reference)
        info["spec_source"] = args.reference
    elif args.spec:
        with open(args.spec, "r", encoding="utf-8") as f:
            spec = json.load(f)
        info["spec_source"] = args.spec

    doc = Document(args.out)

    # v3: 结构重整层(在字体/标题/列表之前,严格顺序见 restructure.py)
    rstats = restructure(doc, options={
        "list_num_max": args.list_num_max,
        "enable_tail_cleanup": args.enable_tail_cleanup,
        "tail_max_len": args.tail_max_len,
        "subsec_level": args.subsec_level,
        "toc_mode": args.toc_mode,
        "toc_count_threshold": args.toc_count_threshold,
        "section_policy": args.section_policy,
        "legend_map": _load_legend_map(args.legend_map),
    })
    info["restructure"] = rstats

    # 字体后处理(可复用)
    used = postprocess_fonts(doc, warnings)
    info["fonts_used"] = dict(used)

    # 上标提升(保版式路线: 角标从基线小字恢复为真上标)
    info["superscripts_promoted"] = promote_superscripts(doc)

    # 标题提升(可复用)
    if not args.no_headings:
        plog = []
        promote_headings(doc, promoted_log=plog)
        info["headings_promoted"] = plog

    # 列表识别(可复用)
    if not args.no_lists:
        llog = []
        detect_lists(doc, log=llog)
        info["lists_detected"] = llog

    # v3: 排版施加层(选项 C:有 spec 或 --apply-default-layout 才施加)
    if spec is not None:
        apply_spec(doc, spec, warnings)
        apply_layout_specials(doc)  # 幂等再调,覆盖 apply_spec 对图题/图例的正文级覆盖
        info["layout_mode"] = "spec"
    elif args.apply_default_layout:
        defaults = DEFAULTS_CJK if _detect_profile(doc) == "cjk" else DEFAULTS_LATIN
        apply_layout_body(doc, defaults)
        apply_layout_specials(doc)  # 幂等再调
        info["layout_mode"] = f"default-{_detect_profile(doc)}"
    else:
        # 选项 C 救援模式:restructure 已做完 normalize_abusive_layout + specials
        # 不施加 1.25/21pt 默认,正文行距/缩进保留 pdf2docx 原值(只钳制了滥用)
        info["layout_mode"] = "rescue-only"

    doc.save(args.out)

    result = {"status": "ok", "output": args.out, "info": info,
              "warnings": warnings}
    if args.verify:
        try:
            from verify import evaluate_report, verify
            rep = verify(args.pdf, args.out, spec, original_pages=pages)
            result["verify"] = evaluate_report(
                rep, text_threshold=args.text_threshold,
                visual_threshold=args.visual_threshold
            )
            if not result["verify"]["passed"]:
                result["status"] = "failed"
        except Exception as e:  # noqa
            result["status"] = "failed"
            result["verify"] = {
                "passed": False,
                "thresholds": {
                    "text_similarity": args.text_threshold,
                    "visual_similarity": args.visual_threshold,
                },
                "failure_reasons": ["verification_error"],
                "notes": [f"校验异常: {e}"],
            }

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] != "ok":
        sys.exit(1)


if __name__ == "__main__":
    main()
