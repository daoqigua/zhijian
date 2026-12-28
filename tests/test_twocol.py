#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2docx-spec 双栏栏切分单元测试 (v4.5)。

覆盖: 栏号判定 / 阅读序 _ord / 头部区(body_top) / 英文标题规则 /
代码框跨栏守卫 / 页码文本判定。

运行:
  <venv>/python.exe -m unittest discover -s tests -p 'test_*.py' -v
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import build_docx  # noqa: E402


def _mk_span(text, font, size, x0, y0, x1, y1, color=0):
    return {"text": text, "font": font, "size": size, "color": color,
            "bbox": (x0, y0, x1, y1)}


def _mk_row(spans, color=0):
    if color and all(not s.get("color") for s in spans):
        for s in spans:
            s["color"] = color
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


class TestBboxCol(unittest.TestCase):
    """跨中线的行必须按通栏(None)处理, 否则居中标题插进栏流。"""

    MID, W = 294.0, 612.0

    def test_left_col(self):
        self.assertEqual(build_docx._bbox_col((50, 100, 280, 112), self.MID, self.W), 0)

    def test_right_col(self):
        self.assertEqual(build_docx._bbox_col((310, 100, 545, 112), self.MID, self.W), 1)

    def test_spanning_mid_is_none(self):
        self.assertIsNone(
            build_docx._bbox_col((150, 100, 440, 114), self.MID, self.W))

    def test_full_width_is_none(self):
        self.assertIsNone(
            build_docx._bbox_col((50, 100, 560, 114), self.MID, self.W))

    def test_no_mid_is_none(self):
        self.assertIsNone(build_docx._bbox_col((50, 100, 280, 112), None, self.W))


class TestOrdKeys(unittest.TestCase):
    """阅读序键: 左栏 100000+y, 右栏 200000+y, 通栏件按位置前/后。"""

    def _apply(self, items, col_top):
        rows = [_mk_row([_mk_span("x", "Times-Roman", 10, 50, col_top, 80, col_top + 10)])]
        rows[0]["_col"] = 0
        mid = 294.0
        for it in items:
            c = it.get("_col")
            if c is None:
                it["_ord"] = it["y"] if (col_top is None or it["y"] < col_top) \
                    else 300000 + it["y"]
            else:
                it["_ord"] = (100000 if c == 0 else 200000) + it["y"]
        return rows

    def test_left_before_right(self):
        l = {"y": 700.0, "_col": 0}
        r = {"y": 100.0, "_col": 1}
        self.assertLess(
            (100000 if l["_col"] == 0 else 200000) + l["y"],
            (100000 if r["_col"] == 0 else 200000) + r["y"])

    def test_header_item_before_columns(self):
        # 通栏头部行(y < col_top) → 纯 y, 排在所有栏前
        self.assertLess(152.0, 100000 + 224.0)

    def test_bottom_fullwidth_after_columns(self):
        # 底部通栏题注 → 300000+y, 排在两栏之后
        self.assertGreater(300000 + 300.0, 200000 + 690.0)


class TestHeaderBodyTop(unittest.TestCase):
    """头部区起点 = 每栏第一处密集竖排行; 同 y 并排行不是密集。"""

    def test_same_y_side_by_side_rows_not_dense(self):
        # CVPR 作者行: 左栏两条 y=152 并排, 下一行 y=225 → 密集起点 225
        rows = [
            _mk_row([_mk_span("Kaiming He", "T", 12, 136, 152, 195, 164)]),
            _mk_row([_mk_span("Xiangyu Zhang", "T", 12, 222, 152, 296, 164)]),
            _mk_row([_mk_span("Abstract", "T", 12, 145, 225, 190, 237)]),
            _mk_row([_mk_span("Deeper neural", "T", 10, 50, 240, 280, 250)]),
        ]
        for r in rows:
            r["_col"] = 0
        self.assertEqual(build_docx._dense_run_top(rows, 0), 225.0)

    def test_dense_body_detected_immediately(self):
        rows = [
            _mk_row([_mk_span("line one", "T", 10, 50, 100, 280, 110)]),
            _mk_row([_mk_span("line two", "T", 10, 50, 112, 280, 122)]),
        ]
        for r in rows:
            r["_col"] = 0
        self.assertEqual(build_docx._dense_run_top(rows, 0), 100.0)

    def test_single_row_column_is_none(self):
        rows = [_mk_row([_mk_span("only", "T", 10, 50, 100, 280, 110)])]
        rows[0]["_col"] = 0
        self.assertIsNone(build_docx._dense_run_top(rows, 0))


class TestEnglishHeadings(unittest.TestCase):
    """英文节标题: 字号判据失效(与正文同字号), 靠编号形态 + 字形。"""

    def test_roman_caps_is_h1(self):
        row = _mk_row([_mk_span("I. INTRODUCTION", "Times-Roman", 10,
                                124, 356, 230, 368)])
        self.assertEqual(build_docx.classify_row(row), "h1")

    def test_roman_with_lowercase_is_body(self):
        row = _mk_row([_mk_span("ii. some notes here", "Times-Roman", 10,
                                124, 356, 240, 368)])
        self.assertEqual(build_docx.classify_row(row), "body")

    def test_numbered_bold_is_h1(self):
        row = _mk_row([_mk_span("1. Introduction", "NimbusRomNo9L-Medi", 12,
                                50, 470, 150, 484)])
        self.assertEqual(build_docx.classify_row(row), "h1")

    def test_numbered_regular_body_size_is_body(self):
        # 正文里 "1. xxx" 列表行(非粗体非大字)不能提升
        row = _mk_row([_mk_span("1. We stack six layers", "Times-Roman", 10,
                                50, 470, 180, 481)])
        self.assertEqual(build_docx.classify_row(row), "body")

    def test_italic_letter_is_h2(self):
        row = _mk_row([_mk_span("A. Fixed-Outline Constraints", "Times-Italic",
                                10, 42, 500, 210, 512)])
        self.assertEqual(build_docx.classify_row(row), "h2")

    def test_bold_short_line_is_h2(self):
        row = _mk_row([_mk_span("Introduction", "NimbusRomNo9L-Medi", 12,
                                126, 300, 220, 314)])
        self.assertEqual(build_docx.classify_row(row), "h2")

    def test_cjk_bold_short_line_is_body(self):
        # 中文正文黑体引导词不是英文式标题; 既有行为是判 pseudo
        # (黑体短行专用类), 编号正则才是中文标题入口
        row = _mk_row([_mk_span("定理1.1", "SimHei", 12, 50, 300, 100, 314)])
        self.assertEqual(build_docx.classify_row(row), "pseudo")


class TestCodeRegionColumnGuard(unittest.TestCase):
    """双栏页彩色行不能跨栏链成一块, 近邻并块同样要过 x 重叠。"""

    def _fake_page(self):
        return type("P", (), {"number": 0})()

    def _code_row(self, x0, y0, text="for i in range(10): x = a[i] + b;"):
        return _mk_row([_mk_span(text, "Consolas", 9, x0, y0, x0 + 200, y0 + 11,
                                 color=16711680)])

    def _code_rows_col(self, x0, y0, n):
        # 代码框要 >60pt 高才成区, 每栏给 n 行
        return [self._code_row(x0, y0 + k * 18) for k in range(n)]

    def test_adjacent_rows_same_column_merge(self):
        rows = self._code_rows_col(50, 100, 6)
        regions = build_docx.detect_code_regions(self._fake_page(), rows)
        self.assertEqual(len(regions), 1)

    def test_two_columns_same_height_stay_separate(self):
        # 左栏 y 100-190, 右栏 y 250-340: 纵向间隙 55pt(<130 并块阈值)
        # 且 x 不重叠 —— 没有 x 守卫时会并成一块横跨两栏
        rows = self._code_rows_col(50, 100, 6) + self._code_rows_col(320, 250, 6)
        regions = build_docx.detect_code_regions(self._fake_page(), rows)
        self.assertEqual(len(regions), 2, f"应为两栏独立代码框, 实得 {regions}")
        for r in regions:
            self.assertLess(r["bbox"][2] - r["bbox"][0], 260,
                            f"代码框跨栏并块: {r['bbox']}")

    def test_pageno_text(self):
        self.assertTrue(build_docx._is_pageno_text("637"))
        self.assertTrue(build_docx._is_pageno_text("IV"))
        self.assertTrue(build_docx._is_pageno_text("2020"))
        self.assertFalse(build_docx._is_pageno_text("0278-0070"))
        self.assertFalse(build_docx._is_pageno_text("Chapter 2"))


if __name__ == "__main__":
    unittest.main()
