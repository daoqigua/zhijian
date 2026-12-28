"""输入 PDF 场景识别 → 推荐转换路线。

只用可量化的物理信号(字体普查 / 行跨度分布 / 标记行 / 路径簇密度),
不碰内容语义 —— 每个阈值都是在 test_pdfs 12 份测试集上量出来的。

用法:
  python classify.py --pdf in.pdf            # 人读结论
  python classify.py --pdf in.pdf --json     # 机读

信号 → 路线的对应关系(与 SKILL.md 的路由表一致):
  无文本层          → 停: 先 OCR, 本技能不处理扫描件
  文本层公式密集     → build_docx + 转写管线(extract → 看图转写 → --math-manifest)
  单页 Skia         → convert(简历/海报保版式; 必须排在双栏之前——Skia 简历
                      大多是双栏, 被双栏分支截走会错路由)
  双栏(栏窄行占比高) → build_docx(v4.5 已支持栏切分, 阅读序/标题重建可用);
                      要保原版式手动改 convert
  路径字形公式       → build_docx + 转写管线(同上, 裁图来自路径簇)
  CNKI 期刊         → build_docx --reference; 标题识别偏弱需人工补
  其余单栏          → 论文/报告走 build_docx, 要保原版式走 convert
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fitz  # noqa: E402
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout

import build_docx  # noqa: E402

CNKI_MARKERS = ("文章编号", "中图分类号", "收稿日期", "基金项目")
LATEX_RE = re.compile(r"latexpdf|pdftex|miktex|dvipdfmx|xdvipdfmx|tex", re.I)
SKIA_RE = re.compile(r"skia|chromium", re.I)


def probe(path, max_pages=8):
    doc = fitz.open(path)
    meta = doc.metadata or {}
    n_pages = doc.page_count
    sample = list(range(min(n_pages, max_pages)))

    math_chars = total_chars = 0
    two_col_pages = 0
    empty_text_pages = 0
    cnki_hits = 0
    blob_total = 0
    for i in sample:
        page = doc[i]
        page_text = page.get_text()
        if len(page_text.strip()) < 40:
            empty_text_pages += 1
        cnki_hits += sum(1 for m in CNKI_MARKERS if m in page_text[:1200])
        rows = build_docx.page_rows(page)
        # 双栏信号用**原始文本块**(page_rows 的 y 带合并会把左右栏同行的
        # 行并成全宽行, 窄行判据会失效)。块跨度整个落在半栏内的占比过半
        # 即判双栏。
        blocks = [b for b in page.get_text("blocks") if b[6] == 0
                  and (b[2] - b[0]) > 20 and b[4].strip()]
        if len(blocks) >= 10:
            w = page.rect.width
            narrow = sum(1 for b in blocks
                         if b[2] < w * 0.55 or b[0] > w * 0.45)
            if narrow / len(blocks) >= 0.6:
                two_col_pages += 1
        for r in rows:
            st, tot, _ = build_docx._row_math_stats(r)
            math_chars += st
            total_chars += tot
        blob_total += len(build_docx.path_blobs(page, []))
    doc.close()

    k = len(sample)
    sig = {
        "pages": n_pages,
        "sampled": k,
        "two_col_ratio": round(two_col_pages / k, 2) if k else 0,
        "math_font_ratio": round(math_chars / total_chars, 4) if total_chars else 0,
        "path_blobs_per_page": round(blob_total / k, 1) if k else 0,
        "empty_text_ratio": round(empty_text_pages / k, 2) if k else 0,
        "cnki_markers": cnki_hits,
        "producer": (meta.get("producer") or "")[:50],
        "creator": (meta.get("creator") or "")[:40],
    }
    sig["scenario"], sig["route"] = decide(sig)
    return sig


def decide(s):
    """按信号定场景与路线。顺序即优先级, 都是量化判据。"""
    if s["empty_text_ratio"] >= 0.8:
        return "scanned", ("STOP: 无文本层(扫描件)。本技能不做 OCR, "
                           "请先用 OCR 工具生成文本层再转换。")
    if s["math_font_ratio"] >= 0.03:
        # 文本层公式密集(含双栏排版的公式书): 转写管线的收益最大 —— 实测
        # 双栏公式书显示公式整块裁图转写可用; 简单行内公式留文本反而更好。
        extra = ("注意: 双栏排版, 显示公式区可能把左右栏并成一块(多式一图), "
                 "转写时需拆分。") if s["two_col_ratio"] >= 0.5 else ""
        return "text-math", ("build_docx + 文本层公式转写管线: "
                             "extract_formula_crops → 派子代理看图转写 TSV → "
                             "apply_transcriptions → build_docx --math-manifest。"
                             + extra)
    if s["pages"] <= 2 and SKIA_RE.search(s["producer"] or ""):
        # 必须排在双栏之前: Skia 单页设计稿(简历/海报)大多是双栏排布,
        # 被双栏分支截走就会错路由到 build 重建, 毁版式
        return "resume-poster", "convert(保版式; 单页设计稿不做内容重建)"
    if s["two_col_ratio"] >= 0.5:
        extra = ("另检测到文本层公式占比 %.0f%%, 已随栏切分裁图保留; "
                 "需可编辑公式走转写管线。"
                 % round(100 * s["math_font_ratio"])) \
            if s["math_font_ratio"] >= 0.03 else ""
        cnki = ("CNKI 期刊: 转完检查标题层级(方正字体字号差小, 自动识别弱)。"
                if s["cnki_markers"] >= 2 else "")
        return "two-column", ("build_docx(v4.5 已支持栏切分: 头部区还原/阅读序/"
                              "标题重建实测可用)。要保原版式可手动改 convert。"
                              + extra + cnki)
    if s["path_blobs_per_page"] >= 6 and s["math_font_ratio"] < 0.01:
        return "path-math", ("build_docx + 转写管线(公式为路径字形, 裁图来自"
                             "路径簇): extract --inline → 转写 → --math-manifest")
    if s["cnki_markers"] >= 2 or "cnki" in (s["creator"] or "").lower():
        return "cnki-journal", ("build_docx --reference 模板。注意: 方正字体"
                                "字号差小, 标题识别偏弱, 转完需人工补层级。")
    if LATEX_RE.search(s["producer"] or "") or LATEX_RE.search(s["creator"] or ""):
        return "latex-paper", ("build_docx --reference 模板 --math off; 公式如需"
                               "可编辑走转写管线, --text-threshold 手动 0.78-0.90")
    return "plain-report", ("论文/报告类: build_docx --reference 模板; "
                            "要保原版式则 convert")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    args = ap.parse_args()
    sig = probe(args.pdf)
    if args.json:
        print(json.dumps(sig, ensure_ascii=False, indent=1))
    else:
        print("文件:", os.path.basename(args.pdf), f"({sig['pages']} 页)")
        print("生产者:", sig["producer"] or "?", "/", sig["creator"] or "?")
        print("信号: 双栏页占比=%s 文本层公式占比=%s 路径簇/页=%s "
              "无文本层页占比=%s CNKI标记=%s"
              % (sig["two_col_ratio"], sig["math_font_ratio"],
                 sig["path_blobs_per_page"], sig["empty_text_ratio"],
                 sig["cnki_markers"]))
        print("场景: %s\n路线: %s" % (sig["scenario"], sig["route"]))


if __name__ == "__main__":
    main()
