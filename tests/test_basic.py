#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2docx-spec 基础单元测试 (v3 扩充)。

运行:
  <venv>/python.exe -m unittest discover -s tests -p 'test_*.py' -v
"""
import os
import sys
import tempfile
import unittest

# 让 tests/ 能 import scripts/ 下的模块
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import convert  # noqa: E402
import verify  # noqa: E402
import extract_spec  # noqa: E402
import build_docx  # noqa: E402
from docx import Document  # noqa: E402
from docx.oxml import OxmlElement  # noqa: E402
from docx.oxml.ns import qn  # noqa: E402
from docx.shared import Cm, Pt  # noqa: E402


class TestFontResolve(unittest.TestCase):
    def test_strip_subset_prefix(self):
        self.assertEqual(convert.strip_subset("ABCDEF+SimSun"), "SimSun")
        self.assertEqual(convert.strip_subset("宋体"), "宋体")

    def test_resolve_cjk(self):
        ascii_f, east_f = convert.resolve_font("ABCDEF+SimSun")
        self.assertEqual(ascii_f, "宋体")
        self.assertEqual(east_f, "宋体")

    def test_resolve_ascii_falls_back_eastasia(self):
        ascii_f, east_f = convert.resolve_font("TimesNewRomanPSMT")
        self.assertEqual(ascii_f, "Times New Roman")
        self.assertEqual(east_f, "宋体")  # 中文落点回退


class TestListHelpers(unittest.TestCase):
    def test_classify_bullet(self):
        style, text = convert._classify_list_line("- 第一项")
        self.assertEqual(style, "List Bullet")
        self.assertEqual(text, "第一项")

    def test_classify_number(self):
        style, text = convert._classify_list_line("1) 编号项")
        self.assertEqual(style, "List Number")
        self.assertEqual(text, "编号项")


class TestTextNormalization(unittest.TestCase):
    def test_similarity_equal_after_normalize(self):
        a = "这是 一段 中文 English text"
        b = "这是一段中文 English text"  # 去掉多余空格
        self.assertAlmostEqual(verify.text_similarity(a, b), 1.0, places=2)

    def test_similarity_low_for_different(self):
        s = verify.text_similarity("完全不同的内容", "hello world foo bar")
        self.assertLess(s, 0.5)


class TestSpecRoundTrip(unittest.TestCase):
    def _make_ref(self, path):
        d = Document()
        n = d.styles["Normal"]
        n.font.name = "宋体"
        n.element.rPr.rFonts.set(qn("w:eastAsia"), "宋体")
        n.font.size = Pt(10.5)
        n.paragraph_format.line_spacing = 1.5
        h1 = d.styles["Heading 1"]
        h1.font.name = "黑体"
        h1.element.rPr.rFonts.set(qn("w:eastAsia"), "黑体")
        h1.font.size = Pt(16)
        for s in d.sections:
            s.top_margin = Cm(2.5)
        d.save(path)

    def test_extract_spec_fields(self):
        with tempfile.TemporaryDirectory() as td:
            ref = os.path.join(td, "ref.docx")
            self._make_ref(ref)
            spec = extract_spec.extract_spec(ref)
            self.assertEqual(spec["normal"]["font"], "宋体")
            self.assertEqual(spec["normal"]["size"], 10.5)
            self.assertEqual(spec["normal"]["line_spacing"], 1.5)
            self.assertEqual(spec["headings"]["1"]["font"], "黑体")
            self.assertEqual(spec["headings"]["1"]["size"], 16.0)
            self.assertEqual(spec["margins"]["top"], 2.5)


class TestEvaluateReport(unittest.TestCase):
    def test_pass_text_only(self):
        rep = {"engine": "text-only (无 LibreOffice)", "text_similarity": 1.0,
               "font_alignment": {"target_body_font": "宋体",
                                  "all_body_match_target": True}}
        out = verify.evaluate_report(rep, text_threshold=0.98, visual_threshold=0.80)
        self.assertTrue(out["passed"])
        self.assertEqual(out["failure_reasons"], [])

    def test_fail_low_text(self):
        rep = {"engine": "text-only (无 LibreOffice)", "text_similarity": 0.5,
               "font_alignment": None}
        out = verify.evaluate_report(rep, text_threshold=0.98, visual_threshold=0.80)
        self.assertFalse(out["passed"])
        self.assertIn("text_similarity_below_threshold", out["failure_reasons"])

    def test_pass_with_structure_thresholds_none_default(self):
        """v3: structure_thresholds 默认 None, 不卡结构门。"""
        rep = {"engine": "text-only (无 LibreOffice)", "text_similarity": 0.99,
               "structure": {"short_fragment_rate": 0.5,  # 高于默认阈值
                              "max_space_before_pt": 100,
                              "tab_residual_count": 10,
                              "page_number_paragraphs": 5,
                              "section_count": 10},
               "font_alignment": None}
        out = verify.evaluate_report(rep, text_threshold=0.98, visual_threshold=0.80)
        self.assertTrue(out["passed"], "默认 structure_thresholds=None, 不卡结构门")


class TestStructureAudit(unittest.TestCase):
    """v3 新增: structure_audit 纯结构指标测试。"""

    def _make_doc_with_issues(self):
        """造一个含短碎片 + 大段前距 + tab + 孤立页码的 docx。"""
        d = Document()

        # 短碎片段(≤5字非图非图题)
        p = d.add_paragraph("abc")
        pPr = p._p.get_or_add_pPr()
        pStyle = OxmlElement("w:pStyle")
        pStyle.set(qn("w:val"), "Normal")
        pPr.insert(0, pStyle)

        # 大段前距
        p2 = d.add_paragraph("滥用段前距")
        pPr2 = p2._p.get_or_add_pPr()
        spacing = OxmlElement("w:spacing")
        spacing.set(qn("w:before"), str(int(80 * 20)))  # 80pt → twentieths
        pPr2.append(spacing)

        # 孤立页码段
        d.add_paragraph("12")

        return d

    def test_audit_detects_issues(self):
        d = self._make_doc_with_issues()
        result = verify.structure_audit(d)
        self.assertIsInstance(result, dict)
        self.assertGreater(result["total_paragraphs"], 0)
        self.assertGreater(result["short_fragment_rate"], 0,
                           "应检测到短碎片")
        self.assertGreater(result["max_space_before_pt"], 50,
                           "应检测到段前距超标")
        self.assertGreaterEqual(result["page_number_paragraphs"], 1,
                                "应检测到孤立页码")

    def test_audit_clean_doc(self):
        """干净文档指标应低。"""
        d = Document()
        p = d.add_paragraph("这是一段足够长的正文内容, 不算短碎片, 也没有结构问题。")
        result = verify.structure_audit(d)
        self.assertEqual(result["short_fragment_rate"], 0.0)
        # docx 默认无 spacing/tab/section
        self.assertEqual(result["tab_residual_count"], 0)


class TestEvaluateReportStructure(unittest.TestCase):
    """v3 新增: evaluate_report 启用 structure_thresholds 时硬卡。"""

    def test_fail_short_fragment_rate(self):
        rep = {"engine": "text-only (无 LibreOffice)", "text_similarity": 0.99,
               "structure": {"short_fragment_rate": 0.5,
                              "max_space_before_pt": 10,
                              "tab_residual_count": 0,
                              "page_number_paragraphs": 0,
                              "section_count": 1},
               "font_alignment": None}
        th = {"max_short_fragment_rate": 0.01}  # 严格阈值
        out = verify.evaluate_report(rep, text_threshold=0.98,
                                     visual_threshold=0.80,
                                     structure_thresholds=th)
        self.assertFalse(out["passed"])
        self.assertIn("structure_short_fragment_rate_exceeded",
                      out["failure_reasons"])

    def test_fail_space_before_abuse(self):
        rep = {"engine": "text-only (无 LibreOffice)", "text_similarity": 0.99,
               "structure": {"short_fragment_rate": 0.0,
                              "max_space_before_pt": 100,
                              "tab_residual_count": 0,
                              "page_number_paragraphs": 0,
                              "section_count": 1},
               "font_alignment": None}
        th = {"max_space_before_pt": 24}
        out = verify.evaluate_report(rep, text_threshold=0.98,
                                     visual_threshold=0.80,
                                     structure_thresholds=th)
        self.assertFalse(out["passed"])
        self.assertIn("structure_space_before_abuse", out["failure_reasons"])

    def test_pass_when_structure_clean(self):
        rep = {"engine": "text-only (无 LibreOffice)", "text_similarity": 0.99,
               "structure": {"short_fragment_rate": 0.01,
                              "max_space_before_pt": 10,
                              "tab_residual_count": 0,
                              "page_number_paragraphs": 0,
                              "section_count": 1},
               "font_alignment": None}
        th = verify.DEFAULT_STRUCTURE_THRESHOLDS
        out = verify.evaluate_report(rep, text_threshold=0.98,
                                     visual_threshold=0.80,
                                     structure_thresholds=th)
        self.assertTrue(out["passed"])


class TestVisualSimilarityDemoted(unittest.TestCase):
    """v3 新增: visual_similarity 不再硬卡 failures, 改为 notes。"""

    def test_visual_below_threshold_goes_to_notes(self):
        rep = {"engine": "libreoffice",
               "text_similarity": 0.99,
               "page_match": True,
               "page_size_match": True,
               "visual_similarity": 0.5,  # 低于 0.80
               "visual_similarity_per_page": [0.5],
               "font_alignment": None}
        out = verify.evaluate_report(rep, text_threshold=0.98,
                                     visual_threshold=0.80)
        # 不应在 failures 中
        self.assertNotIn("visual_similarity_below_threshold",
                         out["failure_reasons"])
        # 应在 notes 中提及
        notes = " ".join(out.get("notes") or [])
        self.assertIn("visual_similarity", notes)


class TestPromoteHeadingsPattern(unittest.TestCase):
    """v3.1: 章节标题/摘要走模式规则, 不受字号比例门槛限制。"""

    def _doc_with_body(self):
        d = Document()
        for _ in range(6):
            p = d.add_paragraph("这是正文段落, 用于垫出中位字号。")
            p.runs[0].font.size = Pt(10.5)
        return d

    def test_chapter_promotes_h1_despite_same_size(self):
        d = self._doc_with_body()
        p = d.add_paragraph("一、问题重述")
        p.runs[0].font.size = Pt(10.5)  # 与正文同号, 比例 1.0
        convert.promote_headings(d)
        self.assertEqual(p.style.name, "Heading 1")

    def test_abstract_promotes_h1(self):
        d = self._doc_with_body()
        p = d.add_paragraph("摘要")
        p.runs[0].font.size = Pt(14)  # 14/10.5 = 1.33, 但旧门槛 1.9/1.5 也不会给 H1
        convert.promote_headings(d)
        self.assertEqual(p.style.name, "Heading 1")

    def test_size_gate_still_applies_to_plain_text(self):
        d = self._doc_with_body()
        p = d.add_paragraph("这不是标题的普通加粗句子而已")
        p.runs[0].font.size = Pt(10.5)
        convert.promote_headings(d)
        self.assertEqual(p.style.name, "Normal")

    def test_chapter_too_long_not_promoted(self):
        d = self._doc_with_body()
        long_txt = "一、" + "这是一个非常长的所谓章节标题" * 3  # >25 字
        p = d.add_paragraph(long_txt)
        p.runs[0].font.size = Pt(10.5)
        convert.promote_headings(d)
        self.assertEqual(p.style.name, "Normal")


class TestXmlSafe(unittest.TestCase):
    """build_docx 文本层控制字符消毒(实测 IEEE TCAD 2006 老产商 PDF 必崩)。"""

    def test_strips_control_and_surrogates(self):
        self.assertEqual(build_docx._xml_safe("ab\x00cd\x08ef"), "abcdef")
        self.assertEqual(build_docx._xml_safe("ok\x7ftext"), "oktext")
        self.assertEqual(build_docx._xml_safe("a\ud800b\ufffec"), "abc")

    def test_keeps_cjk_and_symbols(self):
        s = "氦气 f(x)=∑x²·ℎ"
        self.assertEqual(build_docx._xml_safe(s), s)

    def test_page_rows_drops_pure_control_span(self):
        class _FakePage:
            def get_text(self, spec):
                return {"blocks": [{"type": 0, "lines": [{"bbox": (10, 10, 100, 20), "spans": [
                    {"text": "he\x00llo", "size": 10, "bbox": (10, 10, 50, 20), "font": "Times"},
                    {"text": "\x01\x02", "size": 10, "bbox": (50, 10, 60, 20), "font": "Times"},
                ]}]}]}

        rows = build_docx.page_rows(_FakePage())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["text"], "hello")
        self.assertEqual([s["text"] for s in rows[0]["spans"]], ["hello"])


if __name__ == "__main__":
    unittest.main()
