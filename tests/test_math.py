#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2docx-spec 公式可编辑化(math pipeline)单元测试。

运行:
  <venv>/python.exe -m unittest discover -s tests -p 'test_*.py' -v
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import latex_omml          # noqa: E402
import math_pipeline       # noqa: E402
import build_docx          # noqa: E402


def _mk_span(text, font, size, x0, y0, x1, y1):
    return {"text": text, "font": font, "size": size,
            "bbox": (x0, y0, x1, y1)}


def _mk_row(spans):
    return {
        "spans": spans,
        "text": "".join(s["text"] for s in spans),
        "x0": min(s["bbox"][0] for s in spans),
        "x1": max(s["bbox"][2] for s in spans),
        "y0": min(s["bbox"][1] for s in spans),
        "y1": max(s["bbox"][3] for s in spans),
        "size": max(s["size"] for s in spans),
        "bbox": (min(s["bbox"][0] for s in spans),
                 min(s["bbox"][1] for s in spans),
                 max(s["bbox"][2] for s in spans),
                 max(s["bbox"][3] for s in spans)),
    }


class TestTextMathDetect(unittest.TestCase):
    """文本层公式检测(LaTeX CMMI / Word CambriaMath 有文字层的公式)。"""

    def test_pure_math_row_is_display_region(self):
        row = _mk_row([
            _mk_span("F", "CMMI12", 12, 100, 100, 108, 112),
            _mk_span("(x, y) + ", "CMR12", 12, 108, 100, 160, 112),
            _mk_span("y", "CMMI12", 12, 160, 100, 166, 112),
            _mk_span(" = 0", "CMSY10", 12, 166, 100, 200, 112),
        ])
        display, inline, tm_rows = build_docx.detect_text_math([row], [])
        self.assertEqual(len(display), 1)
        self.assertIn(id(row), tm_rows)
        self.assertNotIn(id(row), inline)

    def test_stacked_fraction_rows_merge(self):
        num = _mk_row([_mk_span("b + c", "CMMI12", 12, 120, 100, 160, 108)])
        den = _mk_row([_mk_span("2a", "CMMI12", 12, 122, 110, 152, 120)])
        display, _, tm_rows = build_docx.detect_text_math([num, den], [])
        self.assertEqual(len(display), 1)
        bb = display[0]["bbox"]
        self.assertEqual(bb[1], 100)          # 顶到分子
        self.assertEqual(bb[3], 120)          # 底到分母
        self.assertIn(id(num), tm_rows)
        self.assertIn(id(den), tm_rows)

    def test_tiny_limit_rows_absorbed_both_sides(self):
        upper = _mk_row([_mk_span("+\u221e", "CMSY8", 8, 96, 88, 108, 96)])
        body = _mk_row([_mk_span("\u02c6 f(t)dt = f(x)", "CMMI12", 12,
                                 90, 100, 200, 114)])
        lower = _mk_row([_mk_span("a", "CMMI8", 8, 92, 117, 98, 125)])
        display, _, tm_rows = build_docx.detect_text_math([upper, body, lower], [])
        self.assertEqual(len(display), 1)
        bb = display[0]["bbox"]
        self.assertEqual(bb[1], 88)           # 上限被向前吸收
        self.assertEqual(bb[3], 125)          # 下限被向后吸收
        self.assertEqual(tm_rows, {id(upper), id(body), id(lower)})

    def test_prose_row_breaks_chain(self):
        m1 = _mk_row([_mk_span("x = 1", "CMMI12", 12, 100, 100, 140, 112)])
        prose = _mk_row([_mk_span("这是一句正文说明文字", "SimSun", 12,
                                  100, 116, 220, 130)])
        m2 = _mk_row([_mk_span("y = 2", "CMMI12", 12, 100, 132, 140, 144)])
        display, _, tm_rows = build_docx.detect_text_math([m1, prose, m2], [])
        self.assertEqual(len(display), 2)
        self.assertNotIn(id(prose), tm_rows)

    def test_mixed_row_yields_inline_runs(self):
        row = _mk_row([
            _mk_span("如果", "SimSun", 12, 90, 100, 114, 114),
            _mk_span("f(x", "CMMI12", 12, 114, 100, 132, 114),
            _mk_span("0", "CMMI8", 8, 132, 108, 137, 114),      # 下标 → 有结构
            _mk_span(")", "CMMI12", 12, 137, 100, 142, 114),
            _mk_span(" 在区间 ", "SimSun", 12, 142, 100, 186, 114),
            _mk_span("\u2211", "CMEX10", 12, 186, 100, 198, 114),  # 大算子
            _mk_span(" 求和", "SimSun", 12, 198, 100, 230, 114),
        ])
        display, inline, tm_rows = build_docx.detect_text_math([row], [])
        self.assertEqual(display, [])
        self.assertNotIn(id(row), tm_rows)
        regs = inline[id(row)]
        self.assertEqual(len(regs), 2)        # f(x_0) 与 ∑ 各一连串
        self.assertEqual(regs[0]["bbox"], (114, 100, 142, 114))

    def test_simple_inline_run_stays_text(self):
        # 单 span、单字号、短小的行内公式文本层本来就可读, 不裁图
        row = _mk_row([
            _mk_span("如果", "SimSun", 12, 90, 100, 114, 114),
            _mk_span("f(x)", "CMMI12", 12, 114, 100, 136, 114),
            _mk_span(" 在区间 ", "SimSun", 12, 136, 100, 180, 114),
            _mk_span("[a, b]", "CMMI12", 12, 180, 100, 208, 114),
            _mk_span(" 上连续", "SimSun", 12, 208, 100, 244, 114),
        ])
        display, inline, tm_rows = build_docx.detect_text_math([row], [])
        self.assertEqual(display, [])
        self.assertNotIn(id(row), inline)
        self.assertNotIn(id(row), tm_rows)

    def test_small_adjacent_span_joins_run(self):
        # 整行 x²+y 是数学主导行会走显示式; 嵌在中文句子里才是行内
        row = _mk_row([
            _mk_span("求解 ", "SimSun", 12, 78, 100, 100, 114),
            _mk_span("x", "CMMI12", 12, 100, 100, 108, 114),
            _mk_span("2", "CMR8", 8, 108, 96, 114, 104),
            _mk_span(" + y", "CMMI12", 12, 114, 100, 146, 114),
            _mk_span(" 的值", "SimSun", 12, 146, 100, 168, 114),
        ])
        _, inline, _ = build_docx.detect_text_math([row], [])
        regs = inline[id(row)]
        self.assertEqual(len(regs), 1)
        self.assertEqual(regs[0]["bbox"][0], 100)
        self.assertEqual(regs[0]["bbox"][2], 146)

    def test_bullet_symbol_not_math(self):
        row = _mk_row([
            _mk_span("要点", "SimSun", 12, 90, 100, 114, 114),
            _mk_span("\u2022", "Symbol", 12, 114, 100, 120, 114),
            _mk_span("内容文字若干", "SimSun", 12, 120, 100, 200, 114),
        ])
        display, inline, _ = build_docx.detect_text_math([row], [])
        self.assertEqual(display, [])
        self.assertNotIn(id(row), inline)

    def test_excluded_rect_skips_row(self):
        row = _mk_row([_mk_span("x = 1", "CMMI12", 12, 100, 100, 140, 112)])
        display, inline, tm_rows = build_docx.detect_text_math(
            [row], [(90, 90, 200, 130)])
        self.assertEqual(display, [])
        self.assertEqual(inline, {})
        self.assertNotIn(id(row), tm_rows)

    def test_span_in_rect(self):
        rect = (100, 100, 140, 114)
        self.assertTrue(build_docx._span_in_rect((102, 101, 138, 112), rect))
        # 绝大部分在框内(小号下标从边上搭一点)仍算抑制目标
        self.assertTrue(build_docx._span_in_rect((98, 99, 114, 110), rect))
        self.assertFalse(build_docx._span_in_rect((80, 96, 114, 104), rect))
        self.assertFalse(build_docx._span_in_rect((150, 101, 180, 112), rect))


class TestLatexToOmml(unittest.TestCase):
    """LaTeX -> OMML 的结构正确性(两条路径都要过)。"""

    def _text(self, latex):
        om = latex_omml.latex_to_omml(latex)
        self.assertIsNotNone(om, "转换失败: " + latex)
        return "".join(om.itertext())

    def test_fraction(self):
        om = latex_omml.latex_to_omml(r"\frac{a}{b}")
        tags = [t.tag.split("}")[-1] for t in om.iter()]
        self.assertIn("f", tags)
        self.assertIn("num", tags)
        self.assertIn("den", tags)

    def test_nary_sum(self):
        om = latex_omml.latex_to_omml(r"\sum_{i=1}^{N} x_i")
        tags = [t.tag.split("}")[-1] for t in om.iter()]
        self.assertIn("nary", tags)
        self.assertIn("chr", tags)
        self.assertIn("limLoc", tags)

    def test_subsup(self):
        om = latex_omml.latex_to_omml(r"x_i^2")
        tags = [t.tag.split("}")[-1] for t in om.iter()]
        self.assertIn("sSubSup", tags)

    def test_delimiter(self):
        om = latex_omml.latex_to_omml(r"\left( a + b \right)")
        tags = [t.tag.split("}")[-1] for t in om.iter()]
        self.assertIn("d", tags)

    def test_matrix(self):
        om = latex_omml.latex_to_omml(r"\begin{pmatrix} a & b \\ c & d \end{pmatrix}")
        tags = [t.tag.split("}")[-1] for t in om.iter()]
        self.assertIn("m", tags)

    def test_root(self):
        om = latex_omml.latex_to_omml(r"\sqrt{x}")
        tags = [t.tag.split("}")[-1] for t in om.iter()]
        self.assertIn("rad", tags)

    def test_no_backslash_leak(self):
        """未识别的控制序列绝不能原样漏进 m:t——宁可判转换失败。"""
        self.assertIsNone(latex_omml.latex_to_omml(r"\sumi=k1Di"))

    def test_reject_junk(self):
        for bad in ("", "   ", "{{{", r"\begin{x}"):
            self.assertIsNone(latex_omml.latex_to_omml(bad) or None
                              if latex_omml.looks_usable(
                                  latex_omml.sanitize(bad)) is False else
                              latex_omml.latex_to_omml(bad))


class TestMathGate(unittest.TestCase):
    """置信度门 + 结构性体检: 垃圾 LaTeX 必须被拦下。"""

    def test_accept_clean(self):
        for good in (r"p_1=0.5", r"K_j=1+\exp(-\lambda_1 t)",
                     r"R=\sum_{k} P\cdot Q_k"):
            ok, why = math_pipeline._valid(good)
            self.assertTrue(ok, good + " 被误杀: " + why)

    def test_reject_operator_run(self):
        for bad in ("P----(1+0.08)", "q[-=--0", r"S_1----\rho"):
            ok, why = math_pipeline._valid(bad)
            self.assertFalse(ok, "未拦住 " + bad)
            self.assertIn("连续运算符", why)

    def test_reject_empty_braces(self):
        self.assertFalse(math_pipeline._valid("x^{}_{}")[0])

    def test_reject_unbalanced(self):
        self.assertFalse(math_pipeline._valid(r"\frac{a{b}")[0])

    def test_reject_symbol_heavy(self):
        """字母数字太少 = 识别把版面噪声当公式了。"""
        self.assertFalse(math_pipeline._valid(r"[][]()===,,,,")[0])

    def test_reject_empty(self):
        self.assertFalse(math_pipeline._valid("")[0])

    def test_trusted_long_formula_allowed(self):
        """trusted(人工核对)内容不受 400 字上限约束——实测带 7 个 underbrace
        中文标注的 415 字目标函数曾被误判"过长"而整体回落成图片。"""
        long_tex = (r"\min Z = \sum_{t=1}^{9} \frac{1}{(1+r)^{t-1}} \left[ "
                    r"\underbrace{c_{i,t}^{prod} x_{i,t}}_{\text{国内生产运维成本}} + "
                    r"\underbrace{(1+\tau) p_{j,t} y_{j,t}}_{\text{含关税进口采购成本}} + "
                    r"\underbrace{c_t^{rec} h_t}_{\text{氦气回收成本}} + "
                    r"\underbrace{c_t^{stor} q_t^{+}}_{\text{战略储备仓储成本}} + "
                    r"\underbrace{c_t^{cap} M_t}_{\text{新增库容建设成本}} + "
                    r"\underbrace{F_i^{inv} b_{i,t}}_{\text{提氦厂基建投资成本}} + "
                    r"\underbrace{\nu \Delta_t}_{\text{供需缺口惩罚成本}} \right]")
        self.assertGreater(len(long_tex), 400)
        ok, why = math_pipeline._valid(long_tex, trusted=True)
        self.assertTrue(ok, why)

    def test_untrusted_long_formula_rejected(self):
        """非 trusted 的超长输出仍然是垃圾, 照旧拒收。"""
        ok, why = math_pipeline._valid("x + " * 200, trusted=False)
        self.assertFalse(ok)
        self.assertEqual(why, "过长")

    def test_trusted_unbalanced_still_rejected(self):
        """trusted 只是放宽启发式, 结构硬校验(括号配平)不放宽。"""
        ok, why = math_pipeline._valid(r"\frac{a{b}" + "x" * 500, trusted=True)
        self.assertFalse(ok)
        self.assertEqual(why, "花括号不配对")


class TestFenceOmml(unittest.TestCase):
    """\\left[..\\right] 经 XSL 转换的三个坑(2026-09-30 实测):

    ① 扁平 fence-mrow 被 XSL 按非 mo 子元素切槽, 项间加号整体丢失;
    ② 多槽位 m:d 在 Word 里靠不住, 合并成单槽位才是 fence 的正确语义;
    ③ 合并时夹在槽位之间的散落 run 必须一起搬, 否则加号再次消失。
    """

    def setUp(self):
        try:
            import latex_omml
        except ImportError:
            self.skipTest("latex_omml 依赖缺失")
        from lxml import etree
        self.etree = etree
        self.M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
        self.latex_omml = latex_omml

    def _convert(self, tex):
        om = self.latex_omml.latex_to_omml(tex, trusted=True)
        self.assertIsNotNone(om)
        return om

    def test_fence_keeps_plus_signs(self):
        om = self._convert(r"\left[ a + b + c \right]")
        text = "".join(om.itertext())
        self.assertEqual(text.count("+"), 2)

    def test_fence_is_single_slot(self):
        om = self._convert(r"\left[ a + b + c \right]")
        for d in om.iter(self.M + "d"):
            self.assertEqual(len(d.findall(self.M + "e")), 1)

    def test_underbrace_annotation_text_kept(self):
        om = self._convert(
            r"\left[ \underbrace{x+y}_{\text{国内生产运维成本}} \right]")
        text = "".join(om.itertext())
        self.assertIn("国内生产运维成本", text)
        self.assertIn("+", text)

    def test_normalize_moves_loose_runs(self):
        """散落在 m:e 之间的 run 合并后必须原序保留在第一个 m:e 里。"""
        etree = self.etree
        d = etree.Element(self.M + "d")
        dPr = etree.SubElement(d, self.M + "dPr")
        e1 = etree.SubElement(d, self.M + "e")
        etree.SubElement(e1, self.M + "t").text = "a"
        r = etree.SubElement(d, self.M + "r")
        etree.SubElement(r, self.M + "t").text = "+"
        e2 = etree.SubElement(d, self.M + "e")
        etree.SubElement(e2, self.M + "t").text = "b"
        out = self.latex_omml._normalize_delimiters(d)
        self.assertEqual(len(out.findall(self.M + "e")), 1)
        texts = [t.text for t in out.iter(self.M + "t")]
        self.assertEqual(texts, ["a", "+", "b"])


class TestGlyphMath(unittest.TestCase):
    """字形识别的结构性约束(不测识别精度, 测不出基准)。"""

    def setUp(self):
        try:
            import glyph_math
        except ImportError:
            self.skipTest("glyph_math 依赖缺失")
        self.gm = glyph_math

    def test_nary_needs_space(self):
        """\\sum 后面必须留空格, 否则会被当成未知命令 \\sumi。"""
        src = open(os.path.join(SCRIPTS, "glyph_math.py"),
                   encoding="utf-8").read()
        self.assertIn('out.append(" ")', src)

    def test_latex_to_omml_roundtrip(self):
        """glyph_math 产出的 LaTeX 必须能被 latex_omml 吃下。"""
        if not self.gm.available():
            self.skipTest("无可用参考字库")
        for tex in (r"\sum k", r"x_1", r"a+b"):
            om = latex_omml.latex_to_omml(tex)
            self.assertIsNotNone(om, tex)


if __name__ == "__main__":
    unittest.main(verbosity=2)
