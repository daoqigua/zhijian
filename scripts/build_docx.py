#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf2docx-spec :: build_docx.py  (v4 内容驱动重建模式)
------------------------------------------------------------
与 convert.py 的"保版式"路线相对: 本模式不复制 PDF 坐标, 而是
  1. 逐页双通道解析:
     a. 文本层(span): 正文/标题/题注/表格文字
     b. 矢量路径簇: 本 PDF 的公式是路径字形(get_text 不可见) ——
        路径簇落在文本行带内=行内公式, 独立成簇=显示公式, 按 bbox 裁图
  2. 结构识别: 章节(模式+字号) / 小节 / 伪标题 / 表格(横线网格; 无规则线
     的表按"题注+空档"兜底裁图) / 插图(栅格) / 题注 / 代码框
  3. 按参考模板样式重建: 正文两端对齐+首行缩进, 标题走 Heading 大纲层级,
     公式/题注/图居中 —— 全篇标准排版, 不遗留任何坐标件
适用: 论文/报告类"内容为主、排版从标准"的文档; 保版式需求(简历/海报)
仍走 convert.py。公式为 100% 视觉保真的裁图(不可编辑, v1 已知上限;
Phase 2 可换 LaTeX→OMML)。

用法:
  python build_docx.py --pdf in.pdf --out out.docx [--reference 模板.docx]
"""
import argparse
import json
import os
import re
import sys
import tempfile
from pathlib import Path

import fitz
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt

# =====================================================================
# 分类常量(与 restructure.py 同源的成熟模式)
# =====================================================================
CHAPTER_RE = re.compile(r"^[一二三四五六七八九十]{1,3}\s*、\s*\S{1,20}$")
# 编号后必须跟空白: 不然表格数字单元格 "98.46" 会靠回溯拆成 "98.4"+"6" 冒充小节
SUBSEC_RE = re.compile(r"^\d{1,2}(?:\.\d{1,2})[\s　]+\S.{0,18}$")
SUBSUB_RE = re.compile(r"^\d{1,2}(?:\.\d{1,2}){2}[\s　]+\S.{0,18}$")
CAPTION_RE = re.compile(r"^\s*(图|表|Figure|Table|Fig\.?)\s*\d")
END_PUNCT = "。；！？…"
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
CONTENT_WIDTH_PT = 440
CROP_ZOOM = 3


def _cjk_count(s):
    return sum(1 for ch in s if CJK_RE.match(ch))


def _rect_overlap(a, b):
    return not (a[2] < b[0] or b[2] < a[0] or a[3] < b[1] or b[3] < a[1])


# 行内公式与同行文字之间的最大水平间隙(pt)。行首公式与后续文字通常只隔
# 一个标点宽度; 超过这个值就认为它们不在同一条视觉行上。
_ADJACENT_GAP = 10.0
# 行内公式的高度上限 = 文字行高的倍数。分数/多行对齐的显示公式明显高于
# 一行正文, 不该被拉进行内。
_ADJACENT_H = 1.6
# 同一条视觉行上, 两个路径簇水平间隙小于它就认为属于同一条公式。字形簇
# 归并已在 path_blobs 里按 7/9pt 做过一轮, 这里放宽到 20pt 接住簇间残余。
_CHAIN_GAP = 20.0


def _merge_blobs(blobs, spans, gap=_CHAIN_GAP):
    """同一行内水平相邻、且中间不夹文字的路径簇并成一个 bbox。

    一条公式常被拆成多个簇。不并的话每个簇各裁一张小图: 段落里是几张图
    首尾相接(有接缝), 而且转写清单只认得其中一张, 剩下的仍以图片留在正文
    里 —— 同一条公式一半是公式、一半是图(实测 p17 x121→284 的
    `\\max Z = ...` 就漏成了这样)。

    "中间不夹文字"这条不能省: 同一个视觉行上公式后面常紧跟独立标记
    (p17 的 `s.t.` 就在公式右侧 15pt 处), 只看间隙会把它们并成一条。
    """
    out = []
    for b in sorted(blobs, key=lambda b: b[0]):
        if out:
            g = out[-1]
            if b[0] - g[2] <= gap and not any(
                    s["bbox"][0] >= g[2] - 0.5 and s["bbox"][2] <= b[0] + 0.5
                    and s.get("text", "").strip() for s in spans):
                out[-1] = (g[0], min(g[1], b[1]), max(g[2], b[2]),
                           max(g[3], b[3]))
                continue
        out.append((b[0], b[1], b[2], b[3]))
    return out


def _row_adjacent(b, row, gap=_ADJACENT_GAP):
    """路径簇 b 与文字行 row 是否水平紧邻(纵向已由调用方确认同带)。

    只需要"紧邻", 不需要"重叠"。行内公式排在行首时, 公式右边缘与后续文字
    左边缘之间往往只隔一个标点宽度, 两个 bbox 并不重叠 —— 只用重叠判定会
    把这类行内公式整条漏进显示公式分支, 输出时被当成独立居中段落, 一句
    话被拦腰截成三段(实测 p18 '…整体约束 [公式]）。')。

    返回 "right"(文字在公式右侧, 说明句子在公式之后继续) / "left"(文字在
    公式左侧, 通常是"表达式为："这类引导标签) / "overlap"(水平相交, 交给
    重叠判据) / None(不紧邻)。

    方向必须按**符号**判定, 不能取两个间隙的较小者: 文字在公式右侧时
    d_left 是个很大的负数(两者相距很远), "取小"会把它误判成 left。
    """
    d_right = row["x0"] - b[2]          # >=0: 文字整条在公式右侧
    d_left = b[0] - row["x1"]          # >=0: 文字整条在公式左侧
    if d_right >= 0:
        return "right" if d_right <= gap else None
    if d_left >= 0:
        return "left" if d_left <= gap else None
    return "overlap"


def _point_in(rect, x, y):
    return rect[0] - 2 <= x <= rect[2] + 2 and rect[1] - 2 <= y <= rect[3] + 2


# =====================================================================
# 1. 页面双通道解析
# =====================================================================
# XML 1.0 非法字符: 控制符 + 代理对 + 非字符。老产商(如 Distiller 4.x)的
# 文本层会混入, python-docx 写 <w:t> 时直接 ValueError, 必须在唯一文本入口滤掉
_XML_ILLEGAL = re.compile(r"[\x00-\x1f\x7f\ud800-\udfff\ufffe\uffff]")


def _xml_safe(t):
    return _XML_ILLEGAL.sub("", t)


def page_rows(page):
    """文本行 → 视觉行(y 带内多片段合一, 供行内公式插空)。

    合并的两条硬约束(都是实测教训):
    - 旋转文字(dir 非水平, 45° 营销水印)不参与: 它的 bbox 高达整页,
      y 带重叠判据会被它一杆子捅穿, 把全页行级联并成几个巨行
      (实测 WPS 文档 8 页只剩 14 段的根源)。
    - 跨栏不合并: 左右栏同一 y 的行 x 不重叠。不加这条, 双栏文档的
      左栏标题会并进右栏正文(CNKI 期刊 0 标题的根源), 栏序也全错。
    """
    rows = []
    for b in page.get_text("dict")["blocks"]:
        if b.get("type") != 0:
            continue
        for l in b["lines"]:
            d = l.get("dir") or (1.0, 0.0)
            if abs(d[1]) > 0.1:                  # 旋转/竖排: 装饰, 不是正文行
                continue
            spans = []
            for s in l["spans"]:
                t = s["text"]
                if not t:
                    continue
                clean = _xml_safe(t)
                if clean != t:
                    if not clean:
                        continue
                    s = {**s, "text": clean}
                spans.append(s)
            if not spans or not "".join(s["text"] for s in spans).strip():
                continue
            x0, y0, x1, y1 = l["bbox"]
            rows.append({"spans": spans, "text": "".join(s["text"] for s in spans),
                         "bbox": (x0, y0, x1, y1), "x0": x0, "x1": x1,
                         "y0": y0, "y1": y1,
                         "size": max(s["size"] for s in spans if s["text"].strip())})
    # y 带合并(同行多片段)
    rows.sort(key=lambda r: (r["y0"], r["x0"]))
    merged = []
    for r in rows:
        hit = None
        for m in merged:
            # x 必须重叠(容 8pt 同行碎片间隙): 左右栏同一 y 的行不合并
            if m["x1"] < r["x0"] - 8 or r["x1"] < m["x0"] - 8:
                continue
            # y 判据只比**上一条并进来的行自己的 y 带**(m["_band"]), 不是
            # 并完之后的累积带, 且要求两条带**真实重叠**(间隙 <0 而不是
            # 旧的"容 1pt 贴边也算")。两个修正治的是同一个级联: 正文
            # 行距常常只比 bbox 高大 1pt 不到(Attention 摘要行距 10.9pt
            # / bbox 高 10.1pt, 间隙 0.8pt), 旧的 -1 容差让相邻两行判
            # 重叠 → 并成一行; 累积带再向下生长, 下一行到带底恰好差
            # 0.2pt 又判重叠 → 整段 11 行级联并成一行 114 个 span, 段落
            # 再按 x 排序输出, 整段乱序且丢字(实测摘要与作者块)。
            ly0, ly1 = m["_band"]
            if abs(ly0 - r["y0"]) < 3 or not (ly1 < r["y0"] or r["y1"] < ly0):
                hit = m
                break
        if hit:
            hit["spans"].extend(r["spans"])
            hit["spans"].sort(key=lambda s: s["bbox"][0])
            hit["text"] += r["text"]
            hit["x0"] = min(hit["x0"], r["x0"]); hit["x1"] = max(hit["x1"], r["x1"])
            hit["y0"] = min(hit["y0"], r["y0"]); hit["y1"] = max(hit["y1"], r["y1"])
            hit["bbox"] = (hit["x0"], hit["y0"], hit["x1"], hit["y1"])
            hit["size"] = max(hit["size"], r["size"])
            hit["_band"] = (min(ly0, r["y0"]), max(ly1, r["y1"]))
        else:
            r["_band"] = (r["y0"], r["y1"])
            merged.append(dict(r))
    for m in merged:
        m.pop("_band", None)
        m["text"] = m["text"].strip()
    return [m for m in merged if m["text"]]


def h_rules(page):
    """横线(共线相邻线段合并成整线): [(y, x0, x1)]"""
    raw = []
    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] == "re":
                r = it[1]
                if r.height <= 3.0 and r.width >= 30:
                    raw.append((r.y0, r.x0, r.x1))
            elif it[0] == "l":
                p1, p2 = it[1], it[2]
                if abs(p1.y - p2.y) <= 1.5 and abs(p1.x - p2.x) >= 30:
                    raw.append((p1.y, min(p1.x, p2.x), max(p1.x, p2.x)))
    raw.sort(key=lambda r: (round(r[0], 1), r[1]))
    merged = []
    for y, x0, x1 in raw:
        if merged and abs(merged[-1][0] - y) <= 1.5 and x0 - merged[-1][2] < 25:
            m = merged[-1]
            merged[-1] = (m[0], m[1], max(m[2], x1))
        else:
            merged.append((y, x0, x1))
    return merged


def v_rules(page, x0, x1, y_top, y_bot):
    """竖线(与 h_rules 对偶): 区域内贯穿表带的竖线段 [(x, y0, y1)],
    供网格表(Excel 打印全框线)的权威列界。"""
    raw = []
    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] == "re":
                r = it[1]
                if r.width <= 3.0 and r.height >= 20:
                    raw.append((r.x0, r.y0, r.y1))
            elif it[0] == "l":
                p1, p2 = it[1], it[2]
                if abs(p1.x - p2.x) <= 1.5 and abs(p1.y - p2.y) >= 20:
                    raw.append((p1.x, min(p1.y, p2.y), max(p1.y, p2.y)))
    raw = [v for v in raw
           if x0 - 3 <= v[0] <= x1 + 3 and v[2] > y_top + 3 and v[1] < y_bot - 3]
    raw.sort(key=lambda v: (round(v[0], 1), v[1]))
    merged = []
    for x, y0, y1 in raw:
        if merged and abs(merged[-1][0] - x) <= 1.5 \
                and y0 - merged[-1][2] < 25:
            m = merged[-1]
            merged[-1] = (m[0], m[1], max(m[2], y1))
        else:
            merged.append((x, y0, y1))
    return merged


def _mode_edge(vals, hi=False):
    """行左/右缘的众数(1pt 桶)。两端对齐的排版里, 撑满的行左/右缘必然
    重复出现在同一 x 上, 众数比 min/max 抗噪 —— 一条页眉短行(x0=57)会把
    min 拉离真实正文边距 37pt, 让每条顶格续行都被误判成缩进新段
    (CNKI p1 一行一段的根源)。平局取更外侧(左缘取小/右缘取大),
    与旧 min/max 行为对齐。"""
    if not vals:
        return None
    cnt = {}
    for v in vals:
        b = round(v)
        cnt[b] = cnt.get(b, 0) + 1
    best = max(cnt.items(), key=lambda kv: (kv[1], kv[0] if hi else -kv[0]))
    return float(best[0])


def _row_is_long_body(row):
    t = row["text"].strip()
    return _cjk_count(t) >= 10 and len(t) >= 16


def _row_is_data(row):
    """表格数据行: ≥3 个 x 簇(间隙 >12pt)。"""
    spans = sorted((s for s in row["spans"] if s["text"].strip()),
                   key=lambda s: s["bbox"][0])
    if len(spans) < 2:
        return False
    gaps, clusters = [], 1
    for a, b in zip(spans, spans[1:]):
        if b["bbox"][0] - a["bbox"][2] > 12:
            clusters += 1
    return clusters >= 3


_CODE_DX = 5.0            # 同一代码块的行, 左边距最大允许漂移
_CODE_HINT = re.compile(
    r"(^\s*#)|(\bfor\b)|(\bwhile\b)|(\bdef\b)|(\bimport\b)|(\bprint\()"
    r"|(\w+\s*=\s*[-\d'\"])|(\w+\s*=\s*$)|\bLp\w+\b|(\[\s*['\"])|(;)"
    r"|(\}\s*$)|(\)\s*$)|(\bdict\(|\.append\(|range\()")


def _looks_like_code(row):
    """像代码的行: 命中代码记号, 且中文字符占比不高(挡掉散文)。

    守卫用"中文字符占比"而不是标点数: 代码里的中文注释本来就带
    全角标点和括号("v = 300  # 缺口惩罚单价（元/m³，..."), 按标点判会漏。
    数学字体行(CMMI/CambriaMath)永远不是代码 —— 公式里 `x = 1` 这类记号
    会命中 \\CODE_HINT, 彩色公式框会被误并成代码区。
    """
    if _is_math_row(row):
        return False
    t = row["text"].strip()
    if not t or not _CODE_HINT.search(t):
        return False
    if t.startswith("#"):            # 注释行: 整行都是中文也合法
        return True
    return _cjk_count(t) < 0.55 * len(t)


_CODE_LABEL = re.compile(r"^问题[一二三四]代码$")


def _grow_code_edge(outward, lx, bbox, top):
    """把代码框沿 top(True=上边 / False=下边) 往外吞并代码行。

    outward 是候选行, 已按"由近及远"排好序。折行的注释尾巴(本身不含
    代码记号)只要下一行又是代码就算框内, 否则会漏成正文。
    """
    y_edge = bbox[1] if top else bbox[3]
    k = 0
    while k < len(outward):
        r = outward[k]
        if ((y_edge - r["y1"]) if top else (r["y0"] - y_edge)) > 30:
            break
        t = r["text"].strip()
        if not t:
            k += 1
            continue
        # "问题N代码"是块标签(并块时也是边界), 任何情况下都不并进去
        if _CODE_LABEL.match(t):
            break
        if abs(r["x0"] - lx) > _CODE_DX:         # 左边距对不上就不是同一块
            break
        if not _looks_like_code(r):
            nxt = outward[k + 1] if k + 1 < len(outward) else None
            if not (nxt is not None
                    and not t.endswith("。")
                    and nxt["y0"] - r["y1"] <= 30
                    and abs(nxt["x0"] - lx) <= _CODE_DX
                    and _looks_like_code(nxt)):
                break
        if top:
            bbox = (bbox[0], r["y0"] - 2, bbox[2], bbox[3])
            y_edge = r["y0"] - 2
        else:
            bbox = (bbox[0], bbox[1], bbox[2], r["y1"] + 2)
            y_edge = r["y1"] + 2
        k += 1
    return bbox


def _extend_code_ends(regions, rows):
    """把代码框往上/下扩, 吃掉框外"还没被着色"的代码行。

    框是按彩色 span 聚出来的, 于是一页开头/结尾那几行纯黑代码落在框外,
    会被当成正文段落(两端对齐 + 宋体), 好几条语句挤成一行, 观感很差。
    """
    by_y = sorted(rows, key=lambda r: r["y0"])
    for g in regions:
        bb = g["bbox"]
        lx = bb[0] + 4          # 去掉建框时的人为 -4 padding
        # 必须从"紧挨框边"的行往外走, 不能从页面顶行往下扫:
        # 后者第一眼看到的是几十行之外的行, 会被间隙判据直接截断。
        bb = _grow_code_edge(list(reversed([r for r in by_y if r["y1"] <= bb[1] + 1])),
                             lx, bb, True)
        g["bbox"] = _grow_code_edge([r for r in by_y if r["y0"] >= bb[3] - 1],
                                    lx, bb, False)
    return regions


def detect_code_regions(page, rows):
    """代码框 = 彩色 span(语法高亮)占比 ≥0.5 的行聚类(近邻并块,
    "问题N代码"标签行是块边界), 再向上吃掉未着色的代码行。"""
    colored = [r for r in rows if r["spans"] and
               sum(1 for s in r["spans"] if s.get("color", 0)) / len(r["spans"]) >= 0.5]
    colored.sort(key=lambda r: r["y0"])
    regions = []
    for r in colored:
        # 双栏页: 左右栏的彩色行不能跨栏链成一块, y 相邻还须 x 有重叠
        if regions and r["y0"] - regions[-1]["bbox"][3] < 40 \
                and r["x0"] < regions[-1]["bbox"][2] + 20 \
                and regions[-1]["bbox"][0] < r["x1"] + 20:
            g = regions[-1]
            g["bbox"] = (min(g["bbox"][0], r["x0"] - 4), g["bbox"][1],
                         max(g["bbox"][2], r["x1"] + 4), max(g["bbox"][3], r["y1"] + 2))
        else:
            regions.append({"type": "code", "page": page.number,
                            "bbox": (r["x0"] - 4, r["y0"] - 2, r["x1"] + 4, r["y1"] + 2)})
    # 近邻并块(间隙 <130 且 x 有重叠且中间无"问题N代码"标签行)
    merged = []
    for g in regions:
        if merged:
            prev = merged[-1]
            gap_rows = [r for r in rows if prev["bbox"][3] < r["y0"] < g["bbox"][1]]
            has_label = any(re.match(r"^问题[一二三四]代码$", r["text"].strip())
                            for r in gap_rows)
            if g["bbox"][1] - prev["bbox"][3] < 130 and not has_label \
                    and g["bbox"][0] < prev["bbox"][2] \
                    and prev["bbox"][0] < g["bbox"][2]:
                prev["bbox"] = (min(prev["bbox"][0], g["bbox"][0]), prev["bbox"][1],
                                max(prev["bbox"][2], g["bbox"][2]),
                                max(prev["bbox"][3], g["bbox"][3]))
                continue
        merged.append(g)
    # 代码框里至少 40% 的非空行得"像代码": 彩色 span 只是语法高亮的信号,
    # 两栏排版的高亮公式栏(整栏彩色行链式并块)不是代码, 不挡会把整栏
    # 内容塞进 Consolas 单元格
    out_regions = []
    for g in _extend_code_ends([g for g in merged if g["bbox"][3] - g["bbox"][1] > 60], rows):
        inner = [r for r in rows if r["text"].strip()
                 and _point_in(g["bbox"], (r["x0"] + r["x1"]) / 2, r["y0"] + 1)]
        if inner and sum(1 for r in inner if _looks_like_code(r)) >= 0.4 * len(inner):
            out_regions.append(g)
    return out_regions


def _band_is_prose(band_rows):
    """行带是否"连续散文"(→ 表格边界): 任一行 span 间隙都小(≤25pt)的连续
    长句, 或单 span 长句。表格行是离散列簇, 间隙大。

    英文扩展实测是死路(2026-10-01): 英文论文的表格行与正文行在行级信号
    上不可区分 —— IEEE 表行就是单 span 长英文行(7 个空格), 按空格数放行
    会把唯一真表拆没; 要求 ≥2 行才认, 又会误拆"两条目行/带"并复活巨型
    区域。散文拆分保持 CJK-only, 英文文档的表图混排交给区域仲裁
    (_region_is_vector_figure)按笔画簇兜底。"""
    if not band_rows:
        return False
    for row in band_rows:
        spans = sorted((s for s in row["spans"] if s["text"].strip()),
                       key=lambda s: s["bbox"][0])
        t = row["text"].strip()
        if len(spans) >= 2:
            maxgap = max(spans[i + 1]["bbox"][0] - spans[i]["bbox"][2]
                         for i in range(len(spans) - 1))
            if maxgap <= 25 and _cjk_count(t) >= 10 and len(t) >= 16:
                return True
        elif _cjk_count(t) >= 10 and len(t) >= 16:
            return True
    return False


def _rule_segs(page, ry_top, ry_bot):
    """区域内全部横线段 (y, x0, x1) (h_rules 合并后仍按段保留)。"""
    return [(r.y0, r.x0, r.x1) for d in page.get_drawings()
            for r in [d["rect"]]
            if ry_top - 2 <= r.y0 <= ry_bot + 2 and r.height <= 3.0]


# 区域切分的空档宽度: h_rules 自己把同 y 段间隙 <25pt 并成一条线, 所以
# 区域内幸存的 ≥22pt 无横线竖条不是"同一条线的间隙", 是真没有线 ——
# 左右并排的两张表/表+图残片之间(ResNet p11 实测 25~29pt)
_GUTTER_W = 22.0


def _split_at_gutters(page, region):
    """区域内部存在整条无横线段竖向空档时左右切分。

    y 分组会把横线 y 对齐的左右两张真表(或表+图残片)归成一个区域:
    它们的横线各自止于自己的边界, 空档里没有任何横线段; 而一张真表的
    横线必然跨过自己的列距(区域 x 范围就是横线撑出来的), 不可能有这种
    空档。只按横线判, 不看内容 —— 内容会跨空档的正是要拆开的场景。
    任一块 <3 条横线(不成表)则放弃切分, 保持原区域。"""
    segs = _rule_segs(page, region["rules_y"][0], region["rules_y"][-1])
    x0, x1 = region["x0"], region["x1"]
    w = int(x1 - x0)
    if w <= 2 * 8 + _GUTTER_W or not segs:
        return [region]
    cov = bytearray(w + 1)
    for _, sx0, sx1 in segs:
        for i in range(max(0, int(sx0 - x0)), min(w, int(sx1 - x0)) + 1):
            cov[i] = 1
    strips, run = [], None
    for i in range(8, w - 7):
        if not cov[i]:
            run = [i, i] if run is None else [run[0], i]
        elif run is not None:
            if run[1] - run[0] + 1 >= _GUTTER_W:
                strips.append(run)
            run = None
    if run is not None and run[1] - run[0] + 1 >= _GUTTER_W:
        strips.append(run)
    if not strips:
        return [region]
    # 切点 = 空档中线; 每块的横线 = 落进该 x 范围的线段
    cuts = [x0] + [x0 + (s[0] + s[1]) / 2 for s in strips] + [x1]
    pieces = []
    for a, b in zip(cuts, cuts[1:]):
        segs_p = [(y, sx0, sx1) for y, sx0, sx1 in segs
                  if sx1 > a + 2 and sx0 < b - 2]
        ys = []
        for y, _, _ in sorted(segs_p):
            if not ys or y - ys[-1] > 1.5:
                ys.append(y)
        if len(ys) < 3:
            return [region]                  # 有块不成表 → 放弃整次切分
        px0 = min(sx0 for _, sx0, _ in segs_p)
        px1 = max(sx1 for _, _, sx1 in segs_p)
        pieces.append({"type": "table",
                       "bbox": (px0 - 4, ys[0] - 2, px1 + 4, ys[-1] + 2),
                       "rules_y": ys, "x0": px0, "x1": px1,
                       "page": region["page"]})
    return pieces


def _region_has_body_text(tab, rows):
    """区域内部是否有 ≥2 行"正文特征"的文本行(长行/多空格/多 CJK)。

    仲裁和框图裁图都会把区域整块变成图片、吞掉框内文本行 —— 区域里
    若有正文(ResNet p4/p7 的表图链式区域夹着正文段), 转图就是丢正文,
    必须放弃。图内的刻度/图例/框图标签都是短行, 不会误触。"""
    ry0, ry1 = tab["rules_y"][0], tab["rules_y"][-1]
    inner = [r for r in rows
             if ry0 + 2 < r["y0"] < ry1 - 2
             and r["x0"] >= tab["x0"] - 6 and r["x1"] <= tab["x1"] + 8]
    body = [r for r in inner
            if len(r["text"].strip()) > 40 or r["text"].count(" ") >= 6
            or _cjk_count(r["text"]) >= 20]
    return len(body) >= 2


def _region_is_vector_figure(tab, rows, blobs):
    """表格区域内部有罩住大半区域的单一大笔画簇、簇内含 ≥3 行文本
    → 矢量图(坐标曲线/流程框图), 不是表, 让位给 figure 整体裁图。

    真表的笔画是格内公式的离散小簇, 拼不出罩表大簇; 表格底纹框被
    _wraps_text_row 滤掉后不会参与成簇(CNKI 表全是纯文本, 零笔画)。
    必须在 blob 检测把表格区域排除掉**之前**仲裁, 否则图内笔画永远
    看不到(ResNet 图4 实测)。区域里夹着 ≥2 行正文特征文本时不仲裁
    (_region_has_body_text) —— 转图会吞正文。"""
    if _region_has_body_text(tab, rows):
        return False
    w = tab["x1"] - tab["x0"]
    h = tab["rules_y"][-1] - tab["rules_y"][0]
    if w <= 0 or h <= 0:
        return False
    inner_rows = [r for r in rows
                  if tab["rules_y"][0] + 2 < r["y0"] < tab["rules_y"][-1] - 2
                  and r["x0"] >= tab["x0"] - 6 and r["x1"] <= tab["x1"] + 8]
    if len(inner_rows) < 3:
        return False
    for b in blobs:
        if b[2] - b[0] < 0.6 * w or b[3] - b[1] < 0.5 * h:
            continue
        cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        if not (tab["x0"] - 2 <= cx <= tab["x1"] + 2
                and tab["rules_y"][0] - 2 <= cy <= tab["rules_y"][-1] + 2):
            continue
        inner = [r for r in inner_rows
                 if _point_in(b, (r["x0"] + r["x1"]) / 2,
                              (r["y0"] + r["y1"]) / 2)]
        if len(inner) >= 3:
            return True
    return False


def detect_tables(page, rows, code_regions=()):
    """横线网格表: 共线合并横线 → 按 y 走组; 行带是"连续散文"处切界;
    落在代码区内的横线忽略。同 y 签名的左右并排表合并。"""
    rules = [r for r in h_rules(page)
             if not any(_point_in(c["bbox"], (r[1] + r[2]) / 2, r[0]) for c in code_regions)]
    if len(rules) < 3:
        return []
    tables, cur = [], [rules[0]]
    for r in rules[1:]:
        band = [rr for rr in rows if cur[-1][0] + 2 < rr["y0"] < r[0] - 2]
        # 散文投票只算与当前线组 x 范围重叠的行: 双栏页左右栏共享 y 带,
        # 右栏表格的表头带/数据带里混着的左栏正文行会把线组拦腰切断
        # (CNKI 表1 实测: 3 条线永远凑不齐, 整表塌平成流水正文)。
        # 按行中心点落进线组 x 范围(±10pt)计。
        gx0 = min(rr[1] for rr in cur)
        gx1 = max(rr[2] for rr in cur)
        band = [rr for rr in band
                if gx0 - 10 <= (rr["x0"] + rr["x1"]) / 2 <= gx1 + 10]
        if _band_is_prose(band):
            if len(cur) >= 3:
                tables.append(cur)
            cur = [r]
        else:
            cur.append(r)
    if len(cur) >= 3:
        tables.append(cur)

    out = []
    for g in tables:
        x0 = min(r[1] for r in g); x1 = max(r[2] for r in g)
        # 贴着结构线外侧的内容轨: 三线表的顶/底线常常不罩住首列(年份列
        # x 312..328, 结构线从 333.6 起 —— CNKI 表1 实测, 整列漏成正文)。
        # 线带内有 ≥3 行内容整体落在距线 32pt 的外侧条里 → 并进表宽。
        # 左栏正文 x0≈90 远在条外, 不会被吸。
        y_top, y_bot = g[0][0], g[-1][0]
        left = [rr for rr in rows if y_top + 2 < rr["y0"] < y_bot - 2
                and x0 - 32 <= rr["x0"] < x0 - 2 and rr["x1"] < x0]
        if len(left) >= 3:
            x0 = min(rr["x0"] for rr in left)
        right = [rr for rr in rows if y_top + 2 < rr["y0"] < y_bot - 2
                 and x1 + 2 < rr["x1"] <= x1 + 32 and rr["x0"] > x1]
        if len(right) >= 3:
            x1 = max(rr["x1"] for rr in right)
        out.append({"type": "table", "bbox": (x0 - 4, g[0][0] - 2, x1 + 4, g[-1][0] + 2),
                    "rules_y": [r[0] for r in g], "x0": x0, "x1": x1,
                    "page": page.number})
    # 同 y 签名的左右并排表合并
    merged = []
    for t in out:
        hit = next((m for m in merged if m["rules_y"] == t["rules_y"]
                    and not _rect_overlap(m["bbox"], t["bbox"])), None)
        if hit:
            hit["bbox"] = (min(hit["bbox"][0], t["bbox"][0]), hit["bbox"][1],
                           max(hit["bbox"][2], t["bbox"][2]), hit["bbox"][3])
            hit["x0"] = min(hit["x0"], t["x0"]); hit["x1"] = max(hit["x1"], t["x1"])
        else:
            merged.append(t)
    # 横线 y 对齐的左右真表/表+图残片 → 按无横线空档切开
    return [piece for t in merged for piece in _split_at_gutters(page, t)]


# 框图表判别: 真表要么横线少(booktabs 顶/底/中线), 要么有横贯全区域的
# 满宽线(表格的顶/底线); 而"18+ 条横线行且没有一条满宽"只可能是盒子
# 堆叠的示意图/流程图 —— 它们的边线各宽各的, 永远拼不出一条满宽线
# (ResNet p4: 29 条线行最大覆盖 0.89, p7: 40 条 0.75; 全套件真表要么
# 线行 <18 要么覆盖 =1.00, 含只有 13% 碎线段的 IEEE 表 —— 碎线归碎线,
# 数量少就不碰)。
_DIAGRAM_MIN_RULES = 18
_DIAGRAM_FULL_COV = 0.95


def _is_diagram_table(page, tab):
    """横线行多且无满宽线行 → 框图被当成了表, 应整块裁图。"""
    segs = [(y, sx0, sx1)
            for y, sx0, sx1 in _rule_segs(page, tab["rules_y"][0],
                                          tab["rules_y"][-1])
            if sx1 > tab["x0"] + 2 and sx0 < tab["x1"] - 2]
    if not segs:
        return False
    ys = []
    for y, _, _ in sorted(segs):
        if not ys or y - ys[-1] > 1.5:
            ys.append(y)
    if len(ys) < _DIAGRAM_MIN_RULES:
        return False
    w = int(tab["x1"] - tab["x0"])
    if w <= 0:
        return False
    for ry in ys:
        cov = bytearray(w + 1)
        for y, sx0, sx1 in segs:
            if abs(y - ry) <= 1.5:
                for i in range(max(0, int(sx0 - tab["x0"])),
                               min(w, int(sx1 - tab["x0"])) + 1):
                    cov[i] = 1
        if sum(cov) >= _DIAGRAM_FULL_COV * w:
            return False
    return True


_STRAY_RULE_FAR = 120.0
_STRAY_RULE_MIN = 3


def _trim_stray_rules(ys):
    """剪掉远离规则主体的孤立端点线。

    横线分组只看"连续散文处切界", 一条落在两页正文之间的孤立横线
    (栏底的分隔线/另一块图的边框)会把整组区域从 y=79 拉到 y=664,
    区域随即吞掉整栏正文(ResNet p5/p6 实测), 行聚类再准也救不回来。
    判据是**孤立端点**: 端点线与次端点线相距 >120pt 且剩余线数仍 ≥3。
    只在区域已判"不成表"时调用(见 assemble), 真表一律不碰 ——
    ResNet p4 的整页大表(18 条线, 610pt 高)是货真价实的表 1。
    """
    ys = sorted({round(v, 1) for v in ys})
    ys = [v for i, v in enumerate(ys) if i == 0 or v - ys[i - 1] > 0.5]
    while len(ys) > _STRAY_RULE_MIN:
        if ys[-1] - ys[-2] > _STRAY_RULE_FAR and len(ys) - 1 >= _STRAY_RULE_MIN:
            ys = ys[:-1]
            continue
        if ys[1] - ys[0] > _STRAY_RULE_FAR and len(ys) - 1 >= _STRAY_RULE_MIN:
            ys = ys[1:]
            continue
        break
    return ys


# 公式碎片闸门: 单元格里算子字符(= ′ ∗ Greek…)占比 ≥0.25 且 CJK 词
# 占比 ≤0.2 → 这不是表, 是被分数线横线切成格子的公式堆。
# 阈值是 12 份批测全量成表区域量出来的分离度:
#   碎片堆: IEEE p3=0.71 / 考研 p0=0.29 / p15=0.32 / p19=0.33(cjk 均 ≤0.16)
#   真表上界: 含 φ 变量的 latex 表 0.18 / 纯数据表 ≤0.12 / cjk 表 ≥0.45
# 故意不把 × √ 计入算子 —— ResNet 表1 "7×7, 64"、latex 表 "√低" 是真内容。
_FRAG_OP_RATIO = 0.25
_FRAG_CJK_RATIO = 0.20
_FRAG_OP_RE = re.compile(r"[=′∗∼≤≥±∑∫µαβγδφψΩΣΦΛθελμπσρχωΔ]")


def _fragment_ratios(trows):
    """(算子占比, cjk占比, 非空格数, 内容预览) —— 闸门触发留痕用。"""
    texts = []
    for r in trows:
        for c in r:
            if isinstance(c, list):
                t = "".join(p for k, p in c if k == "text").strip()
            elif isinstance(c, str):
                t = c.strip()
            else:
                t = ""
            if t:
                texts.append(t)
    n = len(texts)
    if not n:
        return 0.0, 0.0, 0, ""
    op = sum(1 for t in texts if _FRAG_OP_RE.search(t))
    cjk = sum(1 for t in texts
              if len(re.findall(r"[\u4e00-\u9fff]", t)) >= 2)
    return (op / n, cjk / n, n,
            " ".join(t[:10] for t in texts[:4])[:44])


def _is_fragment_table(trows):
    """成表门槛(solid≥2)拦不住"行有形、列无骨"的公式碎片堆 —— 它们恰好
    凑得出 2 个内容格。碎片堆与真表统一处理: 碎片堆回落公式裁图(与其他
    不成表区域同一条路), 真表照发。"""
    op, cjk, n, _ = _fragment_ratios(trows)
    return n > 0 and op >= _FRAG_OP_RATIO and cjk <= _FRAG_CJK_RATIO


def _band_is_body(rows, y0, y1, x0, x1):
    """远端孤线与规则主体之间的带是不是正文。

    两个信号(2026-10-02 实测双向教训):
    - 格子行: 表行是格子, 同一行相邻 span 之间有 ≥14pt 格间隙; 正文行
      词间隙 ~5pt 连成一串。但有反例: CNKI 表3 的"行"是逐格碎片(一行
      只装相邻 1-2 格), 格子行计数 = 0 —— 单靠它会把数据带当正文。
    - 行密度: 带 325 行 / 41 个行距 ≈ 8 行/行距, 是并排格子的密度; 正文
      带每行距 ≤1~2 行。CNKI 7.9 vs Attention 0.23, 中间是空的。
    格子行 <2 且密度 <2.5 → 正文, 剪掉孤线放行(Attention p7: 表下
    465pt 分隔线把 9 行正文圈进表); 否则是表的延续, 不许剪。"""
    tab_like = 0
    n = 0
    for r in rows:
        if not (y0 + 2 < r["y0"] < y1 - 2):
            continue
        if r["x0"] < x0 - 6 or r["x1"] > x1 + 8:
            continue
        n += 1
        sp = sorted((s["bbox"][0], s["bbox"][2]) for s in r["spans"]
                    if s["text"].strip())
        if any(sp[i][0] - sp[i - 1][1] >= 14 for i in range(1, len(sp))):
            tab_like += 1
    density = n / max(1.0, (y1 - y0) / 12.0)
    return tab_like < 2 and density < 2.5


def detect_frames(page, exclude):
    frames = []
    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] != "re":
                continue
            r = it[1]
            if r.height >= 100 and r.width >= 200:
                rect = (r.x0, r.y0, r.x1, r.y1)
                if any(_rect_overlap(rect, e) for e in exclude):
                    continue
                if any(_rect_overlap(rect, f["bbox"]) for f in frames):
                    continue
                frames.append({"bbox": rect, "page": page.number})
    return frames


def path_blobs(page, exclude_rects):
    """矢量路径簇(公式字形): 路径 rect 两轴间隙 <7/9pt 归并。"""
    rects = []
    pw = page.rect.width
    for d in page.get_drawings():
        r = d["rect"]
        if r.width > pw * 0.92:                      # 通页装饰线
            continue
        if r.height < 3 and r.width > 60:            # 横线(表格规则已另处理)
            continue
        if r.width < 3 and r.height > 30:            # 竖线
            continue
        if r.width < 1 and r.height < 1:             # 噪点
            continue
        rect = (r.x0, r.y0, r.x1, r.y1)
        if any(_rect_overlap(rect, e) for e in exclude_rects):
            continue
        rects.append(rect)
    if not rects:
        return []
    rects.sort(key=lambda r: (r[1], r[0]))
    blobs = []
    for r in rects:
        hit = None
        for b in blobs:
            gx = min(b[2], r[2]) - max(b[0], r[0])
            gy = min(b[3], r[3]) - max(b[1], r[1])
            if gx > -7 and gy > -9:
                hit = b
                break
        if hit:
            hit[0] = min(hit[0], r[0]); hit[1] = min(hit[1], r[1])
            hit[2] = max(hit[2], r[2]); hit[3] = max(hit[3], r[3])
        else:
            blobs.append(list(r))
    # 两轮归并(合并后可能邻接)
    for _ in range(2):
        out = []
        for b in blobs:
            hit = None
            for o in out:
                gx = min(o[2], b[2]) - max(o[0], b[0])
                gy = min(o[3], b[3]) - max(o[1], b[1])
                if gx > -7 and gy > -9:
                    hit = o
                    break
            if hit:
                hit[0] = min(hit[0], b[0]); hit[1] = min(hit[1], b[1])
                hit[2] = max(hit[2], b[2]); hit[3] = max(hit[3], b[3])
            else:
                out.append(b)
        blobs = out
    return [b for b in blobs if b[2] - b[0] >= 3 and b[3] - b[1] >= 3]


# =====================================================================
# 1.5 文本层公式检测(LaTeX 的 CMMI/CMSY、Word/WPS 的 CambriaMath —— 公式
# 有文字层, 不同于 source.pdf 类的路径字形。不检测就会按 span 顺序摊平,
# 分数/上下标全部散架; 检测后与路径公式走同一条裁图/转写管线)
# =====================================================================
# 强数学字体: 只在数学模式出现。CMR/LMRoman 是正文罗马体不算, 否则整页
# 英文摘要都会被当成公式; 但公式里的上下标小号数字(CMR8)靠几何包含进区域。
_MATH_FONT_RE = re.compile(r"CMMI|CMSY|CMEX|CMBSY|MSAM|MSBM|esint|math", re.I)
# Symbol 类弱数学字体的单字符多半是项目符号(•●), 不是公式
_BULLET_CHARS = set("•●◆■▲►▶·○□◇")


def _span_is_math(s):
    t = s.get("text", "")
    if len(t.strip()) == 1 and t.strip() in _BULLET_CHARS:
        return False
    return bool(_MATH_FONT_RE.search(s.get("font", "")))


def _row_math_stats(row):
    strong = tot = cjk = 0
    for s in row["spans"]:
        t = s["text"]
        tot += len(t)
        cjk += _cjk_count(t)
        if _span_is_math(s):
            strong += len(t)
    return strong, tot, cjk


def _is_math_row(row):
    """数学字符主导的整行(纯公式行)。中文 ≤3: 带 4 个以上中文的行是
    "句子+公式"混合行, 整行裁图会把中文也裁进去, 应走行内通道保住中文。"""
    strong, tot, cjk = _row_math_stats(row)
    return tot > 0 and strong >= 3 and strong / tot >= 0.35 and cjk <= 3


def _is_tiny_math_row(row):
    """微型行: 积分上下限(`a`/`k=0`/`+∞`)被 y 带切出来的独立小行。"""
    t = row["text"].strip()
    return 0 < len(t) <= 6 and _cjk_count(t) == 0


def _span_in_rect(sb, rect, frac=0.8):
    """span bbox 是否基本落在 rect 里(用于行内公式的文字抑制)。"""
    ow = min(sb[2], rect[2]) - max(sb[0], rect[0])
    oh = min(sb[3], rect[3]) - max(sb[1], rect[1])
    if ow <= 0 or oh <= 0:
        return False
    w, h = sb[2] - sb[0], sb[3] - sb[1]
    return (w <= 0 or ow >= frac * w) and (h <= 0 or oh >= frac * h)


def _run_is_complex(grp, row_size):
    """行内数学连串是否"有结构, 值得裁图"。

    简单行内公式(单个 f(x)、x→)文本层提取本来就是可读的, 裁成图反而
    更差(不可搜索、撑爆媒体数); 真正裁的是带结构的: 有上下标(多字号)、
    大算子(CMEX/esint)、多 span 叠加、够宽或够长的算式。
    """
    if len(grp) >= 3:
        return True
    if any(re.search(r"CMEX|esint", s.get("font", ""), re.I) for s in grp):
        return True
    if len({round(s["size"], 1) for s in grp}) >= 2:      # 有上下标
        return True
    chars = sum(len(s["text"].replace(" ", "")) for s in grp)
    width = max(s["bbox"][2] for s in grp) - min(s["bbox"][0] for s in grp)
    return chars >= 6 or width >= 36


def detect_text_math(rows, exclude_rects):
    """文本层公式检测 → (显示式区域, 行内区域{行id: [reg]}, 被显示式占的行id)。

    显示式 = 数学主导行; 纵向相邻的数学行(分数线/积分限拆出来的上下排)并成
    一个区域, 相邻的微型行一并吸收(向前也要: `ˆ +∞` 在积分行上方)。
    行内 = 非显示行里连续的数学 span 连串; 检测覆盖**所有**未占用的行
    (含标题/题注行 —— 实测积分号 `ˆ x` 就长在标题行尾巴上)。
    """
    def excluded(row):
        cx, cy = (row["x0"] + row["x1"]) / 2, row["y0"] + 1
        return any(_point_in(bb, cx, cy) for bb in exclude_rects)

    cand = [r for r in rows if not excluded(r)]
    display, tm_rows = [], set()
    i = 0
    while i < len(cand):
        r = cand[i]
        i += 1
        if not _is_math_row(r):
            continue
        region_spans = [s for s in r["spans"] if s["text"].strip()]
        members = [r]
        bbox = [r["x0"], r["y0"], r["x1"], r["y1"]]
        last = r
        while i < len(cand):
            nxt = cand[i]
            gap = nxt["y0"] - last["y1"]
            # 16pt 与路径公式 display_groups 的相邻合并语义一致: 行带含
            # 上伸/下降部, 相邻两行公式带间隙只有 2-5pt, 和分数线堆叠
            # 分不开 —— 连排公式本来就整块转写(latex_rows_to_omml 按多行)
            if (_is_math_row(nxt) or _is_tiny_math_row(nxt)) and gap < 16:
                members.append(nxt)
                region_spans.extend(s for s in nxt["spans"]
                                    if s["text"].strip())
                bbox = [min(bbox[0], nxt["x0"]), min(bbox[1], nxt["y0"]),
                        max(bbox[2], nxt["x1"]), max(bbox[3], nxt["y1"])]
                last = nxt
                i += 1
            else:
                break
        # 向前吸收微型行(积分上限在 ∫ 行上方)
        j = cand.index(r) - 1
        while j >= 0 and _is_tiny_math_row(cand[j]) \
                and r["y0"] - cand[j]["y1"] < 16:
            bbox[1] = min(bbox[1], cand[j]["y0"])
            region_spans.extend(s for s in cand[j]["spans"]
                                if s["text"].strip())
            tm_rows.add(id(cand[j]))
            j -= 1
        for m in members:
            tm_rows.add(id(m))
        # spans 随区域带出: math_evidence 证据链(分数线五重证据 → 原生
        # OMML)在 emit 现场用, 拿不到 span 就只能裁图
        display.append({"bbox": tuple(bbox), "spans": region_spans})

    inline = {}
    for r in cand:
        if id(r) in tm_rows:
            continue
        spans = sorted((s for s in r["spans"] if s["text"].strip()),
                       key=lambda s: s["bbox"][0])
        row_size = r["size"]
        regs = []
        run = []
        for s in spans:
            small = s["size"] <= max(row_size * 0.75, 8.0)
            if _span_is_math(s) or (run and small
                                    and s["bbox"][0] - run[-1]["bbox"][2] <= 3):
                run.append(s)
                continue
            if run:
                regs.append(run)
                run = []
        if run:
            regs.append(run)
        out = []
        for grp in regs:
            if not _run_is_complex(grp, row_size):
                continue
            x0 = min(s["bbox"][0] for s in grp)
            y0 = min(s["bbox"][1] for s in grp)
            x1 = max(s["bbox"][2] for s in grp)
            y1 = max(s["bbox"][3] for s in grp)
            out.append({"bbox": (x0, y0, x1, y1), "spans": list(grp)})
        if out:
            inline[id(r)] = out
    return display, inline, tm_rows


# =====================================================================
# 2. 行分类
# =====================================================================
def _absorb_halo(rect, rows, extra=25):
    """图形区域的光晕吸附(矢量簇与嵌入位图两个分支共用)。

    图表标签(占比标注/刻度/子图题 (a) 2015年)常在图形 bbox 之外
    10~25pt, 放着不管会漏成散落正文行(CNKI 图2 饼图实测: 嵌入位图
    分支原先不做吸附, 11 个标签行全漏)。吸附条件: 短(≤14 字)、小字
    (<9.5)、非题注/标题; 例外: 一行里 ≥2 个百分数(同行多个标签被
    page_rows 并成一行的碎片, ≤30 字)也吸。"""
    rect = [rect[0], rect[1], rect[2], rect[3]]
    for r in rows:
        t = r["text"].strip()
        if not t or r["size"] >= 9.5                 or classify_row(r) in ("h1", "h2", "h3", "caption", "title"):
            continue
        if len(t) > 14 and not (t.count("%") >= 2 and len(t) <= 30):
            continue
        cx, cy = (r["x0"] + r["x1"]) / 2, (r["y0"] + r["y1"]) / 2
        if _point_in((rect[0] - extra, rect[1] - extra,
                      rect[2] + extra, rect[3] + extra), cx, cy):
            rect = [min(rect[0], r["x0"] - 2), min(rect[1], r["y0"] - 2),
                    max(rect[2], r["x1"] + 2), max(rect[3], r["y1"] + 2)]
    return rect


def _wraps_text_row(b, rows):
    """blob 是否"包裹"某文本行(底纹/标签框特征)。

    实测: "问题一代码"标签的灰底框 [90,322,505,340] 被当作行内公式裁图,
    造成标签重复渲染。真公式(行内 θ/∑ 或独立显示式)不会把一整行文本包住,
    故 "宽度覆盖该行 >70% 且 y 重叠 >70%" 判为底纹框, 不是公式。"""
    bw, bh = b[2] - b[0], b[3] - b[1]
    if bw <= 0 or bh <= 0:
        return False
    for r in rows:
        rw = r["x1"] - r["x0"]
        rh = r["y1"] - r["y0"]
        if rw <= 0 or rh <= 0:
            continue
        ow = min(b[2], r["x1"]) - max(b[0], r["x0"])
        oy = min(b[3], r["y1"]) - max(b[1], r["y0"])
        if ow > 0.7 * rw and oy > 0.7 * min(bh, rh):
            return True
    return False


def _is_bold_font(row):
    f = row["spans"][0]["font"] if row["spans"] else ""
    return any(k in f for k in ("Bold", "Medi", "SemiB", "Hei", "黑"))


def _is_italic_font(row):
    f = row["spans"][0]["font"] if row["spans"] else ""
    return "Italic" in f or "Oblique" in f


def classify_row(row):
    t = row["text"].strip()
    if CHAPTER_RE.match(t) or re.match(r"^(摘要|Abstract)$", t):
        return "h1"
    if SUBSUB_RE.match(t) and len(t) <= 25:
        return "h3"
    if SUBSEC_RE.match(t) and len(t) <= 25:
        return "h2"
    # 英文论文节标题(IEEE TCAD/CVPR 实测: 标题与正文同字号或仅 +2pt,
    # 字号比例判据完全失效, 只能靠"编号形态 + 字形"两条腿):
    #   I. INTRODUCTION      罗马数字 + 点 + 全大写 → h1
    #   1. Introduction / 1 Introduction   数字编号 + 粗体(或 ≥11pt) → h1
    #   A. Fixed-Outline Constraints       字母编号 + 斜体 → h2
    # 门槛收紧到 ≤45 字符、词数 ≤12: 防正文长句/表格残行冒充。
    if re.match(r"^[IVXLC]{1,5}\.\s+\S", t) and len(t) <= 45:
        letters = re.sub(r"[^A-Za-z]", "", t)
        if letters and sum(1 for ch in letters if ch.isupper()) >= 0.8 * len(letters):
            return "h1"
    if re.match(r"^\d{1,2}[.\s]\s*[A-Z]", t) and len(t) <= 45 \
            and len(t.split()) <= 12 and (row["size"] >= 11 or _is_bold_font(row)):
        return "h1"
    # 编号与题名分离的样式(NeurIPS: 数字"1"和"Introduction"是两行,
    # 数字行在左 19pt): 只剩粗体短行可认。半粗体(NimbusRomNo9L-Medi)
    # ≥11.5pt、≤4 词、非句末标点收尾 → h2。
    # 只认非中文行: 中文正文小四(12pt)黑体引导词(定理/例/证)同过门槛,
    # latex中文 36→78、考研数学→41 全是误提升; 中文标题另有编号正则。
    if not CJK_RE.search(t) and len(t) <= 25 and len(t.split()) <= 4 \
            and row["size"] >= 11.5 and _is_bold_font(row) \
            and not t.endswith(("。", "，", "；", ":", "：")) \
            and not CAPTION_RE.match(t) and t[0].isupper():
        return "h2"
    if re.match(r"^[A-Z]\.\s+\S", t) and len(t) <= 45 and _is_italic_font(row):
        return "h2"
    if CAPTION_RE.match(t) and len(t) <= 30:
        return "caption"
    if row["size"] >= 14 and len(t) <= 60:
        return "title"
    hei = sum(len(s["text"]) for s in row["spans"]
              if "Hei" in s["font"] or "黑" in s["font"])
    if hei >= max(2, len(t) * 0.6) and len(t) <= 25 and row["size"] >= 10:
        return "pseudo"
    return "body"


# =====================================================================
# 3. 条目装配
# =====================================================================
def _page_columns(page):
    """双栏页检测 → 栏中线 x 或 None。用原始文本块(未合并)的窄块占比。

    与 classify.py 同一判据(窄块 ≥60%); 这里还要算出**中线**:
    左窄块的最大 x1 与右窄块的最小 x0 的中点。
    """
    w = page.rect.width
    blocks = [b for b in page.get_text("blocks") if b[6] == 0
              and (b[2] - b[0]) > 20 and b[4].strip()]
    if len(blocks) < 10:
        return None
    left, right = [], []
    for b in blocks:
        if b[2] < w * 0.55:
            left.append(b)
        elif b[0] > w * 0.45:
            right.append(b)
    if len(left) < len(blocks) * 0.25 or len(right) < len(blocks) * 0.25:
        return None
    return (max(b[2] for b in left) + min(b[0] for b in right)) / 2


def _bbox_col(bbox, mid, page_width):
    """bbox 的栏号: 跨中线或通栏(>60% 页宽)→None, 否则按中心 0/1。

    跨中线判据是关键: 居中的窄行(标题行/作者行/题注)按中心点会被硬分进
    某一栏, 插进栏流中间把阅读序搅乱; 它们横跨中线, 必须按通栏处理。
    """
    if mid is not None and bbox[0] < mid - 2 and bbox[2] > mid + 2:
        return None
    if bbox[2] - bbox[0] > page_width * 0.6:
        return None
    if mid is None:
        return None
    return 0 if (bbox[0] + bbox[2]) / 2 < mid else 1


def _dense_run_top(rows, c):
    """栏 c 里第一处"密集竖排行"的 y0(下一行紧跟着排, 间隙 <2.5 倍行高)。

    头部区检测用: 作者/单位块只有孤行(同 y 并排行的间隙是负数, 不算
    竖排密集), 正文行是连续的。找不到返回 None。
    """
    colrows = sorted((r for r in rows if r.get("_col") == c), key=lambda r: r["y0"])
    for k in range(len(colrows) - 1):
        h = colrows[k]["y1"] - colrows[k]["y0"]
        gap = colrows[k + 1]["y0"] - colrows[k]["y1"]
        # 间隙必须非负: 同 y 并排的两行(作者名左右各一)间隙为负,
        # 不算竖排密集; 那会把 body_top 提到头部区中间, 规则失效
        if h > 0 and 0 <= gap < 2.5 * h:
            return colrows[k]["y0"]
    return None


def _is_pageno_text(t):
    """边距区纯页码文本: 纯数字或纯罗马数字(大小写不限)。"""
    return bool(re.fullmatch(r"[ivxlcdm]{1,7}|\d{1,4}", t, re.I))


def assemble(pdf, media_dir, stats):
    items = []

    def crop(page, rect, tag):
        rect = fitz.Rect(max(rect[0], 0), max(rect[1], 0),
                         min(rect[2], page.rect.width), min(rect[3], page.rect.height))
        path = str(Path(media_dir) / f"{tag}.png")
        page.get_pixmap(matrix=fitz.Matrix(CROP_ZOOM, CROP_ZOOM), clip=rect).save(path)
        return path, rect.width, rect.height

    def cropr(page, rect, tag):
        """同 crop, 但把裁剪框也带回来。公式条目要用它做字形识别。"""
        path, w, h = crop(page, rect, tag)
        r = fitz.Rect(max(rect[0], 0), max(rect[1], 0),
                      min(rect[2], page.rect.width), min(rect[3], page.rect.height))
        return path, w, h, r

    # 页眉/页脚/页码抑制(先全页扫一遍, 再进主循环):
    #   1) 边距区(上下 80pt)内**重复出现 ≥3 页**的行 = 跑版页眉/页脚
    #      (IEEE "TRANSACTIONS ON…"×12 页、"© 2006 IEEE" 版权行、
    #      "CHEN AND CHANG: …" 奇数页页眉);
    #   2) 边距区纯数字/罗马数字行 = 页码(每页文本不同, 重复判据抓不到,
    #      IEEE 的 637~650 会混进段落, 甚至跟题注并成一段)。
    pages_rs = [(page, page_rows(page)) for page in pdf]
    margin_texts = {}
    for page, rs in pages_rs:
        h = page.rect.height
        for r in rs:
            t = re.sub(r"\s+", "", r["text"])
            if t and (r["y0"] < 80 or r["y1"] > h - 80):
                margin_texts[t] = margin_texts.get(t, 0) + 1
    suppressed = {t for t, n in margin_texts.items() if n >= 3}

    def _margin_junk(page, r):
        t = r["text"].strip()
        if not t:
            return False
        h = page.rect.height
        if r["y0"] >= 80 and r["y1"] <= h - 80:
            return False
        return re.sub(r"\s+", "", t) in suppressed or _is_pageno_text(t)

    for page in pdf:
        rows0 = pages_rs[page.number][1]
        code_regions = detect_code_regions(page, rows0)
        tables = detect_tables(page, rows0, code_regions)
        # 区域仲裁: 罩表大笔画簇 = 矢量图(曲线图/流程图), 让位 figure。
        # 必须在 blob 检测排除表格区域之前做 —— 排除之后图内笔画就看不到了
        page_blobs = path_blobs(page, [])
        real_tables, fig_ars = [], []
        for t in tables:
            if _region_is_vector_figure(t, rows0, page_blobs):
                # 仲裁转图时同样做光晕吸附: 图表的纵轴刻度/轴题是文字行,
                # 落在横线网格 bbox 之外 3~25pt(CNKI 图1 实测: 柱状图网格线
                # 被当成表格横线, 仲裁转图用的是表格 bbox, 轴刻度漏成正文)
                fig_ars.append((tuple(_absorb_halo(t["bbox"], rows0)),
                                "figure", None))
            else:
                real_tables.append(t)
        tables = real_tables
        regions = [(c["bbox"], "code", c) for c in code_regions] + \
                  [(t["bbox"], "table", t) for t in tables] + fig_ars
        # 区域内的行豁免页边过滤: 表格年份列(2015~2024)常落在页面底边距
        # 区, 又是纯数字, 会被页码规则整行杀掉——表数据不能丢
        region_rects = [r[0] for r in regions]

        def _margin_junk2(r):
            if not _margin_junk(page, r):
                return False
            cx, cy = (r["x0"] + r["x1"]) / 2, r["y0"] + 1
            return not any(_point_in(bb, cx, cy) for bb in region_rects)

        rows = [r for r in rows0 if not _margin_junk2(r)]

        # 无规则线的表(表4 类): "表 N"题注后跟连续数据行(≥3 个 x 簇) → 兜底裁图
        for ri, row in enumerate(rows):
            t = row["text"].strip()
            if not (CAPTION_RE.match(t) and t.startswith("表") and len(t) <= 30):
                continue
            if any(r["bbox"][1] > row["y1"] and r["bbox"][1] - row["y1"] < 80
                   for r in tables):
                continue
            if any(_rect_overlap((row["x0"], row["y1"], row["x1"], row["y1"] + 40), r[0])
                   for r in regions):
                continue
            data_rows = []
            frag_rows = []
            header_slack = 0
            # 双栏页的左右栏行在 rows 里交错(表4 题注下面紧跟的就是右栏
            # 的节标题), 只扫与题注同栏的行, 否则顺序扫描必被对面栏打断
            col_x0, col_x1 = row["x0"] - 15, row["x1"] + 15
            for r in rows[ri + 1:]:
                if r["x1"] < col_x0 or r["x0"] > col_x1:
                    continue
                t2 = r["text"].strip()
                if os.environ.get("DBG_T4") and page.number == 7:
                    print("DBG row x=%.0f..%.0f data=%s len=%d slack=%d %r" % (
                        r["x0"], r["x1"], _row_is_data(r), len(t2),
                        header_slack, t2[:36]))
                if _row_is_data(r):
                    data_rows.append(r)
                    continue
                if not data_rows and header_slack < 3 and t2 \
                        and "。" not in t2 \
                        and (re.match(r"^Table\b", t2)
                             or (not CAPTION_RE.match(t2)
                                 and ((len(t2) < 60
                                       and not re.search(r"[\u4e00-\u9fff]", t2))
                                      or ("/" in t2 and len(t2) < 40)
                                      or ("%" in t2 and len(t2) < 40)))):
                    # 英文题注续行("Table 4 Measurement results…"可长达
                    # 60+ 字符, 还会折行)与表头行("井号 压力/MPa 水量/(m3/h)…")
                    # 不是正文 —— 跳过继续收数据行。旧逻辑遇 ≥14 字长行直接
                    # break, 无框线表整张漏接, 7 行数据散落成正文(CNKI 表4
                    # 实测)。拉丁行不限长(纯英文、无中文句号), 表头行限 40。
                    header_slack += 1
                    frag_rows.append(r)
                    continue
                if len(t2) >= 14 or not t2 or CAPTION_RE.match(t2) \
                        or "。" in t2:
                    break
                # 短碎片(≤13 字非数据行)视为表内残件, 跳过继续
                frag_rows.append(r)
            # 行聚类可能把无框线表的数据行并粘(双栏 y 带合并), _row_is_data
            # 凑不够 2 行 —— 密集短行流(≥4 行含 ≥1 数据行)也是表, 整体裁图
            if os.environ.get("DBG_T4") and page.number == 7:
                print("DBG 收尾 data=%d frag=%d" % (len(data_rows), len(frag_rows)))
            if len(data_rows) < 2 and len(frag_rows) >= 4 and data_rows:
                data_rows = frag_rows
            if len(data_rows) >= 2:
                x0 = min([row["x0"]] + [r["x0"] for r in data_rows]) - 6
                x1 = max([row["x1"]] + [r["x1"] for r in data_rows]) + 6
                rect = (x0, row["y0"] - 2, x1, data_rows[-1]["y1"] + 2)
                if not any(_rect_overlap(rect, r[0]) for r in regions):
                    regions.append((rect, "tableimg", {"bbox": rect}))
            else:
                # 二阶兜底: PyMuPDF find_tables(strategy="text") 按文字对齐
                # 找无框线表(WPS/行业的内容驱动思路)。行扫描在双语题注+
                # 双栏交错+行粘连场景凑不够数据行(CNKI 表4 实测), 直接问
                # find_tables; 只要 bbox, 单元格结构交给裁图。
                try:
                    ft = page.find_tables(
                        clip=fitz.Rect(max(0, row["x0"] - 40), row["y1"] + 2,
                                       min(page.rect.width, row["x1"] + 40),
                                       min(page.rect.height, row["y1"] + 300)),
                        strategy="text")
                    for t in ft.tables:
                        bb = t.bbox
                        if t.row_count >= 3 and t.col_count >= 2 \
                                and bb[3] - bb[1] >= 40:
                            rect = (bb[0] - 4, bb[1] - 2, bb[2] + 4, bb[3] + 2)
                            if not any(_rect_overlap(rect, r[0])
                                       for r in regions):
                                regions.append((rect, "tableimg",
                                                {"bbox": rect}))
                            break
                except Exception:
                    pass

        for img in page.get_image_info():
            b = img["bbox"]
            if b[2] - b[0] > 60 and b[3] - b[1] > 40:
                if not any(_rect_overlap(b, r[0]) for r in regions):
                    # 嵌入位图同样吸附光晕标签 —— 饼图/柱图的占比标注是
                    # 文字 span, 贴在位图外 10~25pt(CNKI 图2 实测泄漏 11 行)
                    regions.append((tuple(_absorb_halo(b, rows)),
                                    "figure", None))

        # 文本层公式(在 exclude 计算之前入 regions, 其内部的路径碎片
        # ——分数线/根号残留 —— 就会被 blob 检测自动排除)
        tm_display, tm_inline, tm_rows = detect_text_math(
            rows, [r[0] for r in regions])
        for d in tm_display:
            regions.append((d["bbox"], "textmath", d))
        tm_rects = [d["bbox"] for d in tm_display] + \
            [g["bbox"] for regs in tm_inline.values() for g in regs]

        # 双栏切分: 行按栏打标后整列处理(左栏全部 → 右栏全部), 通栏行
        # (标题区/跨栏题注)不归栏。条目最终按 (页, _ord) 排序还原阅读序。
        mid = _page_columns(page)
        for r in rows:
            r["_col"] = _bbox_col((r["x0"], r["y0"], r["x1"], r["y1"]),
                                  mid, page.rect.width) \
                if mid is not None else None
        if mid is not None:
            # 头部区还原: 首页标题/作者/单位行的**窄行**按中心点会被硬分进
            # 左右栏(CVPR 作者行 x=136-296), 于是"Shaoqing Ren"(col1) 排到
            # 整个左栏之后; 而跨中线的 Abstract 又被 _ord 推到栏尾——头部
            # 区整体错位。真双栏正文的起点 = 每栏第一处"密集竖排行"
            # (下一行紧跟着排, 间隙 <2.5 倍行高): 作者块只有孤行, 正文行
            # 是连续的。y 在正文起点之上的行一律视为通栏, 按 y 排序。
            body_top = None
            for c in (0, 1):
                top = _dense_run_top(rows, c)
                if top is not None and (body_top is None or top < body_top):
                    body_top = top
            if body_top is not None:
                for r in rows:
                    if r["y1"] <= body_top:
                        r["_col"] = None
            rows = [r for r in rows if r.get("_col") == 0] + \
                   [r for r in rows if r.get("_col") == 1] + \
                   [r for r in rows if r.get("_col") is None]

        def region_of(row):
            cx, cy = (row["x0"] + row["x1"]) / 2, row["y0"] + 1
            for bbox, kind, obj in regions:
                if _point_in(bbox, cx, cy):
                    return kind, obj, bbox
            return None, None, None

        # 路径簇(排除区域内的 + 包裹文本行的底纹框 + 与文本层公式区重叠的)
        exclude = [r[0] for r in regions]
        raw_blobs = path_blobs(page, exclude)
        blobs = []
        for b in raw_blobs:
            # 大路径簇内部含 ≥3 行文本 → 矢量图(坐标轴刻度/流程图文字),
            # 不是公式: 整体裁成 figure, 框内文字行随之被区域消费。
            # 实测 ResNet p1 Figure 1 是纯矢量 (309,224,545,302), 无嵌入图:
            # 旧逻辑下曲线被 _wraps_text_row 当底纹框丢弃、刻度小字漏成
            # 正文段、整簇还会被行内分支吞进左栏摘要段。
            inner = [r for r in rows if r["text"].strip()
                     and _point_in(b, (r["x0"] + r["x1"]) / 2,
                                   (r["y0"] + r["y1"]) / 2)]
            # 图表簇: 簇周围 ±25pt 有 ≥2 个"数字%"标签行(饼图/柱图的引出线
            # 标注是图表专属形态, 公式碎片没有)。标签在圆外时簇内 <3 行,
            # 过不了下面的旧闸门 —— CNKI 图2 四个饼图实测 3 个簇不成图,
            # 7 个标签行漏成散落正文行。排除已归属其他区域(表/代码/公式)的行。
            chartish = b[2] - b[0] > 40 and b[3] - b[1] > 30 and len([
                r for r in rows
                if r["text"].strip() and len(r["text"].strip()) <= 14
                and re.search(r"\d+(\.\d+)?\s*%", r["text"])
                and not any(_point_in(e, (r["x0"] + r["x1"]) / 2, r["y0"] + 1)
                            for e in exclude)
                and _point_in((b[0] - 25, b[1] - 25, b[2] + 25, b[3] + 25),
                              (r["x0"] + r["x1"]) / 2,
                              (r["y0"] + r["y1"]) / 2)]) >= 2
            if len(inner) >= 3 and b[2] - b[0] > 40 and b[3] - b[1] > 30:
                # 标签光晕: 示意图的文字标签(F(x)/weight layer/刻度)常在
                # 路径簇 bbox 之外 10~25pt(残差块图两侧), 放着不管会漏成
                # 短正文段。吸收条件收紧: 短(≤14 字)、小字号(<9.5)、
                # 非题注/标题 —— 防止把图旁的短公式或题注吃进图里。
                rect = _absorb_halo(b, rows)
                regions.append((tuple(rect), "figure", None))
                continue
            if chartish:
                rect = _absorb_halo(b, rows)
                regions.append((tuple(rect), "figure", None))
                continue
            if not _wraps_text_row(b, rows) \
                    and not any(_rect_overlap(b, tr) for tr in tm_rects):
                blobs.append(b)

        # 分流: 行内(簇中心落在某行 y 带内) vs 独立(显示公式)
        inline_by_row, display_blobs = {}, []
        for b in blobs:
            cy = (b[1] + b[3]) / 2
            hit = None
            for row in rows:
                if row["y0"] - 2 <= cy <= row["y1"] + 2:
                    hit = row
                    break
            # 只认正文行: 题注/标题行走的是另一条分支, 不会消费 inline_by_row,
            # 公式挂到这类行上会被静默丢掉。
            if hit is not None and classify_row(hit) == "body" \
                    and _rect_overlap((b[0], b[1], b[2], b[3]), hit["bbox"]):
                inline_by_row.setdefault(id(hit), []).append(b)
                continue
            row_h = (hit["y1"] - hit["y0"]) if hit is not None else 0
            side = _row_adjacent(b, hit) if hit is not None \
                and classify_row(hit) == "body" else None
            # 文字在公式右侧 → 句子在公式之后继续, 必是行内, 高度不限;
            # 文字在公式左侧 → 多半是"表达式为："这类引导标签, 公式仍按
            # 显示式处理, 但单行高的照样当行内(否则会截断句子)。
            if side == "right" or (side == "left" and row_h > 0
                                   and (b[3] - b[1]) <= _ADJACENT_H * row_h):
                inline_by_row.setdefault(id(hit), []).append(b)
            else:
                display_blobs.append(b)

        # 传播: 一条公式常被拆成多个路径簇, 只有紧挨正文的那一簇看得出"后面
        # 还有文字"。同一条视觉行上, 与已判为行内的簇水平相连的簇也是行内,
        # 否则它会留在显示公式分支里, 变成夹在段落中间的一张小图
        # (实测 p17 y≈306: 公式 x 121→287, 尾簇贴住文字, 头簇被留下)。
        changed = True
        while changed:
            changed = False
            for b in list(display_blobs):
                cy = (b[1] + b[3]) / 2
                for row in rows:
                    if not (row["y0"] - 2 <= cy <= row["y1"] + 2):
                        continue
                    if classify_row(row) != "body":
                        break
                    joined = False
                    for ib in list(inline_by_row.get(id(row), ())):
                        gap = max(b[0], ib[0]) - min(b[2], ib[2])
                        if gap <= _CHAIN_GAP:
                            display_blobs.remove(b)
                            inline_by_row.setdefault(id(row), []).append(b)
                            changed = joined = True
                            break
                    break

        # 独立路径簇 → 显示公式区(相邻合并; 双栏页不跨栏合并)
        blob_col = {id(b): _bbox_col((b[0], b[1], b[2], b[3]), mid, page.rect.width)
                    for b in display_blobs}
        display_blobs.sort(key=lambda b: b[1])
        display_groups = []
        for b in display_blobs:
            bc = blob_col.get(id(b))
            if display_groups and b[1] - display_groups[-1]["y1"] < 16 \
                    and b[0] < display_groups[-1]["x1"] + 200 \
                    and display_groups[-1]["col"] == bc:
                g = display_groups[-1]
                g["x0"] = min(g["x0"], b[0]); g["y0"] = min(g["y0"], b[1])
                g["x1"] = max(g["x1"], b[2]); g["y1"] = max(g["y1"], b[3])
            else:
                display_groups.append({"x0": b[0], "y0": b[1], "x1": b[2],
                                       "y1": b[3], "col": bc})

        col_lefts, col_rights = {}, {}
        h_page = page.rect.height
        for c in ({0, 1, None} if mid is not None else {None}):
            # None 键必须有: 双栏页的头部通栏行(标题/作者/单位)靠它算缩进,
            # 缺了 col_lefts.get(None) 恒为 None, 头部行全并成一段
            # 基线投票排除三类行: 页边距带(页眉/页脚 —— CNKI p1 的"收稿
            # 日期"块 x0=57 会把基线从 94 拉到 57)、表格/图/公式区域内的行
            # (数据列的 x 会污染众数)。行缘取众数不取 min/max(见 _mode_edge)。
            votes = [r for r in rows
                     if classify_row(r) == "body"
                     and id(r) not in tm_rows and not _is_math_row(r)
                     and r.get("_col") == c
                     and r["y0"] >= 80 and r["y1"] <= h_page - 80
                     and not any(_point_in(bb, (r["x0"] + r["x1"]) / 2, r["y0"] + 1)
                                 for bb, _k, _o in regions)]
            col_lefts[c] = _mode_edge([r["x0"] for r in votes])
            col_rights[c] = _mode_edge([r["x1"] for r in votes], hi=True)

        seq, regions_out = [], []
        # 区域条目无条件全量输出(图内无文字行, 依赖行触发会漏图)
        for bbox, kind, obj in sorted(regions, key=lambda r: r[0][1]):
            if kind == "table":
                # 框图(盒子堆叠, 线行多且无满宽线)被横线分组当成了表:
                # 整块裁图回 figure —— 行聚类再准也拼不出一张图。
                # 区域里夹着正文时同样不许(_region_has_body_text)
                if _is_diagram_table(page, obj) \
                        and not _region_has_body_text(obj, rows):
                    path, w, h = crop(page, bbox,
                                      f"tblimg_p{page.number}_y{int(bbox[1])}")
                    regions_out.append({"type": "figure", "img": path,
                                        "w": w, "h": h, "y": bbox[1],
                                        "page": page.number,
                                        "is_tableimg": True,
                                        "_col": _bbox_col(bbox, mid,
                                                          page.rect.width)})
                    stats["figures"] += 1
                    continue
                tab_blobs = [b for b in path_blobs(page, [e for e in exclude if e != bbox])
                             if not _wraps_text_row(b, rows)]
                # 表门槛: ≥2 行 × ≥2 列之外, 还须 ≥2 行有 ≥2 个内容格。
                # 行聚类修稳后行会真正拆开, 公式碎片/嵌套分式(分数线被当
                # 横线)从"焊成 1 行不达标→裁图兜底"变成"拆成多行达标记
                # 表"(考研 p19 实测 '−Φ((x1−µ)/σ)' 被切成 3×2 乱码表);
                # 这类"行有形、列无骨"的区域 90% 的行只有 ≤1 个内容格。
                # 真表即使有合并单元格(CNKI 表3)内容行也 ≥2 格。
                def _is_table(tr):
                    if not tr or len(tr) < 2 \
                            or max(len(r_) for r_ in tr) < 2:
                        return False
                    return sum(1 for r_ in tr
                               if sum(1 for c_ in r_ if c_) >= 2) >= 2
                # 不成表时重试一次: 剪掉远离主体的孤立端点线。一条孤线能把
                # 区域从 60pt 拉到 619pt(ResNet p5/p6 实测), 无论最终成表
                # 还是裁图兜底, 都会把整栏正文圈进去 —— p6 实测右栏 32 行
                # 正文被裁成一张 242×623pt 的图, 文字全丢。
                # 修剪必须**原地改 obj**(regions 里存的就是它): 下面行归属
                # 检查用同一个对象的 rules_y, 不同步则修剪带里的正文行仍被
                # 当表内容跳过, 整行丢失。
                eff_bbox = bbox
                trows = table_rows(page, obj, rows, tab_blobs)
                # 孤线修剪(两种准入): ①原样不成表 → 剪了重试(实测 CNKI p5
                # 4 条线 521pt 高、IEEE p3 205pt 高原样就是真表, 无条件剪
                # 会把表拆没); ②原样成表但孤线与主体之间是正文带 → 也剪
                # (Attention p7: 表下 465pt 分隔线把 9 行正文圈进表当垃圾
                # 行)。CNKI 表3 的带里全是多格数据行(_band_is_body=False),
                # 是"表的延续", 两种准入都不碰它。
                ys2 = _trim_stray_rules(obj["rules_y"])
                if len(ys2) < len({round(v, 1) for v in obj["rules_y"]}) \
                        and (not _is_table(trows)
                             or _band_is_body(rows, ys2[-1],
                                              max(obj["rules_y"]),
                                              obj["x0"], obj["x1"])):
                    obj["rules_y"] = ys2
                    eff_bbox = (obj["x0"] - 4, ys2[0] - 2,
                                obj["x1"] + 4, ys2[-1] + 2)
                    trows = table_rows(page, obj, rows, tab_blobs)
                tab_like = _is_table(trows)
                if tab_like and _is_fragment_table(trows):
                    # 碎片堆回落裁图前先留痕: 新 PDF 的真表若被误裁, 批测
                    # 审计里能直接看见位置和占比, 不用靠用户肉眼发现
                    op_r, cjk_r, n_cells, prev = _fragment_ratios(trows)
                    stats.setdefault("fragment_falls", []).append(
                        {"page": page.number, "y": int(eff_bbox[1]),
                         "op": round(op_r, 2), "cjk": round(cjk_r, 2),
                         "cells": n_cells, "preview": prev})
                    tab_like = False
                if tab_like:
                    # 单元格内的公式 blob 裁图
                    for row_ in trows:
                        for ci, cell in enumerate(row_):
                            if isinstance(cell, list):
                                for jj, (k_, p_) in enumerate(cell):
                                    if k_ == "img":
                                        bb = p_["bbox"]
                                        path, w, h = crop(
                                            page, (bb[0] - 1, bb[1] - 1, bb[2] + 1, bb[3] + 1),
                                            f"tc_p{page.number}_x{int(bb[0])}_y{int(bb[1])}")
                                        cell[jj] = ("img", {"path": path, "w": w, "h": h})
                    regions_out.append({"type": "table", "rows": trows, "y": eff_bbox[1],
                                        "page": page.number,
                                        "x0": eff_bbox[0], "x1": eff_bbox[2],
                                        "rules_y": list(obj["rules_y"]),
                                        "cols": obj.get("_cols"),
                                        "page_h": page.rect.height,
                                        "last_page": page.number,
                                        "_col": _bbox_col(eff_bbox, mid,
                                                          page.rect.width)})
                    stats["tables"] += 1
                else:
                    path, w, h, r = cropr(page, eff_bbox,
                                          f"tbl_p{page.number}_y{int(eff_bbox[1])}")
                    regions_out.append({"type": "formula", "img": path, "w": w, "h": h,
                                        "rect": tuple(r), "y": eff_bbox[1],
                                        "page": page.number,
                                        "_col": _bbox_col(eff_bbox, mid,
                                                          page.rect.width)})
            elif kind == "code":
                code_rows = [r for r in rows if _point_in(bbox, (r["x0"] + r["x1"]) / 2, r["y0"] + 1)]
                regions_out.append({"type": "code", "rows": code_rows, "y": bbox[1],
                                    "page": page.number,
                                    "_col": _bbox_col(bbox, mid, page.rect.width)})
                stats["code_blocks"] += 1
            elif kind == "figure":
                path, w, h = crop(page, bbox, f"fig_p{page.number}_y{int(bbox[1])}")
                regions_out.append({"type": "figure", "img": path, "w": w, "h": h,
                                    "y": bbox[1], "page": page.number,
                                    "_col": _bbox_col(bbox, mid, page.rect.width)})
                stats["figures"] += 1
            elif kind == "tableimg":
                path, w, h, r = cropr(page, bbox, f"tblimg_p{page.number}_y{int(bbox[1])}")
                # 无框线表(table4 类)重建不出可靠列边界时兜底裁图。**不能挂
                # formula 类型**: 它会让整张表进公式识别/转写管线, 在审计报告
                # 里被当成"一条没识别出来的公式", 而 stats 也不会自增(本分支
                # 不走 display_groups), 于是条目数与计数对不上。
                regions_out.append({"type": "figure", "img": path, "w": w, "h": h,
                                    "rect": tuple(r), "y": bbox[1],
                                    "page": page.number, "is_tableimg": True,
                                    "_col": _bbox_col(bbox, mid, page.rect.width)})
                stats["figures"] += 1
            elif kind == "textmath":
                # 文本层显示公式: 先走数学证据链(分数线五重证据 → LaTeX →
                # 原生 OMML, 见 math_evidence.py); 证据不过或转换失败 →
                # 回落整块裁图(原来的散架文字行已被 tm_rows 拦下)。
                lat = None
                bars = 0
                try:
                    import math_evidence
                    bars = len(math_evidence.thin_strokes(page, bbox)[0])
                    lat = math_evidence.region_latex(
                        obj.get("spans") or [], page, bbox)
                except Exception:
                    lat = None
                path, w, h, r = cropr(page, bbox,
                                      f"txm_p{page.number}_y{int(bbox[1])}")
                item = {"type": "formula", "img": path, "w": w, "h": h,
                        "rect": tuple(r), "y": bbox[1],
                        "page": page.number, "text_source": True,
                        "bars": bars,
                        "_col": _bbox_col(bbox, mid, page.rect.width)}
                if lat:
                    # trusted: span 文本直接来自 PDF 文字层(非 OCR 猜测),
                    # 单字母变量是正当内容, 跳过"太短无意义"防护
                    item["latex"] = lat
                    item["latex_trusted"] = True
                    stats["math_native"] += 1
                regions_out.append(item)
                stats["formulas"] += 1
                stats["text_formulas"] += 1

        i = 0
        while i < len(rows):
            row = rows[i]
            # tm_rows 精确拦下被显示公式占用的行; 其它区域仍走 region_of,
            # 但 textmath 区域不能按几何吞行(相邻行的中心点可能撞进宽扁的
            # 公式区 bbox, 把正文行吞掉)
            rkind, robj, rbbox = region_of(row)
            # 表格区域的行归属必须与 table_rows 的准入判据 in_tab **逐字对齐**
            # (横线带内 + 整行 x 被表格包含): 中心点落进 bbox 但表格不收的行
            # (表旁题注/紧贴表格的正文/比表格宽的行)若在这里被吞, 主循环直接
            # 跳过、表格又不收 —— 两头不管, 整行丢失(实测 12 份 59 行: ResNet
            # p4/p5 表旁正文与题注、Attention p7 八段正文、IEEE p3 两栏正文)。
            # 旧判据只查 y 带(且带比 in_tab 宽 3~4pt), 横向从不查。
            if rkind == "table" and robj is not None:
                ry = robj["rules_y"]
                if not (ry[0] + 2 < row["y0"] < ry[-1] - 2
                        and row["x0"] >= robj["x0"] - 6
                        and row["x1"] <= robj["x1"] + 8):
                    rkind = None
            # 题注行不能被图区域吞: 题注紧贴图底(间隙 3pt), 光晕吸收把
            # 区域 bbox 推到题注 2pt 之内, _point_in 的 ±2 缓冲刚好够着——
            # 实测 ResNet p1 "Figure 1. Training error…" 整行消失
            if id(row) in tm_rows or (rkind is not None and rkind != "textmath"
                                      and not (rkind == "figure"
                                               and CAPTION_RE.match(row["text"].strip()))):
                i += 1
                continue

            kind = classify_row(row)
            if kind in ("h1", "h2", "h3"):
                seq.append({"type": "heading", "level": int(kind[1]),
                            "text": row["text"].strip(), "y": row["y0"], "page": page.number,
                            "_col": row.get("_col")})
                stats["headings"] += 1
                i += 1
                continue
            if kind == "caption":
                seq.append({"type": "caption", "text": row["text"].strip(),
                            "y": row["y0"], "page": page.number, "_col": row.get("_col")})
                i += 1
                continue
            if kind == "pseudo":
                seq.append({"type": "pseudo", "text": row["text"].strip(),
                            "y": row["y0"], "page": page.number, "_col": row.get("_col")})
                i += 1
                continue
            if kind == "title":
                grp = [row]
                j = i + 1
                while j < len(rows) and id(rows[j]) not in tm_rows \
                        and rows[j].get("_col") == row.get("_col") \
                        and region_of(rows[j])[0] is None \
                        and classify_row(rows[j]) == "title" \
                        and rows[j]["y0"] - grp[-1]["y1"] < 60:
                    grp.append(rows[j]); j += 1
                seq.append({"type": "title",
                            "text": " ".join(g["text"].strip() for g in grp),
                            "y": grp[0]["y0"], "page": page.number,
                            "_col": row.get("_col")})
                i = j
                continue
            # 正文段(行带内的行内公式簇由 inline_by_row 注入, 文本层公式
            # 区域由 tm_inline 注入)
            para_rows = [row]
            j = i + 1
            while j < len(rows) and id(rows[j]) not in tm_rows \
                    and rows[j].get("_col") == row.get("_col") \
                    and region_of(rows[j])[0] is None \
                    and classify_row(rows[j]) == "body":
                prev, nxt = para_rows[-1], rows[j]
                gap = nxt["y0"] - prev["y1"]
                prev_t = prev["text"].rstrip()
                nxt_t = nxt["text"].lstrip()
                # 缩进要看**内容**左边界, 不能只看文字左边界: 一行若以行内
                # 公式开头, 文字会被公式顶到行中间, 只看文字会把它当成缩进的
                # 新段, 于是一句话被拦腰截断(实测 p18 '…整体约束 [公式]）。')。
                content_x0 = nxt["x0"]
                for _b in inline_by_row.get(id(nxt), ()):
                    content_x0 = min(content_x0, _b[0])
                for _g in tm_inline.get(id(nxt), ()):
                    content_x0 = min(content_x0, _g["bbox"][0])
                cl = col_lefts.get(nxt.get("_col"))
                indent = cl is not None and content_x0 - cl > 14
                # 行宽判据(排版重建通行做法, WPS 同思路): 两端对齐的正文,
                # 段中行必然撑到右缘; 上一行没撑到 = 段落在它那里结束。
                # 右缘同样取众数基线, 行内公式图的宽度要算进行宽。
                cr = col_rights.get(prev.get("_col"))
                prev_x1 = prev["x1"]
                prev_x0 = prev["x0"]
                for _b in inline_by_row.get(id(prev), ()):
                    prev_x1 = max(prev_x1, _b[2])
                    prev_x0 = min(prev_x0, _b[0])
                for _g in tm_inline.get(id(prev), ()):
                    prev_x1 = max(prev_x1, _g["bbox"][2])
                    prev_x0 = min(prev_x0, _g["bbox"][0])
                # 居中行(左右都缩进)不许当续接点: 作者块/署名行的行宽判据
                # 会互相撑满 —— Attention 作者页 'Jakob Uszkoreit∗' 后面
                # 直接焊上 'Google Brain' (实测回归)。居中行一律视为段末。
                # 居中行(左右都缩进)不许当续接点: 作者块/署名行的行宽判据
                # 会互相撑满 —— Attention 作者页 'Jakob Uszkoreit∗' 后面
                # 直接焊上 'Google Brain' (实测回归)。居中行一律视为段末。
                centered = cl is not None and prev_x0 - cl > 14 \
                    and cr - prev_x1 > 14
                short = cr is not None and (prev_x1 < cr - 18 or centered)
                # 居中"段尾行"是例外: 上一行撑满 + 下一行左右都缩进且左缩
                # 进远超首行缩进量(>30pt, 2 字符缩进 ~21pt) —— 这是居中段
                # 落款行(CNKI 单位段末行 x0 缩进 44pt 实测), 并回本段。
                nxt_x1 = nxt["x1"]
                for _b in inline_by_row.get(id(nxt), ()):
                    nxt_x1 = max(nxt_x1, _b[2])
                for _g in tm_inline.get(id(nxt), ()):
                    nxt_x1 = max(nxt_x1, _g["bbox"][2])
                nxt_centered = indent and cl is not None and cr is not None \
                    and content_x0 - cl > 30 and cr - nxt_x1 > 14
                if (indent and not nxt_centered) or short:
                    break
                # 缩出守卫: 续行绝不可能从栏左边距**左侧**起排 —— 页脚
                # 小字块(收稿日期/基金项目, x0=57 < 正文边距 94)与页边
                # 注记就长这样(CNKI p1 实测: 英文单位段焊进'收稿日期')。
                if cl is not None and content_x0 < cl - 8:
                    break
                # 续接起点守卫: 上一行必须从栏左缘(或首行缩进位)起排, 否则
                # 它是并排网格单元格/行中段碎片, 从它出发的"续行"全是隔壁
                # 格子(Attention 作者块实测: 'Jakob Uszkoreit∗'(x0=424,
                # 栏左缘 144) 后面焊上 'Google Brain')。
                if cl is not None and prev_x0 - cl > 40:
                    break
                # (页脚/页眉不用 y 边距带守卫: 1 英寸页边距的文档(IEEE 正文
                # y0=69)整栏首行都落进 80pt 带, 会把每栏首行劈下段落 ——
                # 实测回归。页脚小字由上面的缩出守卫拦(CNKI p1 收稿日期块)。)
                if prev_t and prev_t[-1] in END_PUNCT \
                        and gap > 1.6 * (prev["y1"] - prev["y0"]):
                    break
                # 大竖间隙(跨显示公式/图/空行): 不管标点一律断, 否则公式
                # 前后两截句子会焊死成一段
                if gap > 2.2 * (prev["y1"] - prev["y0"]):
                    break
                if re.match(r"^\d{1,2}[.、]\s*\S", nxt_t) or nxt_t.startswith("关键词") \
                        or re.match(r"^\[\d{1,3}\]", nxt_t):
                    break
                para_rows.append(nxt)
                j += 1
            runs = []
            for k, pr in enumerate(para_rows):
                if k:
                    prev_txt = "".join(p for kk, p in runs if kk == "text")
                    if re.search(r"[A-Za-z0-9]$", prev_txt.rstrip()) and \
                            re.match(r"^[A-Za-z0-9]", pr["text"].lstrip()):
                        runs.append(("text", " "))
                tm_regs = tm_inline.get(id(pr), ())
                kept = [s for s in pr["spans"]
                        if not any(_span_in_rect(s["bbox"], g["bbox"])
                                   for g in tm_regs)]
                elems = [("text", s) for s in kept]
                elems += [("img", b) for b in _merge_blobs(
                    [x for x in inline_by_row.get(id(pr), []) if x[2] - x[0] >= 2],
                    kept)]
                tm_box_ids = {id(g["bbox"]) for g in tm_regs}
                # 行内证据链: bbox 身份 ↔ 区域 dict(带 spans) 的映射
                tm_span_map = {id(g["bbox"]): (g.get("spans") or [])
                               for g in tm_regs}
                elems += [("img", g["bbox"]) for g in tm_regs]
                elems.sort(key=lambda e: e[1]["bbox"][0] if e[0] == "text"
                           else e[1][0])
                last_text = ""
                for kind_, payload in elems:
                    if kind_ == "text":
                        if payload["text"].strip() or (runs and runs[-1][0] == "text"):
                            # 相邻 span 之间补空格: PDF 常把一行按字体/颜色
                            # 切成多段(英文论文实测 'or' + 'convolutional'
                            # 两段), 裸拼接会焊成 'orconvolutional' —— 源
                            # span 自带行尾/行首空格时本来不用补, 但 MuPDF
                            # 常把行尾空格吃掉。只在两侧都是拉丁字母/数字时
                            # 补, CJK 之间绝不能补(中文本来无词间空格)。
                            prev_t = (runs[-1][1] if runs and
                                      runs[-1][0] == "text" else "")
                            cur_t = payload["text"]
                            if (prev_t and cur_t
                                    and re.search(r"[A-Za-z0-9]$", prev_t)
                                    and re.match(r"[A-Za-z0-9]", cur_t)):
                                runs.append(("text", " "))
                            runs.append(("text", cur_t))
                            last_text = cur_t
                    else:
                        b = payload
                        path, w, h = crop(page, (b[0] - 1.5, b[1] - 1, b[2] + 1.5, b[3] + 1),
                                          f"inl_p{page.number}_x{int(b[0])}")
                        payload_out = {"path": path, "w": w, "h": h,
                                       "bbox": (b[0], b[1], b[2], b[3])}
                        # 行内证据链: 五重证据过 → LaTeX → 原生行内 OMML
                        # (add_para 里 payload["latex"] → _omml_inline);
                        # 失败保持小图。trusted 理由同显示式。
                        sp = tm_span_map.get(id(b))
                        if sp:
                            try:
                                import math_evidence
                                lat = math_evidence.region_latex(sp, page, b)
                                if lat:
                                    payload_out["latex"] = lat
                                    payload_out["latex_trusted"] = True
                                    stats["math_native"] += 1
                            except Exception:
                                pass
                        runs.append(("img", payload_out))
                        if id(b) in tm_box_ids:
                            stats["text_inline_math"] += 1
                        else:
                            stats["inline_math"] += 1
            merged_runs = []
            for kind_, payload in runs:
                if kind_ == "text" and merged_runs and merged_runs[-1][0] == "text":
                    merged_runs[-1] = ("text", merged_runs[-1][1] + payload)
                else:
                    merged_runs.append((kind_, payload))
            merged_runs = [(k_, p_) for k_, p_ in merged_runs if k_ != "text" or p_.strip()]
            if not merged_runs:
                i = j if j > i else i + 1
                continue
            last_t = para_rows[-1]["text"].rstrip()
            first_content_x0 = para_rows[0]["x0"]
            for _b in inline_by_row.get(id(para_rows[0]), ()):
                first_content_x0 = min(first_content_x0, _b[0])
            for _g in tm_inline.get(id(para_rows[0]), ()):
                first_content_x0 = min(first_content_x0, _g["bbox"][0])
            # 末行是否撑满右缘: 跨页/跨栏续接的判据之一 —— 没撑满的末行
            # 说明段落已经结束, 下页/右栏开头是另一段, 不许续接。
            # 居中末行(左右都缩进)同样不许续接。
            cr_last = col_rights.get(para_rows[-1].get("_col"))
            cl_last = col_lefts.get(para_rows[-1].get("_col"))
            last_x1 = para_rows[-1]["x1"]
            last_x0 = para_rows[-1]["x0"]
            for _b in inline_by_row.get(id(para_rows[-1]), ()):
                last_x1 = max(last_x1, _b[2])
                last_x0 = min(last_x0, _b[0])
            for _g in tm_inline.get(id(para_rows[-1]), ()):
                last_x1 = max(last_x1, _g["bbox"][2])
                last_x0 = min(last_x0, _g["bbox"][0])
            seq.append({"type": "para", "runs": merged_runs, "y": para_rows[0]["y0"],
                        "page": page.number, "_col": para_rows[0].get("_col"),
                        "first_indent": col_lefts.get(para_rows[0].get("_col")) is not None
                        and first_content_x0 - col_lefts.get(para_rows[0].get("_col")) > 14,
                        "ends_punct": bool(last_t) and last_t[-1] in END_PUNCT,
                        "ends_full": cr_last is None
                        or (last_x1 >= cr_last - 18
                            and not (cl_last is not None and last_x0 - cl_last > 14
                                     and cr_last - last_x1 > 14)),
                        # 缩出行(起点在栏边距左侧): 页脚小字块/边注, 跨页续接
                        # 时与页边距行同待遇 —— 不当续接点也不隔断正文续接
                        "_outdent": col_lefts.get(para_rows[0].get("_col")) is not None
                        and first_content_x0 - col_lefts.get(para_rows[0].get("_col")) < -8,
                        # 页脚/版权行(重复不足 3 页没进抑制名单)不许当续接点:
                        # "© 2006 IEEE" 会并进下页首段
                        "_margin": any(r["y0"] < 80 or r["y1"] > page.rect.height - 80
                                       for r in para_rows)})
            stats["paras"] += 1
            i = j if j > i else i + 1

        # 显示公式区
        for g in display_groups:
            path, w, h, r = cropr(
                page, (g["x0"] - 3, g["y0"] - 1.5, g["x1"] + 3, g["y1"] + 1.5),
                f"fx_p{page.number}_y{int(g['y0'])}")
            seq.append({"type": "formula", "img": path, "w": w, "h": h,
                        "rect": tuple(r), "y": g["y0"], "page": page.number,
                        "_col": g["col"]})
            stats["formulas"] += 1

        # 阅读序键: 双栏页 = 通栏件按 y 排在栏前(页首)或栏后(页中/页底),
        # 左栏 100000+y, 右栏 200000+y; 单栏页退化为 y
        if mid is not None:
            col_top = min((r["y0"] for r in rows if r.get("_col") is not None),
                          default=None)
            for it in seq + regions_out:
                c = it.get("_col")
                if c is None:
                    it["_ord"] = it["y"] if (col_top is None or it["y"] < col_top) \
                        else 300000 + it["y"]
                else:
                    it["_ord"] = (100000 if c == 0 else 200000) + it["y"]

        items.extend(seq)
        items.extend(regions_out)

    # 跨页/跨栏段落续接: 双栏页段落常从左栏栏底续到右栏栏顶, 与跨页续接
    # 同理(阅读序上相邻、前段无句末标点、后段无首行缩进)。若只放行异页,
    # 每个栏边界都会把一句话拦腰截成两段。若在此不加页检查, "业,2025,
    # 34(12):4-14+1."(以句点结尾的续行段)会把下一条 [2] 文献吞进来——
    # 实测 p20 参考文献的合并就是这个原因。
    merged = []
    pending = None      # 最近一个可续接的正文段; 页脚/页眉小字行不打断它
    for it in items:
        if it["type"] == "para" and (it.get("_margin") or it.get("_outdent")):
            merged.append(it)       # 小字行照常输出, 但不当续接点也不隔断
            continue
        runs0 = it.get("runs")
        head = runs0[0][1].lstrip() if runs0 and runs0[0][0] == "text" else ""
        if (pending is not None and it["type"] == "para"
                and (it["page"] != pending["page"]
                     or (pending.get("_col") == 0 and it.get("_col") == 1))
                and not pending["ends_punct"] and not it["first_indent"]
                and pending.get("ends_full", True)
                and it["runs"] and it["runs"][0][0] == "text"
                and not re.match(r"^\[\d{1,3}\]", it["runs"][0][1])
                and not CAPTION_RE.match(head)):
            pending["runs"].extend(it["runs"])
            pending["ends_punct"] = it["ends_punct"]
            pending["ends_full"] = it.get("ends_full", True)
            continue
        merged.append(it)
        pending = it if it["type"] == "para" else None
    merged.sort(key=lambda it: (it["page"], it.get("_ord", it["y"])))
    # 跨页表格续接合并: 阅读序相邻的两张表, 中间隔的只可能是"续表 N"
    # 题注(一并丢掉)。CNKI p5→6 / 长报告 p23→24 实测都是断成两张独立表。
    out_items = []
    n_tbl_merge = 0
    last_tab = None          # 最近一张表: 横向切片链候选(阅读序天然衔接)
    for it in merged:
        if it["type"] != "table" or not out_items:
            out_items.append(it)
            if it["type"] == "table":
                last_tab = it
            continue
        k = len(out_items) - 1
        while k >= 0 and out_items[k]["type"] == "caption":
            k -= 1
        prev = out_items[k] if k >= 0 else None
        if prev is not None and _table_continues(prev, it):
            _merge_table(prev, it)
            n_tbl_merge += 1
            del out_items[k + 1:]      # 中间的"续表"题注一并丢
            continue
        # 横向分页续接(Excel 宽表切片): 两片之间隔着页脚/短行, 甚至隔
        # 整页的段落(3 片实测隔 8 项, 窗口回扫够不着)——切片链按阅读序
        # 天然衔接, 直接对"最近一张表"判; 中间段落照常保留。
        if last_tab is not None and _table_continues_h(last_tab, it):
            _merge_table_h(last_tab, it)
            n_tbl_merge += 1
            continue
        out_items.append(it)
        last_tab = it
    if n_tbl_merge:
        stats["tables"] -= n_tbl_merge
    return out_items


def _row_anchor(m):
    """表格成员的行锚: 文字用基线(span origin y), 公式图用 bbox 垂直中心。

    必须用基线不能用 bbox y0: 下标/上标的 bbox y0 比主字低/高 3~4pt(CNKI
    表3 实测 3.7pt), 逐对 y0 比较会被下标当桥把相邻行焊死; 基线只差
    ~1pt, 同一视觉行的字(含 CJK/Latin 混排)天然对齐。无 origin(老解析
    路径)退 bbox 底部上提 1/4 高度估计基线。"""
    b = m["bbox"]
    if m["kind"] == "text":
        o = m["span"].get("origin")
        if o:
            return o[1]
        return b[3] - 0.25 * (b[3] - b[1])
    return (b[1] + b[3]) / 2


# 同一视觉行的行锚容差: 下标/上标基线偏移实测可达 ±4.5pt(CNKI 表3 的
# E₃¹ 上标'1'基线比主字高 4.1pt), 同线多 span 抖动 ≤1.6pt, 5pt 内都算
# 同行; 真实行距下限 ~7pt(更小的字号不成表), 余量干净
_LINE_EPS = 5.0
# 带内劈行窗口 = 0.75×行距中位数: 竖跨居中单元格(盆地/气田列, 锚差
# ~0.5×p)并入当前行, 真下一行(≥0.9×p)劈开。对**行首锚**比较且不级联:
# 尾锚/逐对比较会让"下标→下一行主字"的短间隙重新焊起来。
_ROW_MERGE = 0.75
_PITCH_MIN = 4.0


def _table_line_pitch(anchors):
    """行距中位数: 相邻视觉行锚差的众数(0.5pt 桶, 出现 ≥2 次)。

    缺横线表的行距只能从内容行锚差估。用众数不用平均: 竖跨居中单元格
    会在行间插出 ~0.5×p 的伪行距, 平均被拉低; 众数永远落在真实行距桶。
    无众数(各行距互不相同, 稀疏表)退**下中位** —— 行距估高会把真两行
    焊回一行(合成表 [13,21] 取上中位 21 → 窗口 15.75 焊掉 13pt 行距,
    实测翻车), 估低只多劈不误并; 并列时取较大的桶同理(数据行距优先于
    表头小间距)。"""
    diffs = sorted(anchors[i + 1] - anchors[i] for i in range(len(anchors) - 1))
    big = [d for d in diffs if d >= _PITCH_MIN]
    if not big:
        return None
    buckets = {}
    for d in big:
        k = round(d * 2) / 2
        buckets[k] = buckets.get(k, 0) + 1
    k, n = max(buckets.items(), key=lambda kv: (kv[1], kv[0]))
    if n >= 2:
        return k
    return round(big[(len(big) - 1) // 2], 1)


def _fold_centered_lines(lines):
    """折叠竖跨居中单元格伪行(原地)。相邻两段锚差 d1+d2 恰好等于表内
    另一处行距时, 夹在中间的行是竖跨标签(盆地/气田列), 并入前一行。

    为什么 0.75×p 窗口不够: 大表(CNKI 表3, 51 行)里标签差 ~0.5×p 的
    票数远少于真行距, 众数稳; 3-5 行的小表里两段标签差就能把众数拉到
    0.5×p, 窗口跟着缩水, 标签全变 junk 行。结构判据(两段和 ≈ 某处
    行距)不依赖票数。目标行距必须取**配对之后**的差(j > i+1): 标签
    夹在两行之间, 证据(下一行的正常行距)总在后面 —— 否则"表头到首行
    的大间隙"会撞上密排表 8+8=16 的配对, 把真数据行折掉(实测翻车)。
    跨带不折(横线是硬边界), 折叠后重扫(一处折叠会改变相邻差, 可能
    促成下一处)。"""
    changed = True
    while changed:
        changed = False
        n = len(lines)
        if n < 3:
            break
        anchors = [ln[0] for ln in lines]
        diffs = [anchors[i + 1] - anchors[i] for i in range(n - 1)]
        for i in range(n - 2):
            if lines[i][2] != lines[i + 1][2] \
                    or lines[i + 1][2] != lines[i + 2][2]:
                continue
            s = diffs[i] + diffs[i + 1]
            if s < _PITCH_MIN:
                continue
            if any(j > i + 1 and abs(diffs[j] - s) <= 1.5
                   for j in range(n - 1)):
                lines[i][1].extend(lines[i + 1][1])
                del lines[i + 1]
                changed = True
                break
    return lines


def table_rows(page, tab, rows, blobs):
    """行 = 混合式行聚类(横线带硬边界 + 带内行锚聚行); 列优先用横线段
    断点(表格竖线位置), 无断点时用 span/blob 的 x 间隙聚类。单元格可含
    文字+公式图(blob); 跨列合并单元格的续格是 TBL_SPAN 哨兵(writer 转
    w:gridSpan)。"""
    # 顶部 -3 而非 +2: 表头行 bbox 顶常落在首横线上方 1~3pt(A4 财报
    # 实测 107.1 vs 线 105.96), +2 会把整行表头吞掉; 题注与顶线间距
    # 远大于 3pt, 不会被误收。
    in_tab = [r for r in rows
              if tab["rules_y"][0] - 3 < r["y0"] < tab["rules_y"][-1] - 2
              and r["x0"] >= tab["x0"] - 6 and r["x1"] <= tab["x1"] + 8]
    tab_blobs = [b for b in blobs
                 if tab["rules_y"][0] - 3 < (b[1] + b[3]) / 2 < tab["rules_y"][-1] - 2
                 and b[0] >= tab["x0"] - 6 and b[2] <= tab["x1"] + 8]
    if not in_tab and not tab_blobs:
        return None
    members = []
    for r in in_tab:
        for s in r["spans"]:
            if s["text"].strip():
                members.append({"kind": "text", "span": s, "bbox": s["bbox"]})
    for b in tab_blobs:
        members.append({"kind": "img", "bbox": b})
    # 行聚类(混合式, v4.6)。两条前代路线都有实测硬伤:
    # - 纯 10pt y0 逐对比较: 行内下标(bbox y0 比主字低 3.7pt)到下一行
    #   主字只剩 ~9pt <10pt, 相邻行被下标当桥逐对焊死 —— CNKI 表3(行距
    #   12.7pt)五口井并成一行 "MA4-B2HAK1-H4AK1-2AK4-1AK1"、层位列
    #   "KKKKO1111"; 两级表头"主要天然气组分"竖跨两行居中, 同理把表头
    #   焊成一团。且 10pt 对行距 <10pt 的密排表整表焊死。
    # - 纯带式归属(拿 rules_y 当行真值): CNKI 表1 的 rules_y 本身缺横线,
    #   多行落进同一带(串行乱码原样), 且 _cols 随带重算后跨页合并误并。
    # 混合式三步:
    #   1) 成员按行锚聚视觉行(文字=基线, 公式图=bbox 中心); 新行对**行首
    #      锚**比, 不对前一个成员比 —— 链式焊接从机制上不存在。
    #   2) 行距中位数 = 行锚差众数; 窗口 0.75×p 吸并竖跨居中单元格与深
    #      下标, 真下一行劈开。稀疏表行距均匀 2×p 时众数=2p, 窗口自适应
    #      放大, 行照样劈开(带高/1.6×p 那版在这里会把两行焊回一行)。
    #   3) 横线带先分带(rules_y 去重), 跨带的行**永不合并** —— 横线是
    #      行界硬真值, 也是行距估歪时的兜底。
    lines = []
    for m in sorted(members, key=lambda m: (_row_anchor(m), m["bbox"][0])):
        a = _row_anchor(m)
        if lines and a - lines[-1][0] <= _LINE_EPS:
            lines[-1][1].append(m)
        else:
            lines.append([a, [m]])
    # 行锚正名: 行首锚会被行内上标抢走 —— 上标基线比主字高 ~3.5pt, 排序
    # 在前, 把该行与上一行的真间隙缩小同量, 0.75×p 窗口正好误吸(CNKI 表3
    # DP305/DPH302 真行距 11.8pt 被压成表观 9.2 < 9.375)。行的正锚 = 行内
    # 最大字号成员的锚; 公式图不参评(免得高分式图把正文行的锚拉走),
    # 纯图行退行首锚。pitch/分带/并组全部用正锚。
    canon = []
    for a, mem in lines:
        best, ba = None, a
        for m in mem:
            if m["kind"] != "text":
                continue
            sz = m["span"].get("size", 0.0)
            if best is None or sz > best:
                best, ba = sz, _row_anchor(m)
        canon.append([ba, mem])
    # 横线带: rules_y 去重(CNKI p2 实测出现 578.9,578.9 零高带)
    ry = [tab["rules_y"][0]]
    for v in tab["rules_y"][1:]:
        if v - ry[-1] > 0.5:
            ry.append(v)
    nband = len(ry) - 1
    for ln in canon:
        bi = 0
        for i in range(1, nband):
            if ln[0] >= ry[i] - 0.5:
                bi = i
        ln.append(bi)                         # canon 行 = [正锚, 成员, 带号]
    _fold_centered_lines(canon)
    pitch = _table_line_pitch([ln[0] for ln in canon])
    yrows = []
    for a, mem, bi in canon:
        if yrows and yrows[-1][0] == bi and pitch is not None \
                and a - yrows[-1][1] < _ROW_MERGE * pitch:
            yrows[-1][2].extend(mem)          # 并入当前行: 行首正锚不变
        else:
            yrows.append([bi, a, list(mem)])
    row_bands = [grp[0] for grp in yrows]
    yrows = [grp[2] for grp in yrows]
    # 列边界: 优先横线段端点(段间 tiny 竖线stub 的两端聚成一个边界)。
    # 线段必须按本区域的 x 范围过滤 —— 切分后的左右块共享同一批 y, 不滤
    # 会把兄弟块的线段端点混进列边界(合成并排表实测左块列数被撑爆)。
    segs = [(sy, sx0, sx1)
            for sy, sx0, sx1 in _rule_segs(page, tab["rules_y"][0],
                                           tab["rules_y"][-1])
            if sx1 > tab["x0"] + 2 and sx0 < tab["x1"] - 2]
    ends = sorted(x for seg in segs for x in seg[1:])
    bounds = []
    for x in ends:
        if bounds and x - bounds[-1] < 6:
            continue
        bounds.append(x)
    use_seg_cols = len(bounds) >= 4   # ≥3 列
    # 竖线列界(网格表): 横线全是整宽段(端点给不出列界)而内容间隙又被
    # 密排数字焊死时, 贯穿表带的竖线就是权威列界 —— Excel 打印的全框线
    # 表(A4 财报 14 列实测被内容聚类揉成 2 列)靠这路救回。
    vcols = None
    band_h = tab["rules_y"][-1] - tab["rules_y"][0]
    vx = sorted(x for x, y0, y1 in v_rules(
        page, tab["x0"], tab["x1"], tab["rules_y"][0], tab["rules_y"][-1])
        if y1 - y0 >= 0.4 * band_h)
    vbounds = []
    for x in vx:
        if vbounds and x - vbounds[-1] < 6:
            continue
        vbounds.append(x)
    if len(vbounds) >= 2:
        # 竖线可能不全(生成器只画了部分列界): 边界补齐到表左右缘,
        # 否则带外内容整块丢失(A4 财报 p2 的 合计/占比 落在最后一条竖线
        # 以右); 再在每个竖线带内按内容间隙细分(只在带内跑, 不跨带焊列)。
        if vbounds[0] > tab["x0"] + 3:
            vbounds.insert(0, tab["x0"])
        if vbounds[-1] < tab["x1"] - 3:
            vbounds.append(tab["x1"])
        vcols = []
        for a, b in zip(vbounds, vbounds[1:]):
            pts = sorted([[s["bbox"][0], s["bbox"][2]] for r in in_tab
                          for s in r["spans"]
                          if s["text"].strip() and a + 2 <= s["bbox"][0]
                          and s["bbox"][2] <= b + 2] +
                         [[bx0, bx2] for bx0, bx1, bx2 in tab_blobs
                          if a + 2 <= bx0 and bx2 <= b + 2],
                         key=lambda p: p[0])
            inner = []
            for x0, x1 in pts:
                if inner and x0 - inner[-1][1] < 14:
                    inner[-1][1] = max(inner[-1][1], x1)
                else:
                    inner.append([x0, x1])
            if len(inner) >= 2 and len(pts) >= 4:
                cuts = [c[0] for c in inner[1:]]
                prev = a
                for ct in cuts:
                    vcols.append((prev, ct))
                    prev = ct
                vcols.append((prev, b))
            else:
                vcols.append((a, b))
    if len(vbounds) >= 3 and not vcols:
        pass
    if use_seg_cols:
        cols = [(bounds[i], bounds[i + 1]) for i in range(len(bounds) - 1)]
    elif vcols:
        cols = vcols
    else:
        # x 间隙聚类(文本 span + blob 都是占位者)
        pts = sorted([[s["bbox"][0], s["bbox"][2]] for r in in_tab
                      for s in r["spans"] if s["text"].strip()] +
                     [[b[0], b[2]] for b in tab_blobs],
                      key=lambda p: p[0])
        cols = []
        for x0, x1 in pts:
            placed = False
            for c in cols:
                if x0 - c[1] < 14 or (x0 <= c[1] and x1 >= c[0]):
                    c[0] = min(c[0], x0); c[1] = max(c[1], x1)
                    placed = True
                    break
            if not placed:
                cols.append([x0, x1])
        cols.sort()
        merged = []
        for c in cols:
            if merged and c[0] - merged[-1][1] < 4:
                merged[-1][1] = max(merged[-1][1], c[1])
            else:
                merged.append(c)
        cols = merged
    # 父格底下的子列: 部分横线(父格底线)跨过 ≥2 个内容簇时, 线端点给不出
    # 子列界 —— 子列之间没有竖线, 界只体现在内容分布上(Attention 表2:
    # BLEU 父格横线 282.7..365.3 跨 EN-DE/EN-FR 两列, 线端点只给到
    # 365/377, 两个子列的数值全挤进 (283,365) 一格变 "24.639.92")。
    # 判据(边界支持度): 找一条竖直"走廊" c —— ≥3 行的内容在 c 左侧收尾、
    # ≥3 行的内容在 c 右侧起头、横跨 c 的行是少数(父格居中文字本来就会
    # 横跨)→ c 是子列界。不能按 x 排序找相邻间隙: 左右子列的 span 按 x0
    # 排序会交错, 相邻对毫无意义。只劈被父格横线罩住的列。
    if use_seg_cols and segs:
        partial = [(sx0, sx1) for sy, sx0, sx1 in segs
                   if sx1 - sx0 < tab["x1"] - tab["x0"] - 8]
        row_of = {}
        for ri_, grp in enumerate(yrows):
            for m in grp:
                row_of[id(m)] = ri_
        for ci in range(len(cols) - 1, -1, -1):
            if len(cols) > 12:
                break          # 列已爆炸的垃圾表(ResNet p4 框图)不劈子列
            a, b = cols[ci]
            if not any(sx0 <= a + 2 and sx1 >= b - 2 for sx0, sx1 in partial):
                continue
            sin = [(m["bbox"][0], m["bbox"][2], row_of[id(m)])
                   for grp in yrows for m in grp
                   if a + 2 <= (m["bbox"][0] + m["bbox"][2]) / 2 <= b - 2]
            cand = []
            for x0a, x1a, _ in sin:
                for x0b, x1b, _ in sin:
                    if 4 <= x0b - x1a <= 30:
                        cand.append((x1a + x0b) / 2)
            cuts = []
            for c in sorted(cand):
                if cuts and c - cuts[-1] < 4:
                    continue
                left = {r for _, x1, r in sin if x1 <= c + 1}
                right = {r for x0, _, r in sin if x0 >= c - 1}
                both = left & right
                straddle = {r for x0, x1, r in sin if x0 < c - 1 < x1}
                if len(both) >= 3 and len(straddle) <= max(1, len(both) // 3):
                    cuts.append(c)
            if cuts:
                new, prev = [], a
                for ct in cuts:
                    new.append((prev, ct))
                    prev = ct
                new.append((prev, b))
                cols[ci:ci + 1] = new
    rows_out = []
    all_cells = []
    for grp in yrows:
        cells = [[] for _ in cols]
        for m in grp:
            cx = (m["bbox"][0] + m["bbox"][2]) / 2
            ci = min(range(len(cols)),
                     key=lambda k: abs(cx - (cols[k][0] + cols[k][1]) / 2))
            if m["kind"] == "text":
                cells[ci].append(("text", m["span"]))
            else:
                cells[ci].append(("img", m["bbox"]))
        all_cells.append(cells)
    # 两级表头父格(TBL_SPAN 哨兵 → writer 的 w:gridSpan): 带底"部分横线"
    # (段范围不满表宽)的段范围 = 上方带父格的跨列真值。父格文字只
    # 居中在跨列中段, span 自身 x 范围给不出正确跨列(CNKI 表3 父格文字
    # 只落在 6-8 列, 真值 4-9 列写在 264.7 部分横线的段范围里; 语义也对
    # —— CH4~He 六种气体都是"主要天然气组分")。同一 y 的多条部分横线
    # (Attention 表2 的 BLEU / Training Cost 并排父格)按段间隙 <20pt 聚成
    # 各自的段范围。保守闸门, 缺一不发: 下方还有内容带 / 段范围
    # 覆盖 ≥2 列 / 行内覆盖列的内容构成连续块 —— 宁可保持平铺也不写错 span。
    # 曾要求"整带单行", 但英文两级表头的父格行与左侧 "Model" 同带
    # (Attention 表2 实测 BLEU@98 与 Model@106 同带), 整带单行判定使英文
    # 表永远发不出 gridSpan → 放宽为逐行判定; 误发由内容闸兜底(不带
    # 覆盖列内容的行 content 为空, 直接跳过)。
    band_rows = {}
    for ri, bi in enumerate(row_bands):
        band_rows.setdefault(bi, []).append(ri)
    for bi, ris in band_rows.items():
        if bi + 1 >= nband or not any(b > bi for b in row_bands):
            continue
        for ri in ris:
            if len(cols) > 12:
                break      # 列已爆炸的垃圾表(ResNet p4 框图): 列结构本身
            runs = []      # 无语义, 逐行放宽的父格判定会在上面乱发 span
            for sy, sx0, sx1 in sorted(segs):
                if abs(sy - ry[bi + 1]) > 1.5:
                    continue
                if runs and sx0 - runs[-1][1] < 10:
                    runs[-1][1] = max(runs[-1][1], sx1)
                else:
                    runs.append([sx0, sx1])
            covered_union = set()
            for rx0, rx1 in runs:
                if rx1 - rx0 >= tab["x1"] - tab["x0"] - 8:
                    continue                   # 满宽线不界定父格
                covered_union.update(
                    ci for ci in range(len(cols))
                    if cols[ci][0] >= rx0 - 2 and cols[ci][1] <= rx1 + 2)
            if not covered_union or any(
                    all_cells[ri][ci]
                    for ci in range(len(cols)) if ci not in covered_union):
                continue   # 无部分横线 / 行内还有覆盖范围之外的内容(ByteNet
                           # 的型号列)—— 父格行必须整个躺在跨列范围内,
                           # 否则数据行底下的半宽横线会给它乱发 span
            for rx0, rx1 in runs:
                if rx1 - rx0 >= tab["x1"] - tab["x0"] - 8:
                    continue
                covered = [ci for ci in range(len(cols))
                           if cols[ci][0] >= rx0 - 2 and cols[ci][1] <= rx1 + 2]
                if len(covered) < 2:
                    continue
                content = [ci for ci in covered if all_cells[ri][ci]]
                if not content \
                        or content != list(range(content[0], content[-1] + 1)):
                    continue    # 无内容 / 内容多块(并排多父格) → 不发哨兵
                xs = [e[1]["bbox"][0] if e[0] == "text" else e[1][0]
                      for c2 in content for e in all_cells[ri][c2]]
                xe = [e[1]["bbox"][2] if e[0] == "text" else e[1][2]
                      for c2 in content for e in all_cells[ri][c2]]
                v_w = cols[covered[-1]][1] - cols[covered[0]][0]
                if abs((min(xs) + max(xe)) / 2
                       - (cols[covered[0]][0] + cols[covered[-1]][1]) / 2) \
                        > 0.18 * v_w:
                    continue   # 内容没居中在跨列范围里 → 不是父格, 是数据行
                               # (ByteNet 行底下的近满宽线, 内容全靠左)
                host = covered[0]
                for ci in content:
                    if ci != host:
                        all_cells[ri][host].extend(all_cells[ri][ci])
                        all_cells[ri][ci] = []
                for ci in covered:
                    if ci != host:
                        all_cells[ri][ci] = TBL_SPAN
    # 删全表空列
    keep = [ci for ci in range(len(cols))
            if any(cells[ci] for cells in all_cells)]
    for cells in all_cells:
        row_out = []
        for ci in keep:
            cell = cells[ci]
            if cell == TBL_SPAN:
                row_out.append(TBL_SPAN)
                continue
            cell.sort(key=lambda e: e[1]["bbox"][0] if e[0] == "text" else e[1][0])
            runs = []
            for kind_, payload in cell:
                if kind_ == "text":
                    runs.append(("text", payload["text"]))
                else:
                    b = payload
                    runs.append(("img", {"w": b[2] - b[0], "h": b[3] - b[1],
                                         "bbox": b}))
            joined = "".join(p for k_, p in runs if k_ == "text")
            if not runs or not joined.strip() and not any(k_ == "img" for k_, _ in runs):
                row_out.append("")
            else:
                row_out.append(runs)
        if any(c != "" for c in row_out):
            rows_out.append(row_out)
    # 列边界挂回 tab 供跨页续接合并比对列结构(keep 过滤后与行单元格对齐)
    tab["_cols"] = [tuple(cols[i]) for i in keep]
    return rows_out


# =====================================================================
# 4. 生成 docx
# =====================================================================
def _ensure_heading_styles(doc):
    from docx.enum.style import WD_STYLE_TYPE
    from docx.shared import RGBColor
    have = {s.name for s in doc.styles}
    for lvl in (1, 2, 3):
        name = f"Heading {lvl}"
        if name in have:
            continue
        try:
            st = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH, builtin=True)
        except Exception:
            st = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
        st.base_style = doc.styles["Normal"]
        st.font.bold = True
        st.font.size = Pt({1: 14, 2: 12, 3: 12}[lvl])
        st.font.color.rgb = RGBColor(0, 0, 0)


def _set_heading(doc, level, text, center):
    _ensure_heading_styles(doc)
    from docx.shared import RGBColor
    p = doc.add_paragraph(style=f"Heading {level}")
    if center:
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = p.add_run(text)
    run.font.name = "黑体"
    run._element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")
    run.font.bold = True
    run.font.size = Pt({1: 14, 2: 12, 3: 12}[level])
    run.font.color.rgb = RGBColor(0, 0, 0)
    pf = p.paragraph_format
    pf.space_before = Pt(12)
    pf.space_after = Pt(6)
    pf.first_line_indent = Pt(0)
    return p


def _picture_para(doc, path, width_pt, space=4):
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pf = p.paragraph_format
    pf.first_line_indent = Pt(0)
    pf.space_before = Pt(space)
    pf.space_after = Pt(space)
    p.add_run().add_picture(path, width=Pt(min(width_pt, CONTENT_WIDTH_PT)))
    return p


def _omml_para(doc, latex, trusted=False):
    """把 LaTeX 变成 Word 原生公式段落(m:oMath), 双击可在公式编辑器里改。

    转换失败一律返回 None —— 宁可回落到裁图, 也不能丢公式。
    trusted 表示这条 LaTeX 是人工/模型确认过的转写, 可以跳过为 OCR 输出
    设计的"太短就没意义"之类的防护。
    """
    try:
        import latex_omml
    except Exception:
        return None
    els = latex_omml.latex_rows_to_omml(latex, trusted=trusted)
    if not els:
        return None
    # latex2mathml 遇到不认识的控制序列会原样吐进 m:t, Word 里就显示出
    # 一串 "\sumi" 之类的字面量。宁可回落到裁图, 也不能把这种半成品公式
    # 写进正文。
    from lxml import etree                    # noqa: F401  确认依赖在位
    for el in els:
        text = "".join(el.itertext())
        if "\\" in text or not text.strip():
            return None
    p = doc.add_paragraph()
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    pf = p.paragraph_format
    pf.first_line_indent = Pt(0)
    pf.space_before = Pt(4)
    pf.space_after = Pt(4)
    for el in els:
        p._p.append(el)
    _EMITTED["omath"] += len(els)
    return p


def _omml_inline(p, latex, trusted=False):
    """把 LaTeX 作为**行内**公式(m:oMath)追加到段落 p 末尾, 返回是否成功。

    行内公式和显示公式的差别只在段落属性(不居中、不独占一行), OMML 元素
    本身一样。转换失败返回 False, 调用方回落成小图。
    """
    try:
        import latex_omml
    except Exception:
        return False
    els = latex_omml.latex_rows_to_omml(latex, trusted=trusted)
    if not els:
        return False
    for el in els:
        if "\\" in "".join(el.itertext()) or not "".join(el.itertext()).strip():
            return False
    for el in els:
        p._p.append(el)
    _EMITTED["omath"] += len(els)
    return True


# 真正写进文档的 m:oMath 数量。策略层的"转换成功"和"文档里真有公式"是两件
# 事: 转换链依赖 latex2mathml + lxml, 缺依赖或 LaTeX 不合规时 _omml_* 都会
# 静默返回失败并回落成裁图, 而策略报告里的 converted 依然算数。实测踩过 ——
# 换了不含 latex2mathml 的解释器, 报告写"转成 183 条", 文档里 0 条公式。
# 用它来对账, 让报告不可能再虚报。
_EMITTED = {"omath": 0}

# 跨列合并单元格的续格哨兵: writer 见到它就把列数记进前一格的 w:gridSpan
TBL_SPAN = "\x00span\x00"


def _table_borders(table):
    borders = OxmlElement("w:tblBorders")
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), "single")
        el.set(qn("w:sz"), "4")
        el.set(qn("w:color"), "000000")
        borders.append(el)
    table._tbl.tblPr.append(borders)


# ---- 表格美化(2026-10-07 用户拍板: 纯学术三线表, 无底纹无斑马纹) ----
# 顶线底线 1.5pt、表头栏目线 0.75pt、无竖线; 表头加粗+居中+跨页重复;
# 数字列居中/文字列左对齐; 全表 100% 版心宽。
# (表头浅灰底纹与隔行斑马纹按用户反馈移除——"白色和灰色做区分没必要")
_NUM_RE = re.compile(r"^\s*[-+?(]?\s*\d[\d,\s.]*(%\))?\s*[)％%]?\s*$")


def _beautify_table(tab, rows_t, ncols):
    """纯三线表 + 分列对齐(2026-10-07 起无底纹无斑马纹)。rows_t 同 writer 主循环。"""
    # 三线表边框: 覆盖 Table Grid 的全网格
    tblPr = tab._tbl.tblPr
    for old in tblPr.findall(qn("w:tblBorders")):
        tblPr.remove(old)
    borders = OxmlElement("w:tblBorders")
    for edge, val, sz in (("top", "single", "12"), ("bottom", "single", "12"),
                          ("left", "none", "0"), ("right", "none", "0"),
                          ("insideH", "none", "0"), ("insideV", "none", "0")):
        el = OxmlElement(f"w:{edge}")
        el.set(qn("w:val"), val)
        if val != "none":
            el.set(qn("w:sz"), sz)
            el.set(qn("w:color"), "000000")
        borders.append(el)
    tblPr.append(borders)
    # 全表 100% 版心宽
    tblW = tblPr.find(qn("w:tblW"))
    if tblW is None:
        tblW = OxmlElement("w:tblW")
        tblPr.append(tblW)
    tblW.set(qn("w:type"), "pct")
    tblW.set(qn("w:w"), "5000")
    # 数字列识别(数据行里 ≥60% 非空格是纯数字 → 该列居中)
    def _ctext(c):
        if isinstance(c, list):
            return "".join(pp for k, pp in c if k == "text").strip()
        return str(c).strip()

    num_col = []
    for ci in range(ncols):
        vals = [_ctext(r[ci] if ci < len(r) else "")
                for r in rows_t[1:] if ci < len(r)]
        vals = [v for v in vals if v]
        num_col.append(bool(vals) and sum(
            1 for v in vals if _NUM_RE.match(v)) >= 0.6 * len(vals))
    for ri, row in enumerate(rows_t):
        for ci in range(ncols):
            cell = tab.cell(ri, ci)
            tcPr = cell._tc.get_or_add_tcPr()
            if ri == 0:
                # 栏目线: 表头行底边 0.75pt(三线表的中线)
                tcb = OxmlElement("w:tcBorders")
                bt = OxmlElement("w:bottom")
                bt.set(qn("w:val"), "single")
                bt.set(qn("w:sz"), "6")
                bt.set(qn("w:color"), "000000")
                tcb.append(bt)
                # OOXML 顺序: tcBorders 必须在 vAlign 之前, 追加在尾部
                # Word 会判"内容有问题"
                va_el = tcPr.find(qn("w:vAlign"))
                if va_el is not None:
                    va_el.addprevious(tcb)
                else:
                    tcPr.append(tcb)
            # 分列对齐: 数字列居中、文字列左对齐; 已有 jc(gridSpan 宿主)
            # 不动
            if ri > 0:
                want = "center" if num_col[ci] else "left"
                for p_el in cell._tc.findall(qn("w:p")):
                    pPr = p_el.find(qn("w:pPr"))
                    if pPr is not None and pPr.find(qn("w:jc")) is not None:
                        continue
                    jc = OxmlElement("w:jc")
                    jc.set(qn("w:val"), want)
                    p_el.get_or_add_pPr().append(jc)


def _norm_cell(cell):
    if not isinstance(cell, list):
        return ""
    return re.sub(r"\s+", "", "".join(p for k_, p in cell if k_ == "text"))


def _row_is_repeat_header(hdr, row):
    """续表首行是否为重复表头: 逐列归一化后互相包含即算命中。

    必须用**包含**而非相等——CNKI 续表的表头行常和相邻数据行被行聚类
    并成一行("井号"提取出来时是"城井号3-15-15"), 相等判据永远失配。
    """
    vals = [_norm_cell(c) for c in hdr]
    tgt = [_norm_cell(c) for c in row]
    pairs = [(h, t) for h, t in zip(vals, tgt) if h]
    if not pairs:
        return False
    hit = sum(1 for h, t in pairs if h in t or t in h)
    return hit >= max(2, int(0.7 * len(pairs)))


def _table_continues(a, b):
    """b 是否为 a 跨页的续表: a 贴上页页底 + b 贴下页页顶 + x 重叠 +
    列结构相容(列数同、列中心偏差 ≤25pt)。全部几何判据, 缺一不并。"""
    if b["page"] != a.get("last_page", a["page"]) + 1:
        return False
    # 链式合并(3+ 页)时判"贴页底"要看**最后一段**的底, 不是首段的
    ry_a = a.get("tail_rules_y") or a.get("rules_y")
    ph = a.get("tail_page_h") or a.get("page_h")
    ry_b = b.get("rules_y")
    if not ry_a or not ry_b or not ph:
        return False
    if ry_a[-1] < ph - 95:                   # 上段没贴页底 → 不是跨页断开
        return False
    if ry_b[0] > 115:                        # 下表没贴页顶
        return False
    ov = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
    if ov < 0.8 * min(a["x1"] - a["x0"], b["x1"] - b["x0"]):
        return False
    ca, cb = a.get("cols"), b.get("cols")
    if not ca or not cb or len(ca) != len(cb) or len(ca) < 2:
        return False
    # 列中心容差 25pt: 无竖线表的列界靠 x 间隙聚类, 依赖当页内容——
    # 实测同一张 CNKI 表跨页聚类漂 17~21pt(≈4% 表宽), 12pt 会漏并
    for (x0a, x1a), (x0b, x1b) in zip(ca, cb):
        if abs((x0a + x1a) / 2 - (x0b + x1b) / 2) > 25:
            return False
    return True


def _merge_table(a, b):
    """把续表 b 并进 a: 丢"续表"行 + 模糊去重表头, 首行设跨页重复。"""
    rows = list(b["rows"])
    while rows:
        txt = " ".join(filter(None, (_norm_cell(c) for c in rows[0]))).strip()
        if re.match(r"^续\s*表", txt):
            rows.pop(0)
            continue
        if a["rows"] and _row_is_repeat_header(a["rows"][0], rows[0]):
            rows.pop(0)
            continue
        break
    a["rows"] += rows
    a["repeat_header"] = True
    a["last_page"] = b["page"]
    a["tail_rules_y"] = list(b["rules_y"])
    a["tail_page_h"] = b["page_h"]


def _table_continues_h(a, b):
    """b 是否为 a **横向分页**的右片: Excel 宽表"先横后纵"打印, 每页是
    同一行带的列切片(A4 财报 14 列横切 3 页实测)。判据全几何+结构:
    连续页 + 表带 y 同位 + 横线行数同构 + 行数相等 + 表头列互不重复
    (纵向续表的表头会重复, 横向切片各带各的列, 天然分流) + 带高不过
    六成页高(整页大表不同页同位时误并防线) + 左片贴右缘右片贴左缘。"""
    if b["page"] != a.get("last_page", a["page"]) + 1:
        return False
    ra = a.get("tail_rules_y") or a.get("rules_y")
    rb = b.get("rules_y")
    if not ra or not rb or not a.get("page_h"):
        return False
    if len(ra) != len(rb) or len(ra) < 3:       # 行结构不同构(无框线表)
        return False
    if abs(ra[0] - rb[0]) > 15 or abs(ra[-1] - rb[-1]) > 15:
        return False                             # 表带不同位
    rows_a, rows_b = a.get("rows"), b.get("rows")
    if not rows_a or not rows_b or len(rows_a) != len(rows_b) or len(rows_a) < 2:
        return False
    if ra[-1] - ra[0] > 0.6 * a["page_h"]:       # 整页高的大表不是行带切片
        return False
    if a["x1"] < 460 or b["x0"] > 170:           # 不贴左右缘不是打印切片
        return False
    ha = [_norm_cell(c) for c in rows_a[0] if _norm_cell(c)]
    hb = [_norm_cell(c) for c in rows_b[0] if _norm_cell(c)]
    if not ha or not hb:
        return False
    rep = sum(1 for h in hb if h in ha)          # 纵向续表/每页同表会重复
    if rep >= max(1, int(0.5 * len(hb))):
        return False
    return True


def _merge_table_h(a, b):
    """横向切片 b 并进 a: 行 i 直接右接 b 的列, 表头同样拼接(各片表头是
    各自的列名, 不能丢)。列边界坐标是页内的, 跨页拼接无意义 → 置 None
    (顺带阻断后续纵向续接误判)。"""
    a["rows"] = [list(ra) + list(rb)
                 for ra, rb in zip(a["rows"], b["rows"])]
    a["cols"] = None
    a["last_page"] = b["page"]
    a["tail_rules_y"] = list(b["rules_y"])
    a["tail_page_h"] = b["page_h"]


def build_docx(items, reference, out_path, table_style="booktabs"):
    doc = Document(reference) if reference else Document()
    body = doc.element.body
    for child in list(body):
        if child.tag != qn("w:sectPr"):
            body.remove(child)
    doc.styles["Normal"].paragraph_format.line_spacing = 1.25

    def add_para(text_runs, indent):
        p = doc.add_paragraph()
        p.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        pf = p.paragraph_format
        pf.first_line_indent = Pt(21) if indent else Pt(0)
        pf.space_after = Pt(0)
        for kind, payload in text_runs:
            if kind == "text":
                p.add_run(payload)
            elif payload.get("latex") and _omml_inline(
                    p, payload["latex"],
                    trusted=payload.get("latex_trusted", False)):
                pass                       # 已作为行内公式写进段落
            else:
                p.add_run().add_picture(payload["path"],
                                        width=Pt(min(payload["w"], 300)))
        return p

    for it in items:
        t = it["type"]
        if t == "title":
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_before = Pt(6)
            p.paragraph_format.space_after = Pt(6)
            r = p.add_run(it["text"])
            r.font.name = "黑体"
            r._element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")
            r.font.bold = True
            r.font.size = Pt(15)
        elif t == "heading":
            _set_heading(doc, it["level"], it["text"], center=(it["level"] == 1))
        elif t == "pseudo":
            p = add_para([("text", it["text"])], indent=False)
            for r in p.runs:
                r.font.bold = True
        elif t == "caption":
            p = doc.add_paragraph()
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.first_line_indent = Pt(0)
            p.paragraph_format.space_before = Pt(3)
            p.paragraph_format.space_after = Pt(3)
            p.add_run(it["text"])
        elif t == "formula":
            if it.get("latex"):
                if _omml_para(doc, it["latex"],
                              trusted=it.get("math_trusted", False)) is None:
                    _picture_para(doc, it["img"], it["w"])  # 转换失败回落裁图
            else:
                _picture_para(doc, it["img"], it["w"])
        elif t == "figure":
            _picture_para(doc, it["img"], it["w"], space=6)
        elif t == "para":
            add_para(it["runs"], indent=it["first_indent"])
        elif t == "table":
            rows_t = [r for r in it["rows"] if any(c for c in r)]
            if not rows_t:
                continue
            ncols = max(len(r) for r in rows_t)
            tab = doc.add_table(rows=len(rows_t), cols=ncols)
            # 统一表样式: 输出里所有表一个模样 —— 首行=表头(加粗+居中+
            # Word 原生跨页重复, 续表翻页自动带表头, 不用手动插"续表"行),
            # 全部单元格紧凑单倍行距、零段距、垂直居中。边框统一走
            # Table Grid / _table_borders。
            # 表头行数: 从首行往下连续"无数字数据"的行都算表头 —— 两级
            # 表头的子行(CH4/C2H6… 列名)也要跨页重复, 否则续页只见父格
            # 不见列名(CNKI 表3 实测)。上限 3 行防呆。
            n_head = 0
            for r in rows_t:
                if sum(1 for c in r if isinstance(c, str)
                       and c.strip() and _NUM_RE.match(c)) >= 2:
                    break
                n_head += 1
            for hri in range(min(n_head, 3)):
                trPr = tab.rows[hri]._tr.get_or_add_trPr()
                if trPr.find(qn("w:tblHeader")) is None:
                    trPr.append(OxmlElement("w:tblHeader"))
            try:
                tab.style = doc.styles["Table Grid"]
            except KeyError:
                _table_borders(tab)
            if table_style == "booktabs":
                _beautify_table(tab, rows_t, ncols)
            for ri, row in enumerate(rows_t):
                for ci in range(ncols):
                    cell_val = row[ci] if ci < len(row) else ""
                    if cell_val == TBL_SPAN:
                        continue            # 续格不填内容, 下面并进宿主格
                    cell = tab.cell(ri, ci)
                    p0 = cell.paragraphs[0]
                    p0.paragraph_format.first_line_indent = Pt(0)
                    p0.paragraph_format.space_after = Pt(0)
                    p0.paragraph_format.line_spacing = 1.0
                    tcPr = cell._tc.get_or_add_tcPr()
                    va = OxmlElement("w:vAlign")
                    va.set(qn("w:val"), "center")
                    tcPr.append(va)
                    if isinstance(cell_val, list):
                        for kind_, payload in cell_val:
                            if kind_ == "text":
                                p0.add_run(payload)
                            else:
                                p0.add_run().add_picture(
                                    payload["path"],
                                    width=Pt(min(payload["w"], 120)))
                    else:
                        p0.add_run(cell_val)
                    if ri == 0:
                        p0.alignment = WD_ALIGN_PARAGRAPH.CENTER
                        for r in p0.runs:
                            r.font.bold = True
                # 跨列合并(内容填完再做, tc 索引才不漂): 宿主格记
                # w:gridSpan, 续格的 w:tc 整个删除
                tr = tab.rows[ri]._tr
                tcs = list(tr.tc_lst)
                host, spans, kill = None, {}, []
                for ci in range(ncols):
                    val = row[ci] if ci < len(row) else ""
                    if val == TBL_SPAN:
                        if host is not None:
                            spans[host] = spans.get(host, 1) + 1
                        kill.append(ci)
                        continue
                    host = ci
                for ci in sorted(kill, reverse=True):
                    if ci < len(tcs):
                        tr.remove(tcs[ci])
                for ci, extra in spans.items():
                    if ci < len(tcs):
                        gs = OxmlElement("w:gridSpan")
                        gs.set(qn("w:val"), str(extra))
                        tcs[ci].get_or_add_tcPr().append(gs)
                        # 父格文字在跨列范围内居中(与源 PDF 排版一致)
                        for p_el in tcs[ci].findall(qn("w:p")):
                            pPr = p_el.get_or_add_pPr()
                            jc = pPr.find(qn("w:jc"))
                            if jc is None:
                                jc = OxmlElement("w:jc")
                                pPr.append(jc)
                            jc.set(qn("w:val"), "center")
            sp = doc.add_paragraph()
            sp.paragraph_format.space_after = Pt(0)
        elif t == "code":
            tab = doc.add_table(rows=1, cols=1)
            _table_borders(tab)
            cell = tab.cell(0, 0)
            first = True
            for r0 in it["rows"]:
                p = cell.paragraphs[0] if first else cell.add_paragraph()
                first = False
                p.paragraph_format.first_line_indent = Pt(0)
                p.paragraph_format.space_after = Pt(0)
                p.paragraph_format.line_spacing = 1.0
                r = p.add_run(r0["text"].rstrip())
                r.font.name = "Consolas"
                r._element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
                r.font.size = Pt(8.5)
            sp = doc.add_paragraph()
            sp.paragraph_format.space_after = Pt(0)
    doc.save(out_path)


# =====================================================================
# 5. 主流程
# =====================================================================
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--reference", help="参考模板 docx(样式/页边距来源)")
    ap.add_argument("--math", default="native",
                    choices=["off", "native", "glyph", "ocr", "both", "p2t"],
                    help="公式策略: native=证据链即时转原生公式(默认); "
                         "p2t=native+pix2tex 识别复杂公式(慢, AI 建议核对); "
                         "off=全部裁图")
    ap.add_argument("--math-min-conf", type=float, default=None,
                    help="公式识别置信度下限, 低于则回落到裁图")
    ap.add_argument("--math-min-margin", type=float, default=None,
                    help="最优/次优区分度下限, 低于则回落到裁图")
    ap.add_argument("--math-report", help="把逐公式判定结果写成 JSON")
    ap.add_argument("--math-manifest",
                    help="转写清单 json(extract_formula_crops.py 生成); "
                         "latex 字段已回填的条目直接采信, 优先于自动识别")
    ap.add_argument("--table-style", default="booktabs",
                    choices=["booktabs", "grid"],
                    help="表格样式: booktabs=学术三线表(默认), "
                         "grid=全网格")
    args = ap.parse_args()

    media_dir = tempfile.mkdtemp(prefix="rebuild_media_")
    pdf = fitz.open(args.pdf)
    stats = {"formulas": 0, "inline_math": 0, "text_formulas": 0,
             "text_inline_math": 0, "math_native": 0, "tables": 0, "figures": 0,
             "code_blocks": 0, "headings": 0, "paras": 0}
    items = assemble(pdf, media_dir, stats)
    if args.math == "off":
        # off = 全部裁图(纯净回退): 摘掉证据链/清单在 assemble 时挂的 latex
        for it in items:
            if it.get("type") == "formula":
                it.pop("latex", None)
                it.pop("latex_trusted", None)
            for run in (it.get("runs") or []):
                if run[0] == "img" and isinstance(run[1], dict):
                    run[1].pop("latex", None)
                    run[1].pop("latex_trusted", None)
    for f in stats.get("fragment_falls", ()):
        print("[table] p%d y=%d 疑似公式碎片堆(算子 %.0f%%, CJK %.0f%%, %d 格)"
              " → 已统一裁图: %s"
              % (f["page"], f["y"], f["op"] * 100, f["cjk"] * 100,
                 f["cells"], f["preview"]), file=sys.stderr)

    report = None
    if args.math != "off" or args.math_manifest:
        import math_pipeline
        import latex_omml
        # 依赖缺失要吵出来。静默降级成"全是图片"是最坏的结果: 用户以为拿到了
        # 可编辑公式, 打开却发现还是图, 而报告显示成功。
        if not latex_omml.omml_available():
            print("[math] 错误: 当前解释器缺 latex2mathml 或 lxml, 公式无法转成 "
                  "OMML, 会全部回落为裁图。请换用装了依赖的解释器:\n"
                  "  python -m pip install -r requirements.txt", file=sys.stderr)
        if latex_omml._find_xslt() is None:
            print("[math] 提示: 未找到 Office 的 MML2OMML.XSL, 将使用内置兜底"
                  "转换器(覆盖范围略窄), 结果仍然可编辑。", file=sys.stderr)
        mtab, skips = {}, {}
        if args.math_manifest:
            mtab, filled, total, skips = math_pipeline.load_manifest(
                args.math_manifest)
            print("[math] 转写清单: %d/%d 条已填 latex, %d 条标记跳过"
                  % (filled, total, len(skips)))
        kw = {}
        if args.math_min_conf is not None:
            kw["min_conf"] = args.math_min_conf
        if args.math_min_margin is not None:
            kw["min_margin"] = args.math_min_margin
        report = math_pipeline.resolve(pdf, items, args.math,
                                      media_dir=media_dir, verbose=True,
                                      manifest=mtab, skips=skips, **kw)
        out_report = args.math_report or (os.path.splitext(args.out)[0]
                                          + "_math.json")

    build_docx(items, args.reference, args.out,
               table_style=args.table_style)

    if report:
        # 对账必须在写盘之后: 报告写的是策略层判定, 而文档里到底有没有公式
        # 要等 build_docx 把 OMML 真写进去才知道。两者不一致时以文档为准。
        report["emitted_omml"] = _EMITTED["omath"]
        report["editable"] = _EMITTED["omath"]
        math_pipeline.write_report(report, out_report)
        stats["formulas_editable"] = _EMITTED["omath"]
        if report["converted"] and not _EMITTED["omath"]:
            print("[math] 警告: 策略层判定 %d 条可转, 但文档里一条公式都没写进去 "
                  "—— 转换链不可用, 已全部回落为裁图。"
                  % report["converted"], file=sys.stderr)
        elif _EMITTED["omath"] > report["converted"]:
            # 证据链(math_evidence)在 assemble 时直接填的 latex 不走策略层,
            # 所以实际写入多于策略层判定是正常形态
            print("[math] 提示: 策略层判定 %d 条, 实际写入 %d 条原生公式"
                  "（含证据链直转）。"
                  % (report["converted"], _EMITTED["omath"]), file=sys.stderr)
        elif _EMITTED["omath"] < report["converted"]:
            print("[math] 提示: 策略层判定 %d 条可转, 实际写入 %d 条, "
                  "差额已回落为裁图。"
                  % (report["converted"], _EMITTED["omath"]), file=sys.stderr)

    print(json.dumps({"pages": len(pdf), "items": len(items), **stats},
                     ensure_ascii=False, indent=1))
    if report:
        print(json.dumps({"math_policy": report["policy"],
                          "formulas_in_doc": report["total"],
                          "editable_in_doc": report["editable"],
                          "policy_converted": report["converted"]},
                         ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
