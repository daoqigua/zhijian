#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf2docx-spec :: extract_spec.py
------------------------------------------------------------
从用户给的"参考 .docx"抽取排版规范 (SPEC)。
输出的 JSON 供 convert.py 的 apply_spec() 强制对齐输出, 实现 D10:
  "丢一个自己满意的 Word -> 自动抽版式 -> 输出对齐到它"。

SPEC 结构:
{
  "normal": {"font", "eastasia_font", "size", "line_spacing",
             "first_line_indent_cm", "left_indent_cm", "right_indent_cm",
             "space_before_pt", "space_after_pt", "alignment"},
  "headings": {"1": {"font","eastasia_font","size","bold", ...}, ...},
  "margins": {"top","bottom","left","right"}  (单位 cm),
  "table_style": "表样式名"
}

用法:
  python extract_spec.py ref.docx [--out spec.json]
"""
import argparse
import json
import sys

from docx import Document
from docx.oxml.ns import qn
from docx.shared import Cm


def _eastasia_of(style):
    """从样式 XML 取 eastAsia 字体。"""
    try:
        rpr = style.element.rPr
        if rpr is None:
            return None
        rf = rpr.find(qn("w:rFonts"))
        if rf is None:
            return None
        return rf.get(qn("w:eastAsia"))
    except Exception:
        return None


def _ascii_of(style):
    try:
        return style.font.name
    except Exception:
        return None


def _size_pt(style):
    try:
        return round(style.font.size.pt, 2) if style.font.size else None
    except Exception:
        return None


def _line_spacing(style):
    try:
        v = style.paragraph_format.line_spacing
        return round(float(v), 3) if v else None
    except Exception:
        return None


def _length_cm(value):
    try:
        return round(value.cm, 3) if value is not None else None
    except Exception:
        return None


def _length_pt(value):
    try:
        return round(value.pt, 2) if value is not None else None
    except Exception:
        return None


def _alignment_name(value):
    if value is None:
        return None
    try:
        name = value.name.lower()
    except Exception:
        name = str(value).lower()
    aliases = {
        "left": "left",
        "center": "center",
        "centre": "center",
        "right": "right",
        "justify": "justify",
        "both": "justify",
        "distribute": "distribute",
    }
    return aliases.get(name, name)


def _paragraph_spec(style):
    pf = style.paragraph_format
    return {
        "line_spacing": _line_spacing(style),
        "first_line_indent_cm": _length_cm(pf.first_line_indent),
        "left_indent_cm": _length_cm(pf.left_indent),
        "right_indent_cm": _length_cm(pf.right_indent),
        "space_before_pt": _length_pt(pf.space_before),
        "space_after_pt": _length_pt(pf.space_after),
        "alignment": _alignment_name(pf.alignment),
    }


def extract_spec(ref_path: str) -> dict:
    doc = Document(ref_path)
    spec = {"normal": {}, "headings": {}, "margins": {}, "table_style": None}

    # 正文
    # 注意: 参考模板若只写了 ascii 字体(如 Times New Roman)而未写 eastAsia,
    # 则 eastasia_font 必须留 None —— 绝不能用 ascii 字体回填 eastAsia, 否则
    # 中文会被塞进无中文字形的西文字体(豆腐块)。留 None 时由 convert.py 保留
    # Word 主题默认 CJK 字体(中文 Windows 通常为宋体)。
    n = doc.styles["Normal"]
    spec["normal"] = {
        "font": _ascii_of(n),
        "eastasia_font": _eastasia_of(n),
        "size": _size_pt(n),
        **_paragraph_spec(n),
    }

    # 三级标题
    for lvl in (1, 2, 3):
        try:
            h = doc.styles[f"Heading {lvl}"]
            spec["headings"][str(lvl)] = {
                "font": _ascii_of(h),
                "eastasia_font": _eastasia_of(h),
                "size": _size_pt(h),
                "bold": h.font.bold,
                **_paragraph_spec(h),
            }
        except KeyError:
            pass

    # 页边距 (取第一节)
    sec = doc.sections[0]
    spec["margins"] = {
        "top": round(sec.top_margin.cm, 2) if sec.top_margin else None,
        "bottom": round(sec.bottom_margin.cm, 2) if sec.bottom_margin else None,
        "left": round(sec.left_margin.cm, 2) if sec.left_margin else None,
        "right": round(sec.right_margin.cm, 2) if sec.right_margin else None,
    }

    # 表格样式 (取第一个表)
    if doc.tables:
        try:
            spec["table_style"] = doc.tables[0].style.name
        except Exception:
            pass

    return spec


def main():
    ap = argparse.ArgumentParser(description="从参考 docx 抽排版规范 SPEC")
    ap.add_argument("reference", help="参考 .docx 路径")
    ap.add_argument("--out", help="输出 spec.json 路径")
    args = ap.parse_args()

    spec = extract_spec(args.reference)
    text = json.dumps(spec, ensure_ascii=False, indent=2)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"[extract_spec] 已写 SPEC -> {args.out}")
    else:
        print(text)


if __name__ == "__main__":
    main()
