# -*- coding: utf-8 -*-
"""数学证据链单元测试(math_evidence.py)。

覆盖: 分数线五重证据 → LaTeX; 上下标链; CJK/无数学内容拒绝;
穿越竖线拒绝; 双分数线(嵌套/并列)保守回落 None。
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import fitz  # noqa: E402

import build_docx  # noqa: E402
import math_evidence  # noqa: E402


def span(text, x0, y0, x1, y1, size=11, base=None, font="CMMI12"):
    return {"text": text, "bbox": (x0, y0, x1, y1),
            "x0": x0, "y0": y0, "x1": x1, "y1": y1,
            "size": size, "base": base if base is not None else y1,
            "font": font}


def page_with_bar(x0=210, y=100, x1=260):
    doc = fitz.open()
    page = doc.new_page(width=595, height=300)
    page.draw_line(fitz.Point(x0, y), fitz.Point(x1, y), width=0.8)
    return page


class TestFractionEvidence(unittest.TestCase):

    def test_simple_fraction(self):
        """y = (x+1)/(2x) 五重证据全过 → y = \\frac{x+1}{2x}。"""
        page = page_with_bar()
        spans = [
            span("y", 150, 90, 160, 104, size=12),      # 左侧
            span("=", 168, 90, 180, 104, size=12),      # 左侧
            span("x", 210, 81, 220, 93, size=11),       # 分子
            span("+", 226, 81, 236, 93, size=11),
            span("1", 244, 81, 252, 93, size=11),
            span("2", 216, 107, 226, 119, size=11),     # 分母
            span("x", 232, 107, 242, 119, size=11),
        ]
        lat = math_evidence.region_latex(spans, page, (145, 75, 270, 125))
        self.assertEqual(lat, r"y=\frac{x+1}{2x}")

    def test_crossing_vertical_rejected(self):
        """竖笔画穿越分数线(如大括号) → 结构不确定 → None。"""
        doc = fitz.open()
        page = doc.new_page(width=595, height=300)
        page.draw_line(fitz.Point(210, 100), fitz.Point(260, 100), width=0.8)
        page.draw_line(fitz.Point(235, 70), fitz.Point(235, 130), width=0.8)
        spans = [
            span("x", 210, 81, 220, 93, size=11),
            span("1", 244, 81, 252, 93, size=11),
            span("2", 216, 107, 226, 119, size=11),
            span("x", 232, 107, 242, 119, size=11),
        ]
        lat = math_evidence.region_latex(spans, page, (205, 65, 270, 135))
        self.assertIsNone(lat)

    def test_two_bars_rejected(self):
        """两条分数线(嵌套/并列) → v1 保守回落 None。"""
        doc = fitz.open()
        page = doc.new_page(width=595, height=300)
        page.draw_line(fitz.Point(210, 90), fitz.Point(260, 90), width=0.8)
        page.draw_line(fitz.Point(210, 120), fitz.Point(260, 120), width=0.8)
        spans = [
            span("a", 215, 71, 225, 83, size=11),
            span("b", 215, 101, 225, 113, size=11),
            span("c", 215, 131, 225, 143, size=11),
        ]
        lat = math_evidence.region_latex(spans, page, (205, 65, 270, 150))
        self.assertIsNone(lat)

    def test_cjk_rejected(self):
        """区域里带中文 → 不是纯公式 → None(回落裁图保住中文)。"""
        page = page_with_bar()
        spans = [
            span("收", 210, 81, 220, 93, size=11),
            span("x", 226, 81, 236, 93, size=11),
            span("2", 216, 107, 226, 119, size=11),
            span("x", 232, 107, 242, 119, size=11),
        ]
        lat = math_evidence.region_latex(spans, page, (205, 75, 270, 125))
        self.assertIsNone(lat)


class TestScriptChain(unittest.TestCase):

    def test_superscript(self):
        """小字上浮 → 上标: x^{2}。"""
        page = page_with_bar()
        spans = [
            span("x", 100, 100, 110, 115, size=12, base=115),
            span("2", 112, 102, 118, 110, size=8, base=110),
        ]
        lat = math_evidence.region_latex(spans, page, (95, 95, 130, 120))
        self.assertEqual(lat, "x^{2}")

    def test_subscript(self):
        """小字下沉 → 下标: x_{i}。"""
        page = page_with_bar()
        spans = [
            span("x", 100, 100, 110, 115, size=12, base=115),
            span("i", 112, 114, 117, 122, size=8, base=121),
        ]
        lat = math_evidence.region_latex(spans, page, (95, 95, 130, 128))
        self.assertEqual(lat, "x_{i}")

    def test_symbol_mapping(self):
        """× ≤ α 等符号映射为 LaTeX 控制序列。"""
        page = page_with_bar()
        spans = [
            span("a", 100, 100, 108, 114, size=11, base=114),
            span("×", 110, 100, 118, 114, size=11, base=114),
            span("α", 120, 100, 130, 114, size=11, base=114),
            span("≤", 132, 100, 142, 114, size=11, base=114),
            span("3", 144, 100, 150, 114, size=11, base=114),
        ]
        lat = math_evidence.region_latex(spans, page, (95, 95, 160, 120))
        self.assertEqual(lat, r"a\times\alpha\le3")


class TestDetectTextMathSpans(unittest.TestCase):

    def test_display_region_carries_spans(self):
        """detect_text_math 的显示区域必须带 spans(证据链的原料)。"""
        doc = fitz.open()
        page = doc.new_page(width=595, height=300)
        page.draw_line(fitz.Point(210, 100), fitz.Point(260, 100), width=0.8)
        rows = [
            {"spans": [span("x", 210, 81, 220, 93),
                       span("+", 226, 81, 236, 93),
                       span("1", 244, 81, 252, 93)],
             "text": "x+1", "x0": 210, "x1": 252, "y0": 81, "y1": 93,
             "size": 11},
            {"spans": [span("2", 216, 107, 226, 119),
                       span("x", 232, 107, 242, 119)],
             "text": "2x", "x0": 216, "x1": 242, "y0": 107, "y1": 119,
             "size": 11},
        ]
        display, inline, tm_rows = build_docx.detect_text_math(rows, [])
        self.assertEqual(len(display), 1, "两行公式应并成一个区域")
        self.assertTrue(display[0].get("spans"), "区域必须带 spans")
        lat = math_evidence.region_latex(
            display[0]["spans"], page, display[0]["bbox"])
        self.assertEqual(lat, r"\frac{x+1}{2x}")


if __name__ == "__main__":
    unittest.main()
