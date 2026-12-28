#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
char_diff.py — 字符级错字检测（致命错误判据 #4）

为什么需要它
------------
相似度（词袋）和页数比只能发现「整块内容丢失」，发现不了「字还在但字错了」。
而错字恰恰是用户一眼就能看见、且最不信任的失败：
  - 字体子集前缀剥离错误（glyph 映射串位）
  - ToUnicode 映射损坏（如孤立代理对那次事故）
  - 化学式/上下标被摊平（CH₄ -> CH4 可容忍，但 秦胜飞 -> 奏胜飞 不可）

核心设计：必须把「错字」和「结构性差异」分开
--------------------------------------------
第一版直接对全文做两级 diff，在 CNKI 期刊上跑出错字率 28%，但逐个样本看过去
**没有一个是真错字** —— 全是「表 1/表 2 的内容在 Word 里被排到了别处」，
被算法记成了 delete + insert。这说明：

    长块替换 / 增删 = 结构性差异（顺序变化、图表搬移、页眉页脚处理不同）
    短替换（1~4 字）  = 真正的错字

所以错字率**只统计短替换**，长块差异单列为 structural，不参与判定。

算法（三步）
------------
1. 按句末标点切块
2. **精确块匹配（忽略顺序）**：一字不差的块直接判对并从两边剔除
   —— 这一步专治「表格/图表整体搬移」，是本工具能做裁判的关键
3. 剩余块按序对齐（SequenceMatcher），配对块内做字符级 diff

关键坑
------
difflib.SequenceMatcher 默认 autojunk=True：当 b 长度 >=200 时，高频字符会被
判为 junk 而忽略匹配 —— 中文长文本高频字极多，会严重虚报错字。
全流程必须显式 autojunk=False。

用法
----
  python char_diff.py --pdf in.pdf --docx out.docx
  python char_diff.py --pdf in.pdf --docx out.docx --json --top 30
  python char_diff.py --docx-a a.docx --docx-b b.docx
退出码：0 = 通过，1 = 未通过，2 = 无法比对
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import unicodedata
from collections import Counter
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout

__all__ = [
    "pdf_text", "docx_text", "normalize", "split_sentences",
    "char_diff", "diff_report",
]

# 切分点：中文句末标点 + 换行 + **英文句点后接大写字母**（新句起始特征）。
# 英文句点不能无条件切：98.46 / Fig.3 / et al. 里的点不是句末，
# 用「后接大写字母」这个新句特征来区分。
_SENT_SPLIT = re.compile(r"(?<=[。！？；!?;\n])|(?<=\.)(?=[A-Z])")
# 归一化时剔除：各类空白 + 零宽 + 软连字符 + BOM
_STRIP = re.compile(r"[\s\u200b\u200c\u200d\u00ad\ufeff]+")
# OCR 输出自带的页分隔标记（—— 第 N 页 ——）：它是我们的产物，不是原文，
# 计入错字会把每页扣 5~7 字（B 类实测虚高 0.9~1.5 个百分点）。
_PAGEMARK = re.compile(r"—+\s*第\s*\d+\s*页\s*—+|\u2014+\s*第\s*\d+\s*页\s*\u2014+")
# 只折叠**标点**的全半角：扫描件 OCR 必然把全角标点吐成半角（，→,），
# 那是排版产物不是识别错误。数字与字母的全角/半角**不折叠**——财务
# 报表里 １ vs 1 若是真差异必须暴露（本项目"数字错了最致命"的口径）。
_PUNCT_FOLD = str.maketrans({
    ",": "，", ";": "；", ":": "：", "?": "？", "!": "！",
    "(": "（", ")": "）",
})
# 私有区字符（Wingdings 项目符号 \uf0b7 等）：源 PDF 用私有编码画符号，
# 扫描件 OCR 认不出这类符号必然缺失，按原文计错是纯虚报（B3 实测缺 3 个
# 就扣 0.66 个百分点）。
_PUA = re.compile(r"[\ue000-\uf8ff]")

DEFAULT_THRESHOLD = 0.005   # 错字率阈值 0.5%
DEFAULT_MIN_RUN = 1         # 报告的最小差异块长度
DEFAULT_MAX_SUBST = 4       # <=4 字的替换才算「错字」，更长的算结构差异
DEFAULT_MIN_CTX = 4         # 替换块至少一侧要有 >=4 字相同上下文才算「原地错字」
DEFAULT_MIN_GAP = 3         # 被 <N 字相同段隔开的相邻差异，合并回一个差异区


# ---------------------------------------------------------------- 文本抽取

def pdf_text(path: str) -> str:
    """抽取 PDF 文本层。扫描件会拿到空串——调用方应先做体检。"""
    import fitz  # PyMuPDF

    doc = fitz.open(path)
    try:
        if doc.needs_pass:
            raise RuntimeError("PDF 已加密，无法抽取文本层")
        return "\n".join(page.get_text() or "" for page in doc)
    finally:
        doc.close()


def docx_text(path: str) -> str:
    """
    抽取 docx 文本。**必须包含表格文字**——python-docx 的 document.paragraphs
    不含表格内段落，漏掉会让整张表被误判为「内容丢失」。
    """
    import docx  # python-docx

    d = docx.Document(path)
    parts = [p.text for p in d.paragraphs]

    def _walk_tables(tables):
        for t in tables:
            for row in t.rows:
                for cell in row.cells:
                    parts.append(cell.text)
                    if cell.tables:          # 嵌套表格
                        _walk_tables(cell.tables)

    _walk_tables(d.tables)
    # 页眉页脚也纳入：保版式路线会写进去，不纳入会虚报「多余内容」
    try:
        for sec in d.sections:
            for p in (sec.header.paragraphs + sec.footer.paragraphs):
                parts.append(p.text)
    except Exception:
        pass
    return "\n".join(parts)


def _text_of(path: str) -> str:
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        return pdf_text(path)
    if ext in (".docx", ".docm", ".dotx"):
        return docx_text(path)
    raise ValueError(f"不支持的文件类型: {path}")


# ---------------------------------------------------------------- 归一化

def normalize(s: str) -> str:
    """
    去掉空白/零宽字符，并做 Unicode NFC 归一化。

    NFC 这一步是必需的：PDF 与 Word 对带附加符号的字符编码顺序可能不同
    （基字符 + 组合记号 vs 预组合字符），字节不同但**渲染出来一模一样**。
    不做归一化会把「显示完全正确」的文本报成错字（实测 LaTeX 论文里
    `ˆp` vs `pˆ` 就属于这一类）。

    保留标点、全半角与数字：那可能是真实差异，绝不能一并按等价处理——
    财务报表里数字错了是最致命的。

    例外（扫描件 OCR 场景，B 类实测校准）：标点全半角折叠 + 剔除页标记。
    4 份盖章/拍照件量出——标点折叠前后错字率 4.54%→1.64%、4.85%→0.88%、
    3.60%→0.00%，差异全在「，vs ,」「；vs ;」，是排版产物不是识别错误；
    页标记「——第 N 页——」是我们自己的分页符，按原文计错是纯虚报。
    """
    s = _PAGEMARK.sub("", s or "")
    s = _PUA.sub("", s)          # 私有区符号(项目符号/图标字形)不计
    return unicodedata.normalize("NFC",
                                 _STRIP.sub("", s).translate(_PUNCT_FOLD))


def split_sentences(s: str) -> list:
    return [p for p in _SENT_SPLIT.split(s) if p.strip()]


def _ordered_remainder(blocks: list, keep: Counter) -> list:
    """按原顺序保留未被精确匹配消耗掉的块。"""
    out = []
    for b in blocks:
        if keep[b] > 0:
            out.append(b)
            keep[b] -= 1
    return out


# ---------------------------------------------------------------- 字符级 diff

def _segments(ops: list, min_gap: int) -> list:
    """
    把 opcodes 归并为「相同段 / 差异段」交替的序列。

    关键：difflib 会把一个整体差异**切碎**成若干小差异，中间夹着偶然相同的
    短片段（例如「产业现状分析」vs「资源分布统计」，「分」字成了锚点，
    被切成 4 字 + 2 字两个 replace，中间夹 1 字相同）。
    这些碎片单独看都很短，会被误判成错字。故把「被 <min_gap 字的相同段隔开的
    相邻差异」重新合并成一个差异区，再按整体长度定性。
    """
    segs = []
    for tag, i1, i2, j1, j2 in ops:
        if tag == "equal":
            segs.append((True, i1, i2, j1, j2))
            continue
        # 非 equal：向前一路吞并「短 same 段」以及被它隔开的「前一个差异段」，
        # 直到撞上一段足够长的相同文本为止。
        start_i, start_j = i1, j1
        while segs and (not segs[-1][0] or (segs[-1][2] - segs[-1][1]) < min_gap):
            p = segs.pop()
            start_i, start_j = p[1], p[3]
        segs.append((False, start_i, i2, start_j, j2))
    return segs


def _char_diff(a: str, b: str, min_run: int, max_subst: int,
               min_ctx: int, min_gap: int):
    """
    对一对块做字符级 diff，把差异分成「错字 / 结构替换 / 丢失 / 多余」四类。

    判定「错字」要同时满足：
      1. 差异区短（<= max_subst 字）—— 长块替换是结构差异
      2. 至少一侧有 >= min_ctx 字的相同上下文 —— 原地替换特征
         真正的错字（秦 -> 奏）周围是大段一模一样的文字
    """
    if not a and not b:
        return {"typo": 0, "struct_subst": 0, "deleted": 0, "inserted": 0, "samples": []}
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    segs = _segments(sm.get_opcodes(), min_gap)

    typo = struct_subst = deleted = inserted = 0
    samples = []
    for k, (is_eq, i1, i2, j1, j2) in enumerate(segs):
        if is_eq:
            continue
        la, lb = i2 - i1, j2 - j1
        prev_eq = (segs[k - 1][2] - segs[k - 1][1]) if k > 0 and segs[k - 1][0] else 0
        next_eq = (segs[k + 1][2] - segs[k + 1][1]) \
            if k + 1 < len(segs) and segs[k + 1][0] else 0

        if la and lb:
            n = max(la, lb)
            if n <= max_subst and (prev_eq >= min_ctx or next_eq >= min_ctx):
                typo += n                     # ← 真正的错字信号
                kind = "错字"
            else:
                struct_subst += n
                kind = "结构替换"
        elif la:
            n = la
            deleted += n
            kind = "丢失"
        else:
            n = lb
            inserted += n
            kind = "多余"

        if n >= min_run:
            samples.append({
                "kind": kind, "tag": "replace" if (la and lb) else ("delete" if la else "insert"),
                "n": n, "from": a[i1:i2], "to": b[j1:j2],
                "context": a[max(0, i1 - 12): i2 + 12], "pos": i1,
            })
    return {"typo": typo, "struct_subst": struct_subst,
            "deleted": deleted, "inserted": inserted, "samples": samples}


def char_diff(a: str, b: str,
              min_run: int = DEFAULT_MIN_RUN,
              max_subst: int = DEFAULT_MAX_SUBST,
              min_ctx: int = DEFAULT_MIN_CTX,
              min_gap: int = DEFAULT_MIN_GAP):
    """
    三步：切块 → 精确块匹配（忽略顺序）→ 剩余按序对齐并逐字比。
    返回 dict：typo / struct_subst / deleted / inserted / samples /
               exact_blocks / total_blocks
    """
    if a == b:                                # 完全相同，直接免检（常见且最耗时）
        return {"typo": 0, "struct_subst": 0, "deleted": 0, "inserted": 0,
                "samples": [], "exact_blocks": len(split_sentences(a)),
                "total_blocks": len(split_sentences(a))}

    a_s, b_s = split_sentences(a), split_sentences(b)

    # 步骤 2：精确块匹配（忽略顺序）——专治表格/图表整体搬移
    ca, cb = Counter(a_s), Counter(b_s)
    common = ca & cb
    exact = sum(common.values())
    ca -= common
    cb -= common
    rem_a = _ordered_remainder(a_s, ca)
    rem_b = _ordered_remainder(b_s, cb)

    out = {"typo": 0, "struct_subst": 0, "deleted": 0, "inserted": 0, "samples": []}
    # 步骤 3：剩余块按序对齐（autojunk 必须关）
    matcher = difflib.SequenceMatcher(None, rem_a, rem_b, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        block_a = "".join(rem_a[i1:i2])
        block_b = "".join(rem_b[j1:j2])
        if tag == "equal":
            # 块级 equal 意味着**字符串完全相同**（有差异会被判成 replace），
            # 再跑字符级 diff 是纯浪费——早期就在这里白烧了几十秒。
            continue
        else:
            _merge(out, _char_diff(block_a, block_b, min_run, max_subst, min_ctx, min_gap))

    out["exact_blocks"] = exact
    out["total_blocks"] = len(a_s)
    return out


def _merge(acc: dict, r: dict) -> None:
    for k in ("typo", "struct_subst", "deleted", "inserted"):
        acc[k] += r[k]
    acc["samples"].extend(r["samples"])


def diff_report(src_path: str, dst_path: str,
                threshold: float = DEFAULT_THRESHOLD,
                min_run: int = DEFAULT_MIN_RUN,
                max_subst: int = DEFAULT_MAX_SUBST,
                min_ctx: int = DEFAULT_MIN_CTX,
                min_gap: int = DEFAULT_MIN_GAP,
                top: int = 20) -> dict:
    """端到端：抽文本 → 归一化 → 三步 diff → 出报告。"""
    a = normalize(_text_of(src_path))
    b = normalize(_text_of(dst_path))
    # MuPDF 的告警已被 _mupdf_quiet 关掉（否则会污染 stdout）；
    # 但信息不该丢——源 PDF 若有 xref 损坏/被修复，直接影响结果可信度，
    # 属于必须让用户知道的事，在这里主动取回并上报。
    src_warn = ""
    try:
        import _mupdf_quiet
        src_warn = _mupdf_quiet.drain_warnings().strip()
    except Exception:
        pass
    if not a:
        return {
            "src": src_path, "dst": dst_path,
            "ok": False,
            "reason": "源文档无文本层（扫描件？）— char_diff 不适用，请先 OCR",
            "src_chars": 0, "dst_chars": len(b),
        }

    r = char_diff(a, b, min_run, max_subst, min_ctx, min_gap)
    typo = r["typo"]
    # 字符集合闸(第二道): 块级对齐在表格区会错位 —— 同一行被劈成两段后
    # 对齐到别的行, 产生「范项务→务范」「识产权→知与保密识产权」这类
    # 假错字(B1 实测 6 个"错字"里内容错误 0 个, 字符集合差只有 1 个句号)。
    # 真错字必然改动字符集合, 所以按集合对称差给 typo 设上限。
    from collections import Counter as _C
    set_diff = sum(((_C(a) - _C(b)) + (_C(b) - _C(a))).values())
    if typo > set_diff:
        typo = set_diff
    structural = r["struct_subst"] + r["deleted"] + r["inserted"]
    error_rate = typo / len(a) if a else 0.0

    # 真错字排前面，其次长替换，最后增删
    order = {"错字": 0, "结构替换": 1, "丢失": 2, "多余": 3}
    samples = sorted(r["samples"], key=lambda s: (order.get(s["kind"], 9), -s["n"]))

    return {
        "src": src_path,
        "dst": dst_path,
        "ok": True,
        "src_chars": len(a),
        "dst_chars": len(b),
        "typo_chars": typo,                    # ← 判定依据
        "structural_chars": structural,        # 顺序/图表/页眉页脚差异，仅供参考
        "struct_subst_chars": r["struct_subst"],
        "deleted_chars": r["deleted"],
        "inserted_chars": r["inserted"],
        "exact_blocks": r["exact_blocks"],
        "total_blocks": r["total_blocks"],
        "src_pdf_warnings": src_warn,
        "error_rate": round(error_rate, 6),
        "structural_rate": round(structural / len(a), 6) if a else 0.0,
        "threshold": threshold,
        "passed": error_rate <= threshold,
        "top_samples": samples[:top],
    }


# ---------------------------------------------------------------- CLI

def _human(r: dict) -> str:
    if not r.get("ok"):
        return f"[跳过] {r['src']}\n  {r['reason']}"
    lines = [
        f"{os.path.basename(r['src'])}  ->  {os.path.basename(r['dst'])}",
        f"  字符数  PDF {r['src_chars']}  /  Word {r['dst_chars']}",
        f"  精确匹配块 {r['exact_blocks']}/{r['total_blocks']}"
        f"（一字不差，含位置变动）",
        f"  ** 错字 {r['typo_chars']} 字 **"
        f"   结构差异 {r['structural_chars']} 字"
        f"（长替换 {r['struct_subst_chars']} / 缺失 {r['deleted_chars']} / 多余 {r['inserted_chars']}）",
        f"  错字率 {r['error_rate']*100:.3f}%   阈值 {r['threshold']*100:.1f}%"
        f"   结构差异率 {r['structural_rate']*100:.2f}%（不参与判定）",
        f"  判定 {'PASS' if r['passed'] else 'FAIL'}",
    ]
    if r.get("src_pdf_warnings"):
        w = r["src_pdf_warnings"].replace("\n", " / ")
        lines.append(f"  ⚠ 源 PDF 本身有结构问题（MuPDF 已自动修复，结果可能不完整）: {w[:120]}")
    if r["top_samples"]:
        lines.append("  可疑片段（真错字优先）:")
        for s in r["top_samples"][:15]:
            lines.append(f"    [{s['kind']} {s['n']}字] 「{s['from']}」 -> 「{s['to']}」")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        description="字符级错字检测：揪出「字还在但字错了」。长块差异不计为错字。")
    ap.add_argument("--pdf", help="源 PDF")
    ap.add_argument("--docx", help="转换产物 docx")
    ap.add_argument("--docx-a", help="源 docx（双 docx 比对模式）")
    ap.add_argument("--docx-b", help="目标 docx（双 docx 比对模式）")
    ap.add_argument("--threshold", type=float, default=DEFAULT_THRESHOLD,
                    help=f"错字率阈值，默认 {DEFAULT_THRESHOLD}")
    ap.add_argument("--min-run", type=int, default=DEFAULT_MIN_RUN,
                    help=f"报告的最小差异块长度，默认 {DEFAULT_MIN_RUN}")
    ap.add_argument("--max-subst", type=int, default=DEFAULT_MAX_SUBST,
                    help=f"<=N 字的替换才算错字，默认 {DEFAULT_MAX_SUBST}")
    ap.add_argument("--min-ctx", type=int, default=DEFAULT_MIN_CTX,
                    help=f"替换块至少一侧需有 >=N 字相同上下文才算原地错字，默认 {DEFAULT_MIN_CTX}")
    ap.add_argument("--min-gap", type=int, default=DEFAULT_MIN_GAP,
                    help=f"被 <N 字相同段隔开的相邻差异合并为一个，默认 {DEFAULT_MIN_GAP}")
    ap.add_argument("--top", type=int, default=20, help="最多报告多少条可疑片段")
    ap.add_argument("--json", action="store_true", help="输出 JSON")
    args = ap.parse_args(argv)

    if args.pdf and args.docx:
        src, dst = args.pdf, args.docx
    elif args.docx_a and args.docx_b:
        src, dst = args.docx_a, args.docx_b
    else:
        ap.error("需要 --pdf 与 --docx，或 --docx-a 与 --docx-b")

    for p in (src, dst):
        if not os.path.exists(p):
            print(f"[错误] 文件不存在: {p}", file=sys.stderr)
            return 2

    try:
        r = diff_report(src, dst, args.threshold, args.min_run,
                        args.max_subst, args.min_ctx, args.min_gap, args.top)
    except Exception as e:
        print(f"[错误] 比对失败: {type(e).__name__}: {e}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
    else:
        print(_human(r))
    return 0 if r.get("passed", False) else 1


if __name__ == "__main__":
    sys.exit(main())
