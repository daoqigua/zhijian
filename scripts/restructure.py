#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf2docx-spec :: restructure.py  (v3 结构重整层)
------------------------------------------------------------
把 pdf2docx 引擎产物的"坐标式版面结构性缺陷"一次性整理为可编辑语义结构。
逻辑源自早期一次性整理脚本 fix.py(v2),去硬编码后回灌为通用结构重整层。

针对 pdf2docx 的已知通病:
  - 段前距滥用(space_before 最大可达 356.9pt,把字顶回原 PDF y 坐标)
  - 段落碎成一行一段(32 段 ≤5 字)
  - 页码混入正文(19 个纯数字段)
  - <w:tab/> 残留(PDF 横向留白变独立 tab 元素)
  - continuous 分节符冗余(每页一个)
  - 公式碎片表(PDF 把公式各组分单元格摆放)
  - 目录点线残留(·× N)

    执行顺序(严格,错序会破坏结构):
      clean_tabs → clean_dots → apply_legend_map → remove_section_breaks
      → remove_page_numbers → rescue_single_row_text_tables
      → merge_broken_paragraphs → remove_empty_paragraphs
      → remove_tailing_fragments → split_heading_lines → promote_subsections
      → rebuild_toc → normalize_abusive_layout → row_heights/line_spacing
      → apply_layout_specials

用法(独立运行,替代 fix.py):
  python restructure.py --in in.docx --out out.docx
  python restructure.py --in in.docx --out out.docx --apply-default-layout
  python restructure.py --in in.docx --out out.docx --spec spec.json
  python restructure.py --in in.docx --out out.docx --legend-map legend.json
"""
import argparse
import json
import re
import statistics
from copy import deepcopy

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.text.paragraph import Paragraph


# =====================================================================
# 常量(全部去硬编码,可由 options 覆盖)
# =====================================================================
END_PUNCT = "。；！？…"
DEFAULT_LIST_NUM_MAX = 20
DEFAULT_LEGEND_MAXLEN = 10
DEFAULT_SUBSEC_MAXLEN = 25
SUBSEC_RE = re.compile(r"^\d{1,2}(?:\.\d{1,2})+\s*\S.{0,18}$")
CHAPTER_RE = re.compile(r"^[一二三四五六七八九十]{1,3}\s*、\s*\S{1,20}$")
CHAPTER_PREFIX_RE = re.compile(r"^([一二三四五六七八九十]{1,3}\s*、\s*\S{1,12})\s+(\S.{0,18})$")
SENT_PUNCT_RE = re.compile(r"[，。；：、（）,;:]")
HEI_FONT_RE = re.compile(r"hei|黑", re.I)
CAPTION_RE = re.compile(r"^\s*(图|表|Figure|Table|Fig\.?)\s*\d")
TOC_COUNT_THRESHOLD = 5

# CJK 合理默认排版(--apply-default-layout 时用)
DEFAULTS_CJK = {
    "line_spacing": 1.25,
    "first_line_indent_pt": 21,
    "alignment": "justify",
    "space_before_pt": 0,
    "space_after_pt": 0,
}
# Latin 合理默认排版
DEFAULTS_LATIN = {
    "line_spacing": 1.15,
    "first_line_indent_pt": 0,
    "alignment": "left",
    "space_before_pt": 0,
    "space_after_pt": 6,
}
# 滥用阈值(救援模式钳制,不施加新排版)
ABUSE_THRESHOLDS = {
    "max_space_before_pt": 50,
    "max_space_after_pt": 24,
    "max_first_line_indent_pt": 100,
    "min_first_line_indent_pt": -36,
}

CJK_PUNCT = "。，；：！？、（）《》“”‘’"


# =====================================================================
# 1. 工具函数(去 fix.py 全局 d/body 依赖,改接收参数)
# =====================================================================
def _p_text(el) -> str:
    """段落 XML 元素 → 纯文本(遍历 w:t 子节点)。"""
    return "".join(n.text or "" for n in el.iter() if n.tag == qn("w:t"))


def _p_has_br(el) -> bool:
    """是否含 w:br(软换行)。"""
    return el.find(".//" + qn("w:br")) is not None


def _p_has_page_break(el) -> bool:
    """是否含分页符(w:br type=page 或 lastRenderedPageBreak)。"""
    for br in el.iter(qn("w:br")):
        if br.get(qn("w:type")) == "page":
            return True
    return el.find(".//" + qn("w:lastRenderedPageBreak")) is not None


def _p_has_drawing(el) -> bool:
    """是否含图/图片/对象。"""
    return any(el.find(".//" + qn(t)) is not None
               for t in ("w:drawing", "w:pict", "w:object"))


def _p_style(el) -> str:
    """段落 styleId,空返 'Normal'。"""
    ppr = el.find(qn("w:pPr"))
    if ppr is None:
        return "Normal"
    st = ppr.find(qn("w:pStyle"))
    return (st.get(qn("w:val")) if st is not None else None) or "Normal"


def _is_cjk(ch: str) -> bool:
    """单字符是否 CJK 或中文标点。"""
    return bool(ch) and ("\u4e00" <= ch <= "\u9fff" or ch in CJK_PUNCT)


def _near(el, direction: str) -> str:
    """取邻近 w:t 节点的文本(prev/next)。"""
    node = el.getprevious() if direction == "prev" else el.getnext()
    while node is not None:
        if node.tag == qn("w:t"):
            return node.text or ""
        node = node.getprevious() if direction == "prev" else node.getnext()
    return ""


def _iter_body_paragraphs(doc):
    """body 直接子级段落(不含单元格内)。"""
    body = doc.element.body
    for el in body:
        if el.tag == qn("w:p"):
            yield el


def _iter_all_paragraphs(doc):
    """全树段落(含表格单元格内)。"""
    yield from doc.element.body.iter(qn("w:p"))


def _set_style(el, style_id: str) -> None:
    """设段落 styleId。"""
    ppr = el.find(qn("w:pPr"))
    if ppr is None:
        ppr = OxmlElement("w:pPr")
        el.insert(0, ppr)
    st = ppr.find(qn("w:pStyle"))
    if st is None:
        st = OxmlElement("w:pStyle")
        ppr.insert(0, st)
    st.set(qn("w:val"), style_id)


def _set_run_size(el, pt: float) -> None:
    """设段落所有 run 的字号(pt)+ 加粗。"""
    for r in el.iter(qn("w:r")):
        rpr = r.find(qn("w:rPr"))
        if rpr is None:
            rpr = OxmlElement("w:rPr")
            r.insert(0, rpr)
        for tag in ("w:sz", "w:szCs"):
            node = rpr.find(qn(tag))
            if node is None:
                node = OxmlElement(tag)
                rpr.append(node)
            node.set(qn("w:val"), str(int(pt * 2)))
        if rpr.find(qn("w:b")) is None:
            rpr.append(OxmlElement("w:b"))


def _make_toc_field_paragraph():
    """造 Word 自动 TOC 域段落(fldChar begin/instrText/separate/end)。"""
    p = OxmlElement("w:p")
    ppr = OxmlElement("w:pPr")
    p.append(ppr)

    def add_run(nodes):
        r = OxmlElement("w:r")
        for n in nodes:
            r.append(n)
        p.append(r)

    def fldchar(t):
        e = OxmlElement("w:fldChar")
        e.set(qn("w:fldCharType"), t)
        return e

    add_run([fldchar("begin")])
    it = OxmlElement("w:instrText")
    it.set(qn("xml:space"), "preserve")
    it.text = ' TOC \\o "1-3" \\h \\z \\u '
    add_run([it])
    add_run([fldchar("separate")])
    t = OxmlElement("w:t")
    t.text = "【在 Word 中按 Ctrl+A 再按 F9 生成目录】"
    add_run([t])
    add_run([fldchar("end")])
    return p


def _detect_profile(doc) -> str:
    """文档主体语种判定:抽样前 50 段 CJK 占比 >30% 返 'cjk' 否则 'latin'。"""
    cjk_count = 0
    total = 0
    for i, el in enumerate(_iter_all_paragraphs(doc)):
        if i >= 50:
            break
        txt = _p_text(el)
        for ch in txt:
            total += 1
            if "\u4e00" <= ch <= "\u9fff":
                cjk_count += 1
    if total == 0:
        return "latin"
    return "cjk" if cjk_count / total > 0.30 else "latin"


def _alignment_value(value):
    """对齐名 → WD_ALIGN_PARAGRAPH 枚举。"""
    if value is None:
        return None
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
    return values.get(normalized)


# =====================================================================
# 2. 结构清理层(严格顺序)
# =====================================================================
def clean_tabs(doc) -> int:
    """清 <w:tab/>(中文上下文删/英文替空格)。全树遍历(含单元格)。

    **只准动 w:r 直属的制表符**: w:pPr/w:tabs 里的 w:tab 是**制表位定义**
    (带 w:val/w:pos 属性), 早年无差别遍历把它替换成 <w:t> 会在段落属性里
    塞进文本元素 —— schema 违规, Word 直接报"文件损坏" (CNKI 期刊版面
    制表位密集, 97 处全中; 简历类无制表位所以测试集从未暴露, 批测 XML
    审计也不查 Word 可开性)。"""
    body = doc.element.body
    n = 0
    for tab in list(body.iter(qn("w:tab"))):
        parent = tab.getparent()
        if parent.tag != qn("w:r"):
            continue                 # 制表位定义(w:pPr/w:tabs)不许碰
        if _is_cjk(_near(tab, "prev")[-1:]) and _is_cjk(_near(tab, "next")[:1]):
            parent.remove(tab)
        else:
            node = OxmlElement("w:t")
            node.set(qn("xml:space"), "preserve")
            node.text = " "
            parent.replace(tab, node)
        n += 1
    return n


def clean_dots_and_literal_tabs(doc) -> int:
    """清字面 \\t + 目录点线(·×N)。全树 w:t 遍历。"""
    body = doc.element.body
    n = 0
    for el in body.iter(qn("w:t")):
        txt = el.text or ""
        new = txt.replace("\t", "")
        if re.search(r"[·．]{3,}", new):
            n += 1
            new = re.sub(r"[·．]{3,}", "", new)
        if new != txt:
            el.text = new
    return n


def apply_legend_map(doc, legend_map: dict) -> int:
    """按映射表补全被 PDF 切断的图例文字(默认空字典=无操作)。"""
    if not legend_map:
        return 0
    n = 0
    for el in _iter_all_paragraphs(doc):
        for r in el.iter(qn("w:t")):
            t = (r.text or "").strip()
            if t in legend_map:
                r.text = legend_map[t]
                n += 1
    return n


def remove_section_breaks(doc, policy: str = "collapse_continuous") -> dict:
    """合并冗余分节符(必须早于 merge)。

    policy:
      - collapse_continuous(默认):合并无 header/footer 引用的中间分节符
      - collapse_all_to_one:同上但更激进
      - off:不动
    """
    if policy == "off":
        return {"before": len(doc.sections), "after": len(doc.sections), "removed": 0}

    before = len(doc.sections)
    if before <= 1:
        return {"before": before, "after": before, "removed": 0}

    body = doc.element.body
    removed = 0
    # 段落 pPr 内的 sectPr(中间节)
    for ppr in list(body.iter(qn("w:pPr"))):
        sp = ppr.find(qn("w:sectPr"))
        if sp is None:
            continue
        # 有 header/footer 引用则跳过(避免丢页眉页脚差异)
        has_ref = (sp.find(qn("w:headerReference")) is not None
                   or sp.find(qn("w:footerReference")) is not None)
        if has_ref:
            continue
        ppr.remove(sp)
        removed += 1

    return {"before": before, "after": before - removed, "removed": removed}


def remove_page_numbers(doc) -> int:
    """删孤立纯数字段(保留含图)。body 直接子级。"""
    body = doc.element.body
    n = 0
    for el in list(_iter_body_paragraphs(doc)):
        if re.fullmatch(r"\d{1,3}", _p_text(el).strip()) and not _p_has_drawing(el):
            body.remove(el)
            n += 1
    return n


def _para_heading_weight(el):
    """段落主导字号(pt)与加粗/黑体标记(合并保护用)。"""
    best = 0.0
    bold = hei = False
    for rpr in el.iter(qn("w:rPr")):
        sz = rpr.find(qn("w:sz"))
        if sz is not None:
            try:
                best = max(best, int(sz.get(qn("w:val"))) / 2.0)
            except (TypeError, ValueError):
                pass
        if rpr.find(qn("w:b")) is not None:
            bold = True
        f = rpr.find(qn("w:rFonts"))
        if f is not None and any(
                HEI_FONT_RE.search(f.get(qn(a)) or "")
                for a in ("w:ascii", "w:eastAsia", "w:hAnsi")):
            hei = True
    return best, bold, hei


def _looks_like_heading(el, med):
    """主导字号 ≥正文中位×1.15 且 黑体/加粗 → 视为标题段(不参与合并)。"""
    if med is None:
        return False
    size, bold, hei = _para_heading_weight(el)
    return size >= med * 1.15 and (bold or hei)


def _should_merge(pt, nt, ps, ns, pbr, p_page_br, list_num_max,
                  p_head=False, n_head=False) -> bool:
    """合并判定(搬 fix.py L167-185 + 分页/标题/文献条目保护)。"""
    if ps != "Normal" or ns != "Normal":
        return False
    if not pt.strip() or not nt.strip():
        return False
    if pbr:
        return False
    if p_page_br:
        return False
    if p_head or n_head:
        return False
    if re.fullmatch(r"\d{1,3}", nt.strip()):
        return False
    # v3.1 标题保护: 章节/小节标题不做合并桥(前侧)也不被吞(后侧)。
    # 实测缺陷: "6.1需求与价格的预测"、"十、参考文献" 作为独立段被并进正文,
    # 后者连锁吞掉整个文献列表和 "十一、附录"。
    pt_s, nt_s = pt.strip(), nt.strip()
    if CHAPTER_RE.match(pt_s) or SUBSEC_RE.match(pt_s):
        return False
    if CHAPTER_RE.match(nt_s):
        return False
    # v3.1 新文献条目 "[N]" 不并入上段(文献续行 "34." 仍允许并回)
    if re.match(r"^\s*[\[［]\d{1,3}[\]］]", nt):
        return False
    pt_rstrip = pt.rstrip()
    if pt_rstrip and pt_rstrip[-1] in END_PUNCT:
        return False
    if pt_rstrip and pt_rstrip[-1] in "：:":
        return False
    m = re.match(r"^\s*(\d{1,2})\s*[.、．）)]", nt)
    if m and int(m.group(1)) <= list_num_max:
        return False
    if re.match(r"^\s*[•·－\-—]", nt):
        return False
    if re.match(r"^\s*[图表]\s*\d", nt):
        return False
    return True


def _merge_into(pa, pb) -> None:
    """把 pb 的非 pPr 子节点 append 到 pa,删 pb。"""
    for child in list(pb):
        if child.tag == qn("w:pPr"):
            continue
        pa.append(child)
    pb.getparent().remove(pb)


def merge_broken_paragraphs(doc, list_num_max: int = DEFAULT_LIST_NUM_MAX) -> int:
    """合并断行段(body 直接子级连续段落组)。"""
    med = _median_body_pt(doc)
    body = doc.element.body
    groups, cur = [], []
    for ch in list(body):
        if ch.tag == qn("w:p"):
            cur.append(ch)
        else:
            if cur:
                groups.append(cur)
                cur = []
    if cur:
        groups.append(cur)

    n = 0
    for grp in groups:
        i = 0
        while i < len(grp) - 1:
            if _should_merge(_p_text(grp[i]), _p_text(grp[i + 1]),
                             _p_style(grp[i]), _p_style(grp[i + 1]),
                             _p_has_br(grp[i]), _p_has_page_break(grp[i]),
                             list_num_max,
                             p_head=_looks_like_heading(grp[i], med),
                             n_head=_looks_like_heading(grp[i + 1], med)):
                _merge_into(grp[i], grp[i + 1])
                grp.pop(i + 1)
                n += 1
            else:
                i += 1
    return n


def remove_empty_paragraphs(doc) -> int:
    """删空段(保留含图)。body 直接子级。"""
    body = doc.element.body
    n = 0
    for el in list(_iter_body_paragraphs(doc)):
        if not _p_text(el).strip() and not _p_has_drawing(el):
            body.remove(el)
            n += 1
    return n


def remove_tailing_fragments(doc, max_len: int = 2) -> int:
    """删切词残尾(表后+N.N 小节前的 ≤max_len 字碎片)。body 直接子级。"""
    body = doc.element.body
    children = [c for c in body if c.tag in (qn("w:p"), qn("w:tbl"))]
    n = 0
    for i, el in enumerate(children):
        if el.tag != qn("w:p"):
            continue
        t = _p_text(el).strip()
        if not (0 < len(t) <= max_len) or _p_has_drawing(el):
            continue
        if _p_style(el) != "Normal":
            continue
        prev_is_tbl = i > 0 and children[i - 1].tag == qn("w:tbl")
        nxt_txt = ""
        if i + 1 < len(children) and children[i + 1].tag == qn("w:p"):
            nxt_txt = _p_text(children[i + 1]).strip()
        if prev_is_tbl and re.match(r"^\d+\.\d+", nxt_txt):
            body.remove(el)
            n += 1
    return n


def _median_body_pt(doc):
    """全文档 run 字号中位数(正文口径),无字号信息返回 None。"""
    vals = []
    for el in _iter_body_paragraphs(doc):
        for rpr in el.iter(qn("w:rPr")):
            sz = rpr.find(qn("w:sz"))
            if sz is None:
                continue
            try:
                vals.append(int(sz.get(qn("w:val"))) / 2.0)
            except (TypeError, ValueError):
                continue
    if not vals:
        return None
    return statistics.median(vals)


def _first_soft_br(el):
    """首个文档序软换行 br;若首个 br 是分页/分栏则返回 None(保守不拆)。"""
    for b in el.iter(qn("w:br")):
        if b.get(qn("w:type")) in ("page", "column"):
            return None
        return b
    return None


def _first_line_text(el) -> str:
    """首个软换行前的文本;无软换行或首个 br 为分页时返回 ''。"""
    parts = []
    for node in el.iter():
        if node.tag == qn("w:t"):
            parts.append(node.text or "")
        elif node.tag == qn("w:br"):
            if node.get(qn("w:type")) in ("page", "column"):
                return ""
            break
    return "".join(parts)


def _line_weight(el):
    """首行(首个软 br 前)的最大字号(pt)与是否加粗/黑体。"""
    best = 0.0
    bold = hei = False
    for node in el.iter():
        if node.tag == qn("w:br"):
            break
        if node.tag == qn("w:sz"):
            try:
                best = max(best, int(node.get(qn("w:val"))) / 2.0)
            except (TypeError, ValueError):
                pass
        elif node.tag == qn("w:b"):
            if node.get(qn("w:val")) not in ("0", "false", "none"):
                bold = True
        elif node.tag == qn("w:rFonts"):
            for att in ("w:ascii", "w:eastAsia", "w:hAnsi", "w:cs"):
                if HEI_FONT_RE.search(node.get(qn(att)) or ""):
                    hei = True
    return best, bold, hei


def _split_first_soft_line(el):
    """把首个软换行前的内容拆为独立段落(插在本段前),返回新段或 None。

    完整 run 整体搬走;跨 br 的 run 切成两半(前半进新段,后半留原段),
    rPr 双方保留,br 本身删除。"""
    br = _first_soft_br(el)
    if br is None:
        return None
    run = br.getparent()
    if run is None or run.tag != qn("w:r"):
        return None
    new_p = OxmlElement("w:p")
    el_ppr = el.find(qn("w:pPr"))
    if el_ppr is not None:
        new_p.append(deepcopy(el_ppr))
    children = list(el)
    for node in children[:children.index(run)]:
        new_p.append(node)
    inner = list(run)
    pre = inner[:inner.index(br)]
    has_content = any(n.tag == qn("w:t") and (n.text or "").strip() for n in pre) \
        or any(n.tag in (qn("w:drawing"), qn("w:pict"), qn("w:object")) for n in pre)
    if has_content:
        new_run = OxmlElement("w:r")
        rpr_node = None
        for n in pre:
            if n.tag == qn("w:rPr") and rpr_node is None:
                rpr_node = n
                continue
            new_run.append(n)
        if rpr_node is not None:
            new_run.insert(0, rpr_node)
            run.insert(0, deepcopy(rpr_node))
        new_p.append(new_run)
    el.addprevious(new_p)
    run.remove(br)
    if not any(n.tag == qn("w:t") and (n.text or "") for n in run.iter(qn("w:t"))) \
            and run.find(qn("w:drawing")) is None and run.find(qn("w:pict")) is None:
        el.remove(run)
    return new_p


def _split_text_prefix(el, k):
    """把段落前 k 个字符按 run 切分为独立段落(插在本段前),返回新段或 None。"""
    new_p = OxmlElement("w:p")
    el_ppr = el.find(qn("w:pPr"))
    if el_ppr is not None:
        new_p.append(deepcopy(el_ppr))
    need = k
    for r in list(el):
        if r.tag != qn("w:r") or need <= 0:
            continue
        t = r.find(qn("w:t"))
        if t is None or not t.text:
            continue
        if len(t.text) <= need:
            new_p.append(r)
            need -= len(t.text)
        else:
            pre_r = deepcopy(r)
            pt = pre_r.find(qn("w:t"))
            pt.text = t.text[:need]
            pt.set(qn("xml:space"), "preserve")
            t.text = t.text[need:].lstrip()  # 前缀后的分隔空格不留到余行
            t.set(qn("xml:space"), "preserve")
            new_p.append(pre_r)
            need = 0
    if len(new_p) > (1 if el_ppr is not None else 0):
        el.addprevious(new_p)
        return new_p
    return None


def split_heading_lines(doc, max_len: int = 30) -> int:
    """把 pdf2docx 用 <w:br/> 并进段落的"标题行"拆成独立段落。

    实测形态: "1.1问题背景\\n氦气是..."、"五、数据预处理 时序数据校准...\\n..."、
    "题目\\n摘要\\n正文" 三合一。对每个含软换行的 Normal 段落,循环判定首行:
      a. 章节标题(一、…十一、)整行 → 拆
      b. 章节标题+同行其余 → 按字符拆出章节前缀
      c. N.N/N.N.N 小节标题(SUBSEC_RE, 编号后无空格也命中) → 拆
      d. 首行 ≥正文中位字号×1.15 且 黑体/加粗 且 ≤max_len 字且段内无图 → 拆(题目/摘要)
      e. ≤25 字的伪标题短行(如"子问题 1: …""目标一: …") → 拆, 免被 justify 拉伸成散字
         (不以逗号类结尾; CJK 满宽换行行不会落进该区间)
    返回拆出的段落数。幂等:拆完后段落无软换行,重跑为 0。"""
    med = _median_body_pt(doc)
    n = 0
    for el in list(_iter_body_paragraphs(doc)):
        if _p_style(el) != "Normal":
            continue
        while _p_has_br(el):
            line = _first_line_text(el).strip()
            if not line or len(line) > max_len:
                break
            new_p = None
            if (CHAPTER_RE.match(line) or SUBSEC_RE.match(line)) and len(line) <= 25:
                new_p = _split_first_soft_line(el)
            elif CHAPTER_PREFIX_RE.match(line):
                new_p = _split_text_prefix(el, len(CHAPTER_PREFIX_RE.match(line).group(1)))
            elif med and not _p_has_drawing(el):
                size, bold, hei = _line_weight(el)
                if size >= med * 1.15 and (bold or hei):
                    new_p = _split_first_soft_line(el)
                elif len(line) <= 25 and line[-1] not in "，,、；;":
                    # v3.1 伪标题行: 源文档短行(黑体小标题被 pdf2docx 丢格式后
                    # 只剩"短行+软换行"特征)拆出成独立段, 免被 justify 拉伸成
                    # 全宽散字。实测一篇建模论文 7 个候选全是标题、零误伤——
                    # CJK 两端对齐的正文换行行必然接近满宽, 不会落进 ≤25 字区间
                    new_p = _split_first_soft_line(el)
            if new_p is None:
                break
            n += 1
    return n


def rescue_single_row_text_tables(doc, min_total_text: int = 6) -> int:
    """把 pdf2docx 的"单行断句碎片表"还原成一个正文段落。

    形态: 1 行 × 2-9 格,正文片段与行内公式小图(wp:inline)交错——
    PDF 行内公式按坐标切块后, pdf2docx 用表格单元格模拟对位的结果。
    判据(全部满足才动): 无嵌套表、≥2 个非空文本格、
    总文本 ≥min_total_text、至少一格含句内标点(排除"式中:"下的纯标签行)、
    首个非空格不是图表题注。还原 = 按格序把格内各段内容(w:r/m:oMath 等)
    顺序搬入新段落,公式图随文字流内联保留,删表(连带单元格边框)。
    返回还原的表数。幂等:表已删,重跑为 0。"""
    body = doc.element.body
    n = 0
    for tbl in list(body):
        if tbl.tag != qn("w:tbl"):
            continue
        rows = tbl.findall(qn("w:tr"))
        if len(rows) != 1:
            continue
        tcs = rows[0].findall(qn("w:tc"))
        if not 2 <= len(tcs) <= 9:
            continue
        texts = []
        ok = True
        for tc in tcs:
            if tc.find(qn("w:tbl")) is not None:
                ok = False
                break
            texts.append("".join(_p_text(p) for p in tc.findall(qn("w:p"))).strip())
        if not ok:
            continue
        nonempty = [t for t in texts if t]
        if len(nonempty) < 2 or sum(len(t) for t in nonempty) < min_total_text:
            continue
        if not any(SENT_PUNCT_RE.search(t) for t in nonempty):
            continue
        if CAPTION_RE.match(nonempty[0]):
            continue
        new_p = OxmlElement("w:p")
        for tc in tcs:
            for p in tc.findall(qn("w:p")):
                for ch in list(p):
                    if ch.tag == qn("w:pPr"):
                        continue
                    new_p.append(ch)
        tbl.addprevious(new_p)
        body.remove(tbl)
        n += 1
    return n


def promote_subsections(doc, max_len: int = DEFAULT_SUBSEC_MAXLEN,
                        target_level: int = 3) -> int:
    r"""二级小标题(^\d+.\d+\s+) → Heading{target_level} + 12pt 加粗。body 直接子级。"""
    n = 0
    for el in _iter_body_paragraphs(doc):
        if _p_style(el) != "Normal":
            continue
        t = _p_text(el).strip()
        if SUBSEC_RE.match(t) and len(t) <= max_len and not _p_has_drawing(el):
            _set_style(el, f"Heading{target_level}")
            _set_run_size(el, 12)
            n += 1
    return n


def rebuild_toc(doc, mode: str = "anchor",
                count_threshold: int = TOC_COUNT_THRESHOLD) -> dict:
    """删旧目录段 + 插 Word 自动 TOC 域。body 级。

    mode:
      - anchor(默认):找'目录'锚点(Heading)删后续 looks_like_toc 段
      - auto:无锚点也尝试(激进,默认关)
      - off:不动
    """
    if mode == "off":
        return {"deleted_old_toc": 0, "inserted_toc_field": 0, "note": "toc mode off"}

    def looks_like_toc(txt):
        return len(re.findall(r"\d\s*[\u4e00-\u9fff]", txt)) >= count_threshold

    body = doc.element.body
    n_toc = 0

    if mode == "anchor":
        toc_anchor = None
        for el in _iter_body_paragraphs(doc):
            if _p_text(el).strip() == "目录" and _p_style(el).startswith("Heading"):
                toc_anchor = el
                break
        if toc_anchor is None:
            return {"deleted_old_toc": 0, "inserted_toc_field": 0,
                    "note": "未找到目录锚点(无'目录'标题段)"}
        nxt = toc_anchor.getnext()
        while (nxt is not None and nxt.tag == qn("w:p")
               and _p_style(nxt) == "Normal" and looks_like_toc(_p_text(nxt))):
            following = nxt.getnext()
            body.remove(nxt)
            n_toc += 1
            nxt = following
        if n_toc:
            toc_anchor.addnext(_make_toc_field_paragraph())
        return {"deleted_old_toc": n_toc, "inserted_toc_field": 1 if n_toc else 0}

    if mode == "auto":
        groups = []
        cur = []
        for el in _iter_body_paragraphs(doc):
            if (_p_style(el) == "Normal" and looks_like_toc(_p_text(el))):
                cur.append(el)
            else:
                if len(cur) >= 3:
                    groups.append(cur)
                cur = []
        if len(cur) >= 3:
            groups.append(cur)
        for grp in groups:
            for el in grp:
                body.remove(el)
                n_toc += 1
        if n_toc:
            first_p = body.find(qn("w:p"))
            if first_p is not None:
                first_p.addprevious(_make_toc_field_paragraph())
        return {"deleted_old_toc": n_toc,
                "inserted_toc_field": 1 if n_toc else 0,
                "note": "auto mode"}

    return {"deleted_old_toc": 0, "inserted_toc_field": 0}


# =====================================================================
# 3. 排版层
# =====================================================================
def normalize_abusive_layout(doc, thresholds: dict = None) -> dict:
    """救援模式:钳制明显滥用的排版值(space_before>50pt 等),不施加新排版。
    始终运行。"""
    if thresholds is None:
        thresholds = ABUSE_THRESHOLDS
    stats = {"clamped_space_before": 0, "clamped_space_after": 0,
             "clamped_first_line_indent": 0}
    for el in _iter_all_paragraphs(doc):
        p = Paragraph(el, doc)
        pf = p.paragraph_format
        if pf.space_before is not None:
            sb = pf.space_before.pt
            if sb > thresholds["max_space_before_pt"]:
                pf.space_before = Pt(0)
                stats["clamped_space_before"] += 1
        if pf.space_after is not None:
            sa = pf.space_after.pt
            if sa > thresholds["max_space_after_pt"]:
                pf.space_after = Pt(0)
                stats["clamped_space_after"] += 1
        if pf.first_line_indent is not None:
            fi = pf.first_line_indent.pt
            if (fi > thresholds["max_first_line_indent_pt"]
                    or fi < thresholds["min_first_line_indent_pt"]):
                pf.first_line_indent = Pt(0)
                stats["clamped_first_line_indent"] += 1
    return stats


def apply_layout_specials(doc, legend_maxlen: int = DEFAULT_LEGEND_MAXLEN) -> dict:
    """图题/图/短标注居中无缩进,正文不动。幂等。全树遍历。"""
    stats = {"headings": 0, "images": 0, "captions": 0, "legends": 0, "body": 0}
    first_heading = True
    for el in _iter_all_paragraphs(doc):
        p = Paragraph(el, doc)
        pf = p.paragraph_format
        st = _p_style(el)
        txt = _p_text(el).strip()

        pf.space_after = Pt(0)

        if st.startswith("Heading"):
            stats["headings"] += 1
            pf.first_line_indent = Pt(0)
            pf.space_before = Pt(12)
            pf.space_after = Pt(6)
            p.alignment = (WD_ALIGN_PARAGRAPH.CENTER if first_heading
                           else WD_ALIGN_PARAGRAPH.LEFT)
            first_heading = False
        elif _p_has_drawing(el):
            stats["images"] += 1
            pf.first_line_indent = Pt(0)
            pf.space_before = Pt(6)
            pf.space_after = Pt(6)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        elif CAPTION_RE.match(txt) and len(txt) <= 30:
            # 题注都是短行; 长正文句(如"表 1 …占比知, 港口流量分布: …")
            # 不能因开头带"表 N"就被居中(与 _is_special 保持一致)
            stats["captions"] += 1
            pf.first_line_indent = Pt(0)
            pf.space_before = Pt(6)
            pf.space_after = Pt(6)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        elif 0 < len(txt) <= legend_maxlen:
            stats["legends"] += 1
            pf.first_line_indent = Pt(0)
            pf.space_before = Pt(3)
            pf.space_after = Pt(3)
            p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        else:
            stats["body"] += 1
    return stats


def clamp_table_row_heights(doc) -> dict:
    """删表格行高 trHeight(pdf2docx 从 PDF 坐标反推的 exact 值)。

    实测元凶: 公式/代码框表格的行被 exact 行高硬撑到 8430~13734 twips
    (14.9~24.2cm), 在 Word 里产生近整页空洞, 公式件被"跳"到远处。
    删掉后 Word 按内容自动撑行, 零内容风险。幂等。"""
    n = 0
    for tbl in doc.element.body.iter(qn("w:tbl")):
        for tr in tbl.iter(qn("w:tr")):
            trPr = tr.find(qn("w:trPr"))
            if trPr is None:
                continue
            for h in list(trPr.findall(qn("w:trHeight"))):
                trPr.remove(h)
                n += 1
    return {"row_heights_removed": n}


def normalize_line_spacing(doc) -> int:
    """lineRule=exact/atLeast 的锁死行距 → 单倍(auto)。

    实测元凶: exact 220 twips(11pt) 行距装不下公式内联小图, Word 里
    图片行被裁切/跳行。auto 由 Word 按最高件撑行。幂等。"""
    n = 0
    for sp in doc.element.body.iter(qn("w:spacing")):
        lr = sp.get(qn("w:lineRule"))
        if lr in ("exact", "atLeast"):
            sp.set(qn("w:lineRule"), "auto")
            sp.set(qn("w:line"), "240")
            n += 1
    return n


def inline_small_anchors(doc, max_w_cm: float = 8.0, max_h_cm: float = 2.0) -> int:
    """pdf2docx 把部分显示公式栅格化成"浮动锚定图"(wp:anchor 绝对定位)。

    重排后绝对定位失效, 公式件漂到任意位置——实测: 单字符碎片('k','ξ','j')
    跳到几行外, 'q_t^+≥0' 小图压住表3数据行。把 ≤max 尺寸的锚定图原位转成
    wp:inline, 随锚点段落进入文档流; 超限大图(整页图表)保持浮动。幂等。"""
    n = 0
    for drawing in list(doc.element.body.iter(qn("w:drawing"))):
        anchor = drawing.find(qn("wp:anchor"))
        if anchor is None:
            continue
        ext = anchor.find(qn("wp:extent"))
        if ext is None:
            continue
        w = int(ext.get("cx", "0")) / 360000.0
        h = int(ext.get("cy", "0")) / 360000.0
        if w > max_w_cm or h > max_h_cm:
            continue
        inline = OxmlElement("wp:inline")
        for child in list(anchor):
            if child.tag in (qn("wp:simplePos"), qn("wp:positionH"),
                             qn("wp:positionV")):
                continue
            inline.append(child)
        drawing.replace(anchor, inline)
        n += 1
    return n


def _is_special(el, legend_maxlen: int = DEFAULT_LEGEND_MAXLEN) -> bool:
    """判断段落是否已被 specials 处理(图题/图/短标注/标题)。"""
    st = _p_style(el)
    txt = _p_text(el).strip()
    if st.startswith("Heading"):
        return True
    if _p_has_drawing(el):
        return True
    if CAPTION_RE.match(txt) and len(txt) <= 30:
        # 题注都是短行; 长正文句(如"表 1 各国进口占比知, 港口流量分布: ...")
        # 不能因开头带"表 N"就被居中
        return True
    if 0 < len(txt) <= legend_maxlen:
        return True
    return False


def apply_layout_body(doc, spec_or_defaults: dict) -> dict:
    """对正文段施加行距/缩进/对齐(--apply-default-layout 或有 spec 时运行)。
    跳过 specials 已处理的段。"""
    n = 0
    for el in _iter_all_paragraphs(doc):
        if _is_special(el):
            continue
        p = Paragraph(el, doc)
        pf = p.paragraph_format
        if spec_or_defaults.get("line_spacing") is not None:
            pf.line_spacing = float(spec_or_defaults["line_spacing"])
        if spec_or_defaults.get("first_line_indent_pt") is not None:
            pf.first_line_indent = Pt(float(spec_or_defaults["first_line_indent_pt"]))
        if spec_or_defaults.get("space_before_pt") is not None:
            pf.space_before = Pt(float(spec_or_defaults["space_before_pt"]))
        if spec_or_defaults.get("space_after_pt") is not None:
            pf.space_after = Pt(float(spec_or_defaults["space_after_pt"]))
        align = _alignment_value(spec_or_defaults.get("alignment"))
        if align is not None:
            p.alignment = align
        n += 1
    return {"body_paragraphs_styled": n}


# =====================================================================
# 4. 入口
# =====================================================================
def restructure(doc, options: dict = None) -> dict:
    """串起结构重整全流程(严格顺序)。不调用 apply_layout_body(那是 convert.py 的职责)。

    options:
      - list_num_max: int = 20
      - enable_tail_cleanup: bool = False
      - tail_max_len: int = 2
      - subsec_maxlen: int = 25
      - subsec_level: int = 3
      - toc_mode: str = "anchor"
      - toc_count_threshold: int = 5
      - section_policy: str = "collapse_continuous"
      - legend_map: dict = {}
      - rescue_fragment_tables: bool = True
    """
    if options is None:
        options = {}
    opts = {
        "list_num_max": options.get("list_num_max", DEFAULT_LIST_NUM_MAX),
        "enable_tail_cleanup": options.get("enable_tail_cleanup", False),
        "tail_max_len": options.get("tail_max_len", 2),
        "subsec_maxlen": options.get("subsec_maxlen", DEFAULT_SUBSEC_MAXLEN),
        "subsec_level": options.get("subsec_level", 3),
        "toc_mode": options.get("toc_mode", "anchor"),
        "toc_count_threshold": options.get("toc_count_threshold", TOC_COUNT_THRESHOLD),
        "section_policy": options.get("section_policy", "collapse_continuous"),
        "legend_map": options.get("legend_map", {}),
    }

    stats = {}
    stats["clean_tabs"] = clean_tabs(doc)
    stats["clean_dots"] = clean_dots_and_literal_tabs(doc)
    stats["legend_fixes"] = apply_legend_map(doc, opts["legend_map"])
    stats["section_breaks"] = remove_section_breaks(doc, opts["section_policy"])
    stats["page_numbers_removed"] = remove_page_numbers(doc)
    # 碎片表还原在 merge 之前: 还原出的断句可参与后续段落合并
    if opts.get("rescue_fragment_tables", True):
        stats["fragment_tables_rescued"] = rescue_single_row_text_tables(doc)
    else:
        stats["fragment_tables_rescued"] = 0
    stats["paragraphs_merged"] = merge_broken_paragraphs(doc, opts["list_num_max"])
    stats["empty_removed"] = remove_empty_paragraphs(doc)
    if opts["enable_tail_cleanup"]:
        stats["tail_removed"] = remove_tailing_fragments(doc, opts["tail_max_len"])
    else:
        stats["tail_removed"] = 0
    # 标题行拆分在 merge 之后: 拆出的小标题不会被合并吞掉
    stats["heading_lines_split"] = split_heading_lines(doc)
    stats["subsections_promoted"] = promote_subsections(
        doc, opts["subsec_maxlen"], opts["subsec_level"])
    stats["toc"] = rebuild_toc(doc, opts["toc_mode"], opts["toc_count_threshold"])
    stats["abuse_clamped"] = normalize_abusive_layout(doc)
    stats["row_heights"] = clamp_table_row_heights(doc)
    stats["line_spacing_fixed"] = normalize_line_spacing(doc)
    stats["anchors_inlined"] = inline_small_anchors(doc)
    stats["specials"] = apply_layout_specials(doc)
    return stats


# =====================================================================
# __main__(替代 fix.py 独立运行)
# =====================================================================
def _load_legend_map(path: str) -> dict:
    if not path:
        return {}
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    ap = argparse.ArgumentParser(
        description="pdf2docx-spec :: 结构重整层(替代 fix.py)")
    ap.add_argument("--in", dest="in_path", required=True, help="输入 docx")
    ap.add_argument("--out", dest="out_path", required=True, help="输出 docx")
    ap.add_argument("--spec", help="SPEC json 路径(有则套用正文排版)")
    ap.add_argument("--apply-default-layout", action="store_true",
                    help="无 spec 时施加 CJK/Latin 合理默认排版")
    ap.add_argument("--list-num-max", type=int, default=DEFAULT_LIST_NUM_MAX,
                    help=f"列表编号上限(默认 {DEFAULT_LIST_NUM_MAX})")
    ap.add_argument("--toc-mode", choices=["anchor", "auto", "off"],
                    default="anchor", help="TOC 重建模式(默认 anchor)")
    ap.add_argument("--toc-count-threshold", type=int, default=TOC_COUNT_THRESHOLD,
                    help=f"looks_like_toc 阈值(默认 {TOC_COUNT_THRESHOLD})")
    ap.add_argument("--enable-tail-cleanup", action="store_true",
                    help="启用切词残尾清理")
    ap.add_argument("--tail-max-len", type=int, default=2,
                    help="切词残尾最大长度(默认 2)")
    ap.add_argument("--subsec-level", type=int, default=3,
                    help="二级小标题升到的 Heading 级别(默认 3)")
    ap.add_argument("--section-policy",
                    choices=["collapse_continuous", "collapse_all_to_one", "off"],
                    default="collapse_continuous",
                    help="分节符合并策略(默认 collapse_continuous)")
    ap.add_argument("--legend-map", help="图例补全映射 json 路径(默认空)")
    args = ap.parse_args()

    doc = Document(args.in_path)
    legend_map = _load_legend_map(args.legend_map)

    stats = restructure(doc, options={
        "list_num_max": args.list_num_max,
        "enable_tail_cleanup": args.enable_tail_cleanup,
        "tail_max_len": args.tail_max_len,
        "subsec_level": args.subsec_level,
        "toc_mode": args.toc_mode,
        "toc_count_threshold": args.toc_count_threshold,
        "section_policy": args.section_policy,
        "legend_map": legend_map,
    })

    # 排版施加层(选项 C:有 spec 或 --apply-default-layout 才施加)
    spec = None
    if args.spec:
        with open(args.spec, "r", encoding="utf-8") as f:
            spec = json.load(f)
        normal = spec.get("normal", {})
        # cm → pt (1cm ≈ 28.35pt)
        first_indent_pt = None
        if normal.get("first_line_indent_cm"):
            first_indent_pt = normal["first_line_indent_cm"] * 28.35
        layout_spec = {
            "line_spacing": normal.get("line_spacing"),
            "first_line_indent_pt": first_indent_pt,
            "alignment": normal.get("alignment") or normal.get("align"),
            "space_before_pt": normal.get("space_before_pt"),
            "space_after_pt": normal.get("space_after_pt"),
        }
        apply_layout_body(doc, layout_spec)
        apply_layout_specials(doc)
    elif args.apply_default_layout:
        defaults = (DEFAULTS_CJK if _detect_profile(doc) == "cjk"
                    else DEFAULTS_LATIN)
        apply_layout_body(doc, defaults)
        apply_layout_specials(doc)

    doc.save(args.out_path)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    print(f"已保存 -> {args.out_path}")


if __name__ == "__main__":
    main()
