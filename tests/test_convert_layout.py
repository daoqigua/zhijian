#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""convert 保版式路线的上标提升单元测试 (2026-10-03)。

pdf2docx 把上标排成基线小字 run(作者行角标 5pt vs 正文 11pt), 不设
vertAlign —— Word 里看着是"秦胜飞 1"而不是"秦胜飞¹"。promote_superscripts
按段内相对字号 + 短数字/字母串恢复真上标; 页脚小字块整段同字号不误伤。
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import convert  # noqa: E402
from docx import Document  # noqa: E402
from docx.shared import Pt  # noqa: E402


def _mk_para(doc, parts):
    """parts: [(text, size_pt)] 依序造 run。"""
    p = doc.add_paragraph()
    for text, sz in parts:
        r = p.add_run(text)
        if sz:
            r.font.size = Pt(sz)
    return p


class TestPromoteSuperscripts(unittest.TestCase):
    def test_author_superscript_promoted(self):
        d = Document()
        p = _mk_para(d, [("秦胜飞", 11.0), ("1", 5.0), ("，孙琦森", 11.0),
                         ("1", 5.0)])
        n = convert.promote_superscripts(d)
        self.assertGreaterEqual(n, 2)
        self.assertTrue(p.runs[1].font.superscript)
        self.assertTrue(p.runs[3].font.superscript)
        self.assertFalse(p.runs[0].font.superscript)

    def test_multi_char_marker(self):
        # "1,3" 这类多角标
        d = Document()
        p = _mk_para(d, [("LU Duo ", 11.0), ("1,3", 5.0), ("，", 11.0)])
        convert.promote_superscripts(d)
        self.assertTrue(p.runs[1].font.superscript)

    def test_uniform_small_paragraph_untouched(self):
        # 页脚小字块: 整段同字号(无"段内大字号"参照)不许动
        d = Document()
        p = _mk_para(d, [("收稿日期：2025-12-11 责任编辑：赵奎涛", 7.3)])
        n = convert.promote_superscripts(d)
        self.assertEqual(n, 0)
        self.assertFalse(p.runs[0].font.superscript)

    def test_long_small_run_not_promoted(self):
        # 长小字 run(≥7 字符)不是角标形态(可能是日期尾巴), 不动
        d = Document()
        p = _mk_para(d, [("正文摘要在下述", 11.0), ("2025-12", 7.0),
                         ("继续正文内容", 11.0)])
        n = convert.promote_superscripts(d)
        self.assertEqual(n, 0)

    def test_table_cells_covered(self):
        d = Document()
        t = d.add_table(rows=1, cols=1)
        c = t.cell(0, 0)
        p = c.paragraphs[0]
        r1 = p.add_run("（×10")
        r1.font.size = Pt(9.0)
        r2 = p.add_run("4")
        r2.font.size = Pt(5.0)
        r3 = p.add_run("m")
        r3.font.size = Pt(9.0)
        r4 = p.add_run("3")
        r4.font.size = Pt(5.0)
        r5 = p.add_run("）")
        r5.font.size = Pt(9.0)
        convert.promote_superscripts(d)
        self.assertTrue(r2.font.superscript)
        self.assertTrue(r4.font.superscript)
        self.assertFalse(r3.font.superscript)

    def test_already_superscript_skipped(self):
        d = Document()
        p = _mk_para(d, [("text ", 11.0), ("1", 5.0)])
        p.runs[1].font.superscript = True
        before = p.runs[1].font.superscript
        convert.promote_superscripts(d)
        self.assertEqual(p.runs[1].font.superscript, before)


if __name__ == "__main__":
    unittest.main()
