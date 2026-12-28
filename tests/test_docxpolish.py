#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""docx_polish 成品版面体检单元测试。

合成 docx 造六类缺陷(连排空段/图片变形/超版心/SOLID 底纹/标题跳级/
字体回退)验证判据, 外加一条 postcheck 假阳性回归: 连续 OMML 公式段
不算空段(postcheck 检 out_math.docx 报「12 连续空段」即误判公式区)。

运行:
  <venv>/python.exe -m unittest tests.test_docxpolish -v
"""
import io
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

from docx import Document  # noqa: E402
from docx.oxml import parse_xml  # noqa: E402
from docx.oxml.ns import nsdecls, qn  # noqa: E402
from docx.shared import Cm, Emu  # noqa: E402
from PIL import Image  # noqa: E402

import docx_polish  # noqa: E402


def _png(w=100, h=40):
    buf = io.BytesIO()
    Image.new("RGB", (w, h), (200, 60, 60)).save(buf, format="PNG")
    buf.seek(0)
    return buf


def _omath_para(text="x"):
    """只含一个 OMML 公式的段落(无 w:t, 有 m:oMath)。"""
    return parse_xml(
        '<w:p %s><m:oMath %s><m:r><m:t>%s</m:t></m:r></m:oMath></w:p>'
        % (nsdecls('w'), nsdecls('m'), text))


class DocxPolishTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="polish_t_")

    def _save(self, doc, name="t.docx"):
        path = os.path.join(self.tmp, name)
        doc.save(path)
        return path

    def _clean_doc(self):
        doc = Document()
        doc.add_heading("一级标题", level=1)
        doc.add_paragraph("这是一段正常的正文内容, 用来撑起文档结构。")
        doc.add_paragraph("第二段正文, 保证没有空段连排。")
        return doc

    # ── 1. 连排空段 ──
    def test_clean_doc_no_findings(self):
        r = docx_polish.polish_check(self._save(self._clean_doc()))
        self.assertEqual(r["errors"], [])
        self.assertEqual(r["warns"], [])
        self.assertEqual(r["stats"]["max_empty_run"], 0)

    def test_consecutive_empty_paras_error(self):
        doc = self._clean_doc()
        for _ in range(12):
            doc.add_paragraph("")
        path = os.path.join(self.tmp, "t12.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(len(r["errors"]), 1)
        self.assertIn("连排空段 12", r["errors"][0])
        self.assertEqual(r["stats"]["max_empty_run"], 12)

    def test_four_empty_paras_below_threshold(self):
        doc = self._clean_doc()
        for _ in range(4):
            doc.add_paragraph("")
        path = os.path.join(self.tmp, "t4.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["errors"], [])
        self.assertEqual(r["stats"]["max_empty_run"], 4)

    # ── 2. OMML 公式段不是空段(postcheck 假阳性回归) ──
    def test_omath_paras_not_empty(self):
        doc = self._clean_doc()
        for i in range(12):
            doc.element.body.append(_omath_para("x_%d" % i))
        path = os.path.join(self.tmp, "tmath.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["errors"], [])
        self.assertEqual(r["stats"]["max_empty_run"], 0)

    # ── 3. 图片拉伸变形 ──
    def test_image_aspect_distortion_warns(self):
        doc = self._clean_doc()
        doc.add_picture(_png(), width=Emu(914400),
                        height=Emu(1828800))          # 1:2, 原图 5:2
        doc.add_picture(_png(), width=Emu(914400))    # 正常: 高按原图比例
        path = os.path.join(self.tmp, "taspect.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["errors"], [])
        self.assertEqual(r["stats"]["distorted"], 1)
        self.assertTrue(any("拉伸变形" in w for w in r["warns"]))

    # ── 4. 图片超版心 ──
    def test_image_overflow_error(self):
        doc = self._clean_doc()
        doc.add_picture(_png(), width=Cm(20))         # 远超可用版心
        path = os.path.join(self.tmp, "tover.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["stats"]["oversized"], 1)
        self.assertTrue(any("超出版心" in e for e in r["errors"]))

    def test_image_within_width_ok(self):
        doc = self._clean_doc()
        doc.add_picture(_png(), width=Cm(10))
        path = os.path.join(self.tmp, "tok.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["stats"]["oversized"], 0)
        self.assertEqual(r["errors"], [])

    # ── 5. SOLID 底纹 ──
    def test_solid_shading_error(self):
        doc = self._clean_doc()
        p = doc.add_paragraph("带底纹的段落")
        p._p.get_or_add_pPr().append(parse_xml(
            '<w:shd %s w:val="solid" w:fill="1B6B7A"/>' % nsdecls('w')))
        path = os.path.join(self.tmp, "tshd.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["stats"]["solid_shd"], 1)
        self.assertTrue(any("SOLID" in e for e in r["errors"]))

    # ── 6. 标题跳级(Heading 样式与 pdf2docx 数字样式两种形态) ──
    def test_heading_skip_warns(self):
        doc = self._clean_doc()
        doc.add_heading("二级", level=2)
        doc.add_heading("直接跳四级", level=4)
        path = os.path.join(self.tmp, "th.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["stats"]["heading_skips"], 1)
        self.assertTrue(any("H2→H4" in w for w in r["warns"]))

    def test_numeric_style_heading_skip(self):
        doc = self._clean_doc()
        for val in ("1", "3"):
            doc.element.body.append(parse_xml(
                '<w:p %s><w:pPr><w:pStyle w:val="%s"/></w:pPr>'
                '<w:r><w:t>标题</w:t></w:r></w:p>' % (nsdecls('w'), val)))
        path = os.path.join(self.tmp, "tnum.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["stats"]["heading_skips"], 1)
        self.assertTrue(any("H1→H3" in w for w in r["warns"]))

    # ── 7. 字体回退 ──
    def test_risky_font_warns(self):
        doc = self._clean_doc()
        run = doc.add_paragraph("花字体段落").runs[0]
        run.font.name = "Comic Sans MS"
        path = os.path.join(self.tmp, "tfont.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertIn("Comic Sans MS", r["stats"]["risky_fonts"])
        self.assertTrue(any("白名单外字体" in w for w in r["warns"]))

    def test_safe_font_silent(self):
        doc = self._clean_doc()
        run = doc.add_paragraph("常规字体段落").runs[0]
        run.font.name = "Consolas"
        path = os.path.join(self.tmp, "tfont2.docx")
        doc.save(path)
        r = docx_polish.polish_check(path)
        self.assertEqual(r["stats"]["risky_fonts"], [])


if __name__ == "__main__":
    unittest.main()
