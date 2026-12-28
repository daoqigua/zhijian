# -*- coding: utf-8 -*-
"""保版式 + 公式块栅格化贴回原位(2026-10-07, 学 WPS 的做法)。

text-math 论文: 保版式路线版面/表格/文本全面胜出, 唯一伤是显示公式被拆成散行。
本模式: 转完保版式后, 把源 PDF 的显示公式区域整块裁图, 找到 docx 里对应的
「公式碎片段落」(碎片顺序全乱但**字符集合相同**, 且与区域同样按阅读序出现),
整段替换为居中裁图, 吸收相邻未配对碎片段。正文保持真文字可编辑。

用法: <venv>python layout_math.py --pdf in.pdf --out out.docx
"""
import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter

import fitz

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import build_docx  # noqa: E402  复用 page_rows / detect_text_math
import pdf2word  # noqa: E402  复用保版式试探命令

MAX_W_PT = 440.0
_MATH = set("∑∫∏√±≤≥≠≈∞∈∇∂αβγδθλµπσφωΨΩΣΠΔΘΛ×÷−")


def _norm(s):
    return re.sub(r"\s+", "", s or "")


def collect(doc):
    """源 PDF 每页的显示公式区域(带区域内文本, 作配对签名)。"""
    regions = []
    for page in doc:
        try:
            rows = build_docx.page_rows(page)
            display, _inline, _tm = build_docx.detect_text_math(rows, [])
        except Exception:
            continue
        for r in display:
            b = r["bbox"]
            if b[3] - b[1] < 13 or b[2] - b[0] < 25:
                continue
            rect = fitz.Rect(b)
            regions.append({"page": page.number, "bbox": b,
                            "text": _norm(page.get_text("text", clip=rect))})
    regions.sort(key=lambda r: (r["page"], r["bbox"][1]))
    return regions


def crop_regions(doc, regions, tmpd, zoom=3.0):
    for i, reg in enumerate(regions):
        pix = doc[reg["page"]].get_pixmap(
            matrix=fitz.Matrix(zoom, zoom), clip=fitz.Rect(reg["bbox"]))
        png = os.path.join(tmpd, "lm_%03d.png" % i)
        pix.save(png)
        reg["png"] = png
        reg["w_pt"] = fitz.Rect(reg["bbox"]).width


def run_convert(pdf, out_docx):
    cmd = pdf2word._convert_cmd("convert", pdf, out_docx, None, "off",
                                layout_trial=True)
    r = subprocess.run(cmd, capture_output=True, timeout=900)
    ok = r.returncode == 0 and os.path.exists(out_docx)
    if not ok:
        sys.stderr.write((r.stderr or b"").decode("utf-8", "ignore")[-400:])
    return ok


def _debris(t):
    """公式碎片段落: 非 CJK 主导 + 含数学符号/数字串。正文段(CJK>45%)永不命中。"""
    t = (t or "").strip()
    if len(t) < 5 or len(t) > 600:
        return False
    cjk = sum(1 for ch in t if "\u4e00" <= ch <= "\u9fff")
    if cjk / max(len(t), 1) > 0.45:
        return False
    mathy = sum(1 for ch in t if ch in _MATH or ch.isdigit())
    return mathy >= 2 or any(ch in "∑∫√≤≥≠≈∈∇" for ch in t)


def _cover(region_text, para_text):
    """区域内字符被段落覆盖的比例(乱序不敏感)。"""
    if not region_text:
        return 0.0
    ca, ct = Counter(region_text), Counter(para_text or "")
    return sum((ca & ct).values()) / len(region_text)


def overlay(docx_path, regions):
    d = docxlib_Document = None
    import docx as docxlib
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Emu

    d = docxlib.Document(docx_path)
    paras = d.paragraphs
    flags = [_debris(p.text) for p in paras]
    debris = [i for i, f in enumerate(flags) if f]

    # 按阅读序贪心配对: 区域 -> 下一个未用碎片段(字符覆盖 >= 0.30)
    paired = {}
    cur = 0
    skipped = 0
    for reg in regions:
        placed = False
        for k in range(cur, len(debris)):
            i = debris[k]
            if _cover(reg["text"], paras[i].text) >= 0.30:
                paired[i] = reg
                cur = k + 1
                placed = True
                break
        if not placed:
            skipped += 1

    # 吸收: 配对点之后连续的未配对碎片段(同属该公式块的残渣)删除
    absorb = set()
    for i in paired:
        j = i + 1
        while j < len(paras) and flags[j] and j not in paired:
            absorb.add(j)
            j += 1

    for i, reg in sorted(paired.items()):
        p = paras[i]
        p.clear()
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.add_run().add_picture(
            reg["png"], width=Emu(int(min(reg["w_pt"], MAX_W_PT) * 12700)))
    for j in sorted(absorb, reverse=True):
        paras[j]._p.getparent().remove(paras[j]._p)
    d.save(docx_path)
    return len(paired), len(absorb), skipped


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    doc = fitz.open(args.pdf)
    regions = collect(doc)
    tmpd = tempfile.mkdtemp(prefix="layout_math_")
    crop_regions(doc, regions, tmpd)
    tmp_docx = os.path.join(tmpd, "lay.docx")
    if not run_convert(args.pdf, tmp_docx):
        print("保版式转换失败", file=sys.stderr)
        return 2
    done, absorbed, skipped = overlay(tmp_docx, regions)
    shutil.move(tmp_docx, args.out)
    print("layout_math: 公式区域 %d, 贴图替换 %d, 吸收残渣段 %d, 未配对 %d"
          % (len(regions), done, absorbed, skipped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
