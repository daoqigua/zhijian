#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2docx-spec :: restructure.py 单元测试 (v3)。

运行:
  <venv>/python.exe -m unittest discover -s tests -p 'test_*.py' -v
"""
import os
import sys
import unittest

# 让 tests/ 能 import scripts/ 下的模块
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt
from docx.text.paragraph import Paragraph

import restructure


# ---------- fixtures ----------

def _make_doc():
    return Document()


def _add_normal(doc, text=""):
    """造一个显式 Normal 样式段(默认 add_paragraph 不写 pStyle,
    restructure._p_style 返回 ""，会让 _should_merge 误判)。"""
    p = doc.add_paragraph(text)
    restructure._set_style(p._p, "Normal")
    return p


def _add_heading(doc, text, level=1):
    p = doc.add_paragraph(text)
    restructure._set_style(p._p, f"Heading{level}")
    return p


def _add_tab_paragraph(doc, cjk_context=True):
    p = doc.add_paragraph()
    run = p.add_run("前缀" if cjk_context else "prefix")
    run.add_tab()
    run.add_text("后缀" if cjk_context else "suffix")
    return p


def _add_drawing_paragraph(doc):
    """造一个含 <w:drawing/> 的空段。"""
    p = doc.add_paragraph()
    run = p.add_run()
    drawing = OxmlElement("w:drawing")
    run._r.append(drawing)
    return p


def _set_space_before(p, pt_value):
    """直接操作 XML 设段前距(pt)。"""
    pPr = p._p.get_or_add_pPr()
    spacing = pPr.find(qn("w:spacing"))
    if spacing is None:
        spacing = OxmlElement("w:spacing")
        pPr.append(spacing)
    spacing.set(qn("w:before"), str(int(pt_value * 20)))  # pt → twentieths


# ---------- 测试 ----------

class TestCleanTabs(unittest.TestCase):
    def test_cjk_tab_removed(self):
        d = _make_doc()
        _add_tab_paragraph(d, cjk_context=True)
        n = restructure.clean_tabs(d)
        self.assertGreaterEqual(n, 1)
        tabs = list(d.element.body.iter(qn("w:tab")))
        self.assertEqual(len(tabs), 0)

    def test_latin_tab_replaced_with_space(self):
        d = _make_doc()
        _add_tab_paragraph(d, cjk_context=False)
        n = restructure.clean_tabs(d)
        self.assertGreaterEqual(n, 1)
        tabs = list(d.element.body.iter(qn("w:tab")))
        self.assertEqual(len(tabs), 0)

    def test_tab_stops_in_ppr_survive(self):
        """w:pPr/w:tabs 里的 w:tab 是制表位定义, 不是制表符 —— 清理后必须
        原样幸存。早年无差别遍历把它替换成 <w:t> 塞进段落属性, schema
        违规, Word 报"文件损坏"(期刊版面制表位密集必炸; 批测 XML 审计
        不查 Word 可开性, 2026-10-03 才由 convert 保版式路线撞出来)。"""
        d = _make_doc()
        p = d.add_paragraph()
        pPr = p._p.get_or_add_pPr()
        tabs_def = OxmlElement("w:tabs")
        stop = OxmlElement("w:tab")
        stop.set(qn("w:val"), "left")
        stop.set(qn("w:pos"), "4200")
        tabs_def.append(stop)
        pPr.append(tabs_def)
        run = p.add_run("标题\t数值")
        run._r.append(OxmlElement("w:tab"))
        n = restructure.clean_tabs(d)
        # 制表位定义仍在
        stops = pPr.find(qn("w:tabs"))
        self.assertIsNotNone(stops)
        self.assertEqual(len(stops.findall(qn("w:tab"))), 1)
        # w:pPr 下不许混进 w:t
        self.assertEqual(len(pPr.findall(qn("w:t"))), 0)
        # run 级制表符被清掉
        self.assertEqual(len(run._r.findall(qn("w:tab"))), 0)
        self.assertGreaterEqual(n, 1)


class TestFixLoneSurrogates(unittest.TestCase):
    """convert 保版式路线的文本消毒: 孤立代理对(数学字母数字区 PDF 的
    ToUnicode 映射损坏)会让 pdf2docx 编码 UTF-8 时整页解析失败。"""

    def test_clean_text_untouched(self):
        import convert
        self.assertEqual(convert._fix_lone_surrogates("正常文本𝐀"), "正常文本𝐀")

    def test_lone_surrogate_replaced(self):
        import convert
        bad = "abc\ud835def"
        out = convert._fix_lone_surrogates(bad)
        out.encode("utf-8")            # 不许再抛
        self.assertNotIn("\ud835", out)

    def test_nested_dict_list(self):
        import convert
        bad = {"blocks": [{"lines": [{"spans": [{"text": "x\udcffy"}]}]}]}
        out = convert._fix_lone_surrogates(bad)
        out["blocks"][0]["lines"][0]["spans"][0]["text"].encode("utf-8")


class TestRemovePageNumbers(unittest.TestCase):
    def test_isolated_number_removed(self):
        d = _make_doc()
        _add_normal(d, "正文一段")
        _add_normal(d, "12")
        _add_normal(d, "13")
        _add_normal(d, "正文二段")
        n = restructure.remove_page_numbers(d)
        self.assertGreaterEqual(n, 1)
        # 剩余段落中不应有孤立 1-3 位纯数字段(且无图)
        for p in d.paragraphs:
            txt = p.text.strip()
            has_drawing = any(p._p.iter(qn("w:drawing")))
            if not has_drawing and txt.isdigit() and 1 <= len(txt) <= 3:
                self.fail(f"孤立数字段未被删: {txt!r}")

    def test_drawing_paragraph_kept(self):
        d = _make_doc()
        _add_normal(d, "99")
        _add_drawing_paragraph(d)
        n = restructure.remove_page_numbers(d)
        drawings = list(d.element.body.iter(qn("w:drawing")))
        self.assertEqual(len(drawings), 1, "含图段不能被删")


class TestMergeBrokenParagraphs(unittest.TestCase):
    def test_merge_simple(self):
        d = _make_doc()
        _add_normal(d, "这是一段没有结束标点的文字")
        _add_normal(d, "继续到第二段")
        before = len(d.paragraphs)
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 1)
        self.assertEqual(len(d.paragraphs), before - 1)

    def test_no_merge_with_end_punct(self):
        d = _make_doc()
        _add_normal(d, "这是一段以句号结尾。")
        _add_normal(d, "下一段")
        before = len(d.paragraphs)
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 0)
        self.assertEqual(len(d.paragraphs), before)

    def test_no_merge_with_colon(self):
        d = _make_doc()
        _add_normal(d, "提示语如下：")
        _add_normal(d, "后续内容")
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 0)


class TestMergeListProtection(unittest.TestCase):
    def test_list_number_protected(self):
        """≤list_num_max 的编号(1./2./3.)被列表保护, 不并回上段。"""
        d = _make_doc()
        _add_normal(d, "前一文献标题")
        _add_normal(d, "1. 第一项")
        n = restructure.merge_broken_paragraphs(d, list_num_max=20)
        self.assertEqual(n, 0, "小编号 '1.' 应被列表保护, 不并")

    def test_volume_number_merged(self):
        """>list_num_max 的卷号(34.) 不被列表保护, 会并回上段(fix.py 的语义)。"""
        d = _make_doc()
        _add_normal(d, "前一文献标题")
        _add_normal(d, "34.")
        n = restructure.merge_broken_paragraphs(d, list_num_max=20)
        self.assertEqual(n, 1, "大编号 '34.' 不被列表保护, 应并回上段")


class TestRemoveEmpty(unittest.TestCase):
    def test_empty_text_removed(self):
        d = _make_doc()
        _add_normal(d, "正文")
        _add_normal(d, "")
        _add_normal(d, "")
        n = restructure.remove_empty_paragraphs(d)
        self.assertEqual(n, 2)

    def test_drawing_empty_kept(self):
        d = _make_doc()
        _add_normal(d, "正文")
        _add_drawing_paragraph(d)
        before = len(d.paragraphs)
        n = restructure.remove_empty_paragraphs(d)
        self.assertEqual(n, 0)
        self.assertEqual(len(d.paragraphs), before)


class TestPromoteSubsections(unittest.TestCase):
    def test_subsection_promoted_to_h3(self):
        d = _make_doc()
        _add_normal(d, "3.1 概述")
        n = restructure.promote_subsections(d)
        self.assertEqual(n, 1)
        promoted = d.paragraphs[0]
        self.assertIn("Heading", promoted.style.name)

    def test_non_subsection_not_promoted(self):
        d = _make_doc()
        _add_normal(d, "这是普通正文段落, 不匹配 SUBSEC_RE")
        n = restructure.promote_subsections(d)
        self.assertEqual(n, 0)


class TestRebuildToc(unittest.TestCase):
    def test_toc_anchor_rebuilt(self):
        d = _make_doc()
        # 锚点段: 文本="目录" + Heading 样式
        _add_heading(d, "目录", level=1)
        # 后续 5 个 looks_like_toc 段(每段含 ≥5 处"数字+中文")
        for i in range(1, 6):
            _add_normal(d, f"第{i}章 标题{i} 第{i}节 内容{i} 见{i}页 参{i}节")
        # 正文段
        _add_normal(d, "正文内容")
        result = restructure.rebuild_toc(d, mode="anchor", count_threshold=5)
        self.assertGreaterEqual(result["deleted_old_toc"], 1)
        self.assertEqual(result["inserted_toc_field"], 1)
        # 应含 fldChar
        fld_chars = list(d.element.body.iter(qn("w:fldChar")))
        self.assertGreaterEqual(len(fld_chars), 1)

    def test_no_anchor_returns_zero(self):
        d = _make_doc()
        _add_normal(d, "正文")
        result = restructure.rebuild_toc(d, mode="anchor", count_threshold=5)
        self.assertEqual(result["deleted_old_toc"], 0)
        self.assertEqual(result["inserted_toc_field"], 0)
        self.assertIn("未找到", result.get("note", ""))


class TestNormalizeAbuse(unittest.TestCase):
    def test_space_before_clamped(self):
        d = _make_doc()
        p = _add_normal(d, "滥用段前距")
        _set_space_before(p, 80)
        stats = restructure.normalize_abusive_layout(d)
        self.assertGreaterEqual(stats.get("clamped_space_before", 0), 1)
        # 段前距应被钳制到 0(ABUSE_THRESHOLDS max_space_before_pt=50 → 钳到 0)
        p2 = d.paragraphs[0]
        pf = p2.paragraph_format
        if pf.space_before is not None:
            self.assertLessEqual(pf.space_before.pt, 50)

    def test_normal_not_touched(self):
        d = _make_doc()
        p = _add_normal(d, "正常段前距")
        _set_space_before(p, 12)
        stats = restructure.normalize_abusive_layout(d)
        self.assertEqual(stats.get("clamped_space_before", 0), 0)


class TestApplyLayoutSpecials(unittest.TestCase):
    def test_caption_centered(self):
        d = _make_doc()
        _add_normal(d, "图 1 测试图题")
        stats = restructure.apply_layout_specials(d)
        self.assertGreaterEqual(stats.get("captions", 0), 1)
        p = d.paragraphs[0]
        self.assertEqual(p.alignment, WD_ALIGN_PARAGRAPH.CENTER)
        pf = p.paragraph_format
        self.assertIsNotNone(pf.first_line_indent)
        self.assertEqual(pf.first_line_indent.pt, 0)

    def test_body_not_touched(self):
        d = _make_doc()
        _add_normal(d, "这是普通正文段落, 长度足够, 不应被 specials 居中处理")
        stats = restructure.apply_layout_specials(d)
        self.assertGreaterEqual(stats.get("body", 0), 1)
        p = d.paragraphs[0]
        # specials 对正文只设 space_after=0, 不改 alignment
        # 默认 alignment 是 None
        self.assertIsNone(p.alignment)

    def test_long_body_sentence_starting_with_table_ref_not_centered(self):
        """v3.1: 以"表 N"开头的长正文句不是题注, 不居中(与 _is_special 一致)。"""
        d = _make_doc()
        p = _add_normal(
            d, "表 1 . 各国进口占比知，港口流量分布：上海港总进口量为 951.30 万 m³，"
               "粤东港总进口量为 1162.70 万 m³。")
        stats = restructure.apply_layout_specials(d)
        self.assertGreaterEqual(stats.get("body", 0), 1)
        self.assertIsNotNone(p)  # 段落仍在
        from docx.enum.text import WD_ALIGN_PARAGRAPH as AL
        self.assertNotEqual(p.alignment, AL.CENTER)
        # 短题注仍然居中
        p2 = _add_normal(d, "表 2 各区域需求情况")
        restructure.apply_layout_specials(d)
        self.assertEqual(p2.alignment, AL.CENTER)


class TestRestructureIdempotent(unittest.TestCase):
    def test_second_run_stats_zero(self):
        """跑两遍 restructure, 第二遍 stats 应全 0(无副作用)。"""
        d = _make_doc()
        _add_normal(d, "正文一段")
        _add_normal(d, "12")  # 孤立页码
        _add_normal(d, "")  # 空段
        _add_normal(d, "3.1 概述")  # 二级小标题
        _add_normal(d, "图 1 图题")  # 图题

        s1 = restructure.restructure(d)
        s2 = restructure.restructure(d)
        # 第二遍应无新清理(幂等)
        # tab/dots/legend/section_breaks/page_numbers/paragraphs_merged/empty_removed/tail_removed
        # 第二遍应全为 0
        for k in ("clean_tabs", "clean_dots", "legend_fixes",
                  "page_numbers_removed", "paragraphs_merged",
                  "empty_removed", "tail_removed"):
            self.assertEqual(s2.get(k, 0), 0,
                             f"非幂等: 第二遍 {k}={s2.get(k)}")
        # subsections_promoted 第二遍也应为 0(已升 Heading)
        self.assertEqual(s2.get("subsections_promoted", 0), 0)


class TestDetectProfile(unittest.TestCase):
    def test_cjk_profile(self):
        d = _make_doc()
        for _ in range(10):
            _add_normal(d, "这是中文正文, 用于检测 CJK 占比")
        self.assertEqual(restructure._detect_profile(d), "cjk")

    def test_latin_profile(self):
        d = _make_doc()
        for _ in range(10):
            _add_normal(d, "This is English text for profile detection.")
        self.assertEqual(restructure._detect_profile(d), "latin")


# ---------- v3.1: split_heading_lines / rescue_single_row_text_tables ----------

def _add_br_paragraph(doc, lines):
    """造含软换行(<w:br/>)的显式 Normal 段, lines 依次为各行文本。"""
    p = doc.add_paragraph()
    restructure._set_style(p._p, "Normal")
    for i, line in enumerate(lines):
        if i:
            p.add_run().add_break()
        p.add_run(line)
    return p


class TestSplitHeadingLines(unittest.TestCase):
    def test_subsec_no_space_split_then_promote(self):
        d = _make_doc()
        _add_br_paragraph(d, ["1.1问题背景", "氦气是半导体等高端产业的战略性资源。"])
        self.assertEqual(restructure.split_heading_lines(d), 1)
        paras = d.paragraphs
        self.assertEqual(paras[0].text, "1.1问题背景")
        self.assertIn("氦气是半导体", paras[1].text)
        self.assertEqual(restructure.promote_subsections(d), 1)
        self.assertEqual(paras[0].style.name, "Heading 3")

    def test_chapter_line_split(self):
        d = _make_doc()
        _add_br_paragraph(d, ["一、问题重述", "氦气是战略资源的正文。"])
        self.assertEqual(restructure.split_heading_lines(d), 1)
        self.assertEqual(d.paragraphs[0].text, "一、问题重述")
        self.assertIn("正文", d.paragraphs[1].text)

    def test_chapter_prefix_split(self):
        d = _make_doc()
        _add_br_paragraph(d, ["五、数据预处理 时序数据校准与数据整合",
                              "异常值处理：采用时序突变检测法进行检验。"])
        self.assertEqual(restructure.split_heading_lines(d), 1)
        self.assertEqual(d.paragraphs[0].text, "五、数据预处理")
        self.assertTrue(d.paragraphs[1].text.startswith("时序数据校准与数据整合"))

    def test_title_abstract_split_by_size(self):
        d = _make_doc()
        # 先铺足量 12pt 正文, 让中位字号=12
        for _ in range(6):
            p = _add_normal(d, "这是十二号字的正文段落内容。")
            p.runs[0].font.size = Pt(12)
        p = _add_br_paragraph(
            d, ["分周期多目标氦气供应链优化建模——短期盈利、中期风险",
                "鲁棒与长期保供协同研究",
                "摘要",
                "随着我国高科技与工业领域快速发展，氦气需求持续增长。"])
        for run in p.runs:
            # run.text 对软换行 run 返回 '\n', 需排除, 否则中位字号被垫高
            if run.text.strip() and "随着我国" not in run.text:
                run.font.size = Pt(16)
                run.font.name = "SimHei"
        # 期望拆出 3 行: 题目行1、题目行2、摘要; 正文行 12pt 不拆
        self.assertEqual(restructure.split_heading_lines(d), 3)
        texts = [q.text for q in d.paragraphs[-4:]]
        self.assertEqual(texts[0], "分周期多目标氦气供应链优化建模——短期盈利、中期风险")
        self.assertEqual(texts[1], "鲁棒与长期保供协同研究")
        self.assertEqual(texts[2], "摘要")
        self.assertIn("随着我国高科技", texts[3])

    def test_page_break_first_not_split(self):
        d = _make_doc()
        p = d.add_paragraph()
        restructure._set_style(p._p, "Normal")
        p.add_run("第一页内容")
        p.add_run().add_break(WD_BREAK.PAGE)
        p.add_run("第二页内容")
        self.assertEqual(restructure.split_heading_lines(d), 0)

    def test_pseudo_heading_bold_line_split(self):
        """v3.1 规则 e: 短伪标题行拆出, 免被 justify 拉伸成散字。
        pdf2docx 常把黑体小标题写成 w:b val=0 的普通宋体, 格式信号丢失,
        只剩"短行+软换行"特征可用。"""
        d = _make_doc()
        for _ in range(6):
            p = _add_normal(d, "这是十二号字的正文段落内容。")
            p.runs[0].font.size = Pt(12)
        p = _add_br_paragraph(
            d, ["目标一：全周期氦气供应安全度最大化（首要目标）",
                "供应安全主要由年度供需缺口大小、战略储备充足程度、进口来源分散度三者决定。"])
        # 不设任何加粗/黑体, 模拟 pdf2docx 丢格式后的普通宋体
        self.assertEqual(restructure.split_heading_lines(d), 1)
        self.assertEqual(d.paragraphs[-2].text, "目标一：全周期氦气供应安全度最大化（首要目标）")
        self.assertIn("供应安全主要由", d.paragraphs[-1].text)

    def test_body_lead_line_not_split(self):
        """以逗号类结尾的续行、>25 字的满宽换行行不拆。"""
        d = _make_doc()
        for _ in range(6):
            p = _add_normal(d, "这是十二号字的正文段落内容。")
            p.runs[0].font.size = Pt(12)
        p = _add_br_paragraph(
            d, ["1.需求满足约束：每个区域获得的总氦气量必须不小于该区域需求",
                "其中取需求量与产量子表中消费占比作为代理。"])
        self.assertEqual(restructure.split_heading_lines(d), 0)
        p2 = _add_br_paragraph(
            d, ["这个短行以逗号结尾,",
                "后面还有内容所以不拆。"])
        self.assertEqual(restructure.split_heading_lines(d), 0)

    def test_idempotent(self):
        d = _make_doc()
        _add_br_paragraph(d, ["6.1.2目标函数的构造", "总利润分解为四块。"])
        self.assertEqual(restructure.split_heading_lines(d), 1)
        self.assertEqual(restructure.split_heading_lines(d), 0)


class TestRescueSingleRowTextTables(unittest.TestCase):
    def _add_fragment_table(self, d, texts, with_drawing=False):
        t = d.add_table(rows=1, cols=len(texts))
        for i, txt in enumerate(texts):
            cell = t.rows[0].cells[i]
            cell.paragraphs[0].add_run(txt)
            if with_drawing and i == 1 and not txt:
                run = cell.paragraphs[0].add_run()
                run._r.append(OxmlElement("w:drawing"))
        return t

    def test_rescue_sentence_fragments(self):
        d = _make_doc()
        self._add_fragment_table(d, ["模型最敏感的输入是 2027 ", "", "、进口均价", "", "与率。"])
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 1)
        self.assertEqual(len(d.tables), 0)
        texts = [p.text for p in d.paragraphs]
        joined = [t for t in texts if "模型最敏感" in t]
        self.assertEqual(len(joined), 1)
        self.assertIn("与率。", joined[0])

    def test_rescue_preserves_inline_drawing(self):
        d = _make_doc()
        self._add_fragment_table(d, ["前半句内容", "", "后半句。"], with_drawing=True)
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 1)
        p = [q for q in d.paragraphs if "前半句" in q.text][0]
        self.assertIn("<w:drawing", p._p.xml)

    def test_rescue_multiparagraph_cell(self):
        d = _make_doc()
        t = d.add_table(rows=1, cols=3)
        t.rows[0].cells[0].paragraphs[0].add_run("（其中")
        t.rows[0].cells[1].paragraphs[0].add_run("")
        cell2 = t.rows[0].cells[2]
        cell2.paragraphs[0].add_run("是港口到区域的公路距离，")
        cell2.add_paragraph("是单车装载量折算的因子。")
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 1)
        joined = [p.text for p in d.paragraphs if "（其中" in p.text][0]
        self.assertIn("因子。", joined)

    def test_skip_label_row_without_punct(self):
        d = _make_doc()
        self._add_fragment_table(d, ["国内产量扩建成本", "含关税进口采购成本", "氦气回收成本"])
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 0)
        self.assertEqual(len(d.tables), 1)

    def test_skip_caption_row(self):
        d = _make_doc()
        self._add_fragment_table(d, ["表 1 各国进口占比", "来源国"])
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 0)
        self.assertEqual(len(d.tables), 1)

    def test_skip_multirow(self):
        d = _make_doc()
        t = d.add_table(rows=2, cols=3)
        for r in t.rows:
            for c in r.cells:
                c.paragraphs[0].add_run("内容片段。")
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 0)

    def test_idempotent(self):
        d = _make_doc()
        self._add_fragment_table(d, ["前半句", "、后半句。"])
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 1)
        self.assertEqual(restructure.rescue_single_row_text_tables(d), 0)


class TestMergeHeadingGuards(unittest.TestCase):
    """v3.1: 标题/文献条目合并保护。"""

    def test_heading_prev_not_merged(self):
        d = _make_doc()
        _add_normal(d, "6.1需求与价格的预测")
        _add_normal(d, "模型最敏感的输入是若干正文。")
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 0)
        self.assertEqual(d.paragraphs[0].text, "6.1需求与价格的预测")

    def test_chapter_next_not_swallowed(self):
        d = _make_doc()
        _add_normal(d, "正文没有结束标点")
        _add_normal(d, "十一、附录")
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 0)
        self.assertEqual(d.paragraphs[1].text, "十一、附录")

    def test_styled_heading_not_merged(self):
        """v3.1: 大字号黑体标题段(题目/摘要)不与正文合并。"""
        d = _make_doc()
        for _ in range(6):
            p = _add_normal(d, "这是十二号字的正文段落内容。")
            p.runs[0].font.size = Pt(12)
        p1 = _add_normal(d, "分周期多目标氦气供应链优化建模")
        p1.runs[0].font.size = Pt(16)
        p1.runs[0].font.name = "SimHei"
        _add_normal(d, "随着我国高科技与工业领域快速发展，氦气需求持续增长，我国氦气。")
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 0)
        self.assertEqual(d.paragraphs[6].text, "分周期多目标氦气供应链优化建模")

    def test_reference_entry_not_chained(self):
        d = _make_doc()
        _add_normal(d, "[1] 秦胜飞,等. 中国氦气产业现状[J].中国矿业,2025,34(12):4-14+1.")
        _add_normal(d, "[2] 周起忠,等. 全球氦气供需形势[J].中国矿业,2025,34(2):493-502.")
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 0)
        self.assertTrue(d.paragraphs[1].text.startswith("[2]"))

    def test_reference_continuation_still_merges(self):
        d = _make_doc()
        _add_normal(d, "[1] 秦胜飞,等. 论文标题被断行,2025,34.")
        _add_normal(d, "34(12):4-14+1.")
        n = restructure.merge_broken_paragraphs(d)
        self.assertEqual(n, 1)
        self.assertIn("34(12):4-14+1.", d.paragraphs[0].text)


class TestTableConstraintClamps(unittest.TestCase):
    """v3.1: 表格行高与锁死行距钳制(公式跳行/近整页空洞的元凶)。"""

    def test_row_heights_removed(self):
        d = _make_doc()
        t = d.add_table(rows=1, cols=2)
        t.rows[0].cells[0].paragraphs[0].add_run("公式件")
        trPr = t.rows[0]._tr.get_or_add_trPr()
        h = OxmlElement("w:trHeight")
        h.set(qn("w:val"), "13734")
        h.set(qn("w:hRule"), "exact")
        trPr.append(h)
        stats = restructure.clamp_table_row_heights(d)
        self.assertEqual(stats["row_heights_removed"], 1)
        self.assertIsNone(t.rows[0]._tr.find(qn("w:trPr")).find(qn("w:trHeight")))

    def test_row_heights_idempotent(self):
        d = _make_doc()
        t = d.add_table(rows=1, cols=1)
        trPr = t.rows[0]._tr.get_or_add_trPr()
        h = OxmlElement("w:trHeight")
        h.set(qn("w:val"), "500")
        trPr.append(h)
        restructure.clamp_table_row_heights(d)
        self.assertEqual(restructure.clamp_table_row_heights(d)["row_heights_removed"], 0)

    def test_exact_line_spacing_normalized(self):
        d = _make_doc()
        p = _add_normal(d, "行距被锁死成 11pt 的段落。")
        pPr = p._p.get_or_add_pPr()
        sp = OxmlElement("w:spacing")
        sp.set(qn("w:line"), "220")
        sp.set(qn("w:lineRule"), "exact")
        pPr.append(sp)
        n = restructure.normalize_line_spacing(d)
        self.assertEqual(n, 1)
        sp2 = p._p.find(qn("w:pPr")).find(qn("w:spacing"))
        self.assertEqual(sp2.get(qn("w:lineRule")), "auto")

    def test_auto_line_spacing_untouched(self):
        d = _make_doc()
        p = _add_normal(d, "正常段落。")
        pPr = p._p.get_or_add_pPr()
        sp = OxmlElement("w:spacing")
        sp.set(qn("w:line"), "245")
        sp.set(qn("w:lineRule"), "auto")
        pPr.append(sp)
        self.assertEqual(restructure.normalize_line_spacing(d), 0)


    def test_small_anchor_inlined(self):
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls
        d = _make_doc()
        xml = (
            '<w:p %s><w:r><w:drawing>'
            '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
            'relativeHeight="0" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
            '<wp:simplePos x="0" y="0"/>'
            '<wp:positionH relativeFrom="column"><wp:posOffset>0</wp:posOffset></wp:positionH>'
            '<wp:positionV relativeFrom="paragraph"><wp:posOffset>7772400</wp:posOffset></wp:positionV>'
            '<wp:extent cx="1368000" cy="180000"/>'
            '<wp:docPr id="1" name="frag"/>'
            '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"/>'
            '</a:graphic>'
            '</wp:anchor></w:drawing></w:r></w:p>'
        ) % nsdecls("w", "wp")
        d.element.body.append(parse_xml(xml))
        n = restructure.inline_small_anchors(d)
        self.assertEqual(n, 1)
        self.assertIsNone(d.element.body.find('.//' + qn('wp:anchor')))
        self.assertIsNotNone(d.element.body.find('.//' + qn('wp:inline')))
        # graphic 内容保留
        self.assertIsNotNone(d.element.body.find('.//' + qn('a:graphic')))

    def test_big_anchor_kept_floating(self):
        from docx.oxml import parse_xml
        from docx.oxml.ns import nsdecls
        d = _make_doc()
        xml = (
            '<w:p %s><w:r><w:drawing>'
            '<wp:anchor distT="0" distB="0" distL="0" distR="0" simplePos="0" '
            'relativeHeight="0" behindDoc="0" locked="0" layoutInCell="1" allowOverlap="1">'
            '<wp:simplePos x="0" y="0"/>'
            '<wp:positionH relativeFrom="column"><wp:posOffset>0</wp:posOffset></wp:positionH>'
            '<wp:positionV relativeFrom="paragraph"><wp:posOffset>0</wp:posOffset></wp:positionV>'
            '<wp:extent cx="5400000" cy="3600000"/>'
            '<wp:docPr id="2" name="chart"/>'
            '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            '<a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture"/>'
            '</a:graphic>'
            '</wp:anchor></w:drawing></w:r></w:p>'
        ) % nsdecls("w", "wp")
        d.element.body.append(parse_xml(xml))
        self.assertEqual(restructure.inline_small_anchors(d), 0)
        self.assertIsNotNone(d.element.body.find('.//' + qn('wp:anchor')))

    def test_anchors_idempotent(self):
        d = _make_doc()  # 无锚定图
        self.assertEqual(restructure.inline_small_anchors(d), 0)


if __name__ == "__main__":
    unittest.main()
