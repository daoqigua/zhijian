#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨页表格续接合并单元测试 (v4.5)。

覆盖: _table_continues 几何判据的正/负样本、_merge_table 的"续表"行
丢弃 + 模糊去重表头(容忍行聚类串行) + 跨三页链式合并、writer 的
w:tblHeader 落盘。
运行:
  <venv>/python.exe -m unittest tests.test_tablemerge -v
"""
import os
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import build_docx  # noqa: E402


def _tbl(page, last=None, rules=(700.0, 790.0), x=(57.0, 538.0), cols=None,
         rows=None, page_h=808.0):
    return {"type": "table", "page": page, "last_page": last or page,
            "y": rules[0], "x0": x[0], "x1": x[1], "rules_y": list(rules),
            "cols": cols or [(57 + i * 48, 105 + i * 48) for i in range(10)],
            "page_h": page_h, "rows": rows or []}


def _row(*texts):
    return [[("text", t)] if t else "" for t in texts]


class TestTableContinues(unittest.TestCase):
    def test_positive(self):
        a = _tbl(5)
        b = _tbl(6, rules=(61.0, 430.0))
        self.assertTrue(build_docx._table_continues(a, b))

    def test_not_consecutive_page(self):
        self.assertFalse(build_docx._table_continues(_tbl(5), _tbl(7)))

    def test_prev_not_near_page_bottom(self):
        a = _tbl(5, rules=(700.0, 680.0))       # rules_y 末 680 < 808-95
        self.assertFalse(build_docx._table_continues(a, _tbl(6)))

    def test_next_not_near_page_top(self):
        b = _tbl(6, rules=(200.0, 430.0))       # rules_y 首 200 > 115
        self.assertFalse(build_docx._table_continues(_tbl(5), b))

    def test_x_disjoint(self):
        a = _tbl(5, x=(57.0, 260.0))
        b = _tbl(6, x=(300.0, 538.0))
        self.assertFalse(build_docx._table_continues(a, b))

    def test_col_count_mismatch(self):
        a = _tbl(5, cols=[(57.0, 150.0), (150.0, 300.0), (300.0, 538.0)])
        b = _tbl(6, cols=[(57.0, 200.0), (200.0, 538.0)])
        self.assertFalse(build_docx._table_continues(a, b))

    def test_col_center_drift_beyond_tolerance(self):
        cols = [(57.0 + i * 48, 105.0 + i * 48) for i in range(10)]
        drifted = [(57.0 + i * 48 + (40 if i == 5 else 0),
                    105.0 + i * 48 + (40 if i == 5 else 0)) for i in range(10)]
        self.assertFalse(build_docx._table_continues(_tbl(5, cols=cols),
                                                     _tbl(6, cols=drifted)))

    def test_real_world_drift_within_tolerance(self):
        # CNKI 实测: 同一逻辑表跨页聚类漂 17~21pt, 必须放行
        cols = [(57.0 + i * 48, 105.0 + i * 48) for i in range(10)]
        drifted = [(57.0 + i * 48 + (20 if i in (4, 5, 6, 7, 8) else 0),
                    105.0 + i * 48 + (20 if i in (4, 5, 6, 7, 8) else 0))
                   for i in range(10)]
        self.assertTrue(build_docx._table_continues(
            _tbl(5, cols=cols, rules=(252.0, 772.0)),
            _tbl(6, cols=drifted, rules=(61.0, 430.0))))


class TestMergeTable(unittest.TestCase):
    def test_drops_xubiao_row_and_repeated_header(self):
        a = _tbl(5, rows=[_row("盆地", "气田", "井号", "CH4"),
                          _row("塔里木", "阿克莫木", "MA4-B2H", "78.04")])
        b = _tbl(6, rows=[_row("续表 3", "", "", ""),
                          _row("盆地", "气田", "城井号3-15-15", "89.60CH4"),
                          _row("", "和田河", "MA4-10H", "83.67")])
        build_docx._merge_table(a, b)
        self.assertTrue(a["repeat_header"])
        self.assertEqual(a["last_page"], 6)
        # 续表行 + 重复表头都被丢, 只剩数据行
        self.assertEqual(len(a["rows"]), 3)
        txt = build_docx._norm_cell(a["rows"][-1][1])
        self.assertEqual(txt, "和田河")

    def test_keeps_data_when_header_not_repeated(self):
        a = _tbl(5, rows=[_row("年份", "需求")])
        b = _tbl(6, rows=[_row("2027", "2878"), _row("2028", "2900")])
        build_docx._merge_table(a, b)
        self.assertEqual(len(a["rows"]), 3)
        self.assertTrue(a["repeat_header"])

    def test_chains_three_pages(self):
        a = _tbl(5, rows=[_row("A")])
        b = _tbl(6, rules=(61.0, 772.0), rows=[_row("B")])   # 中间段整页
        c = _tbl(7, rules=(61.0, 430.0), rows=[_row("C")])   # 末段贴页顶
        build_docx._merge_table(a, b)
        self.assertTrue(build_docx._table_continues(a, c))
        build_docx._merge_table(a, c)
        self.assertEqual(a["last_page"], 7)
        self.assertEqual(len(a["rows"]), 3)


class TestWriterTblHeader(unittest.TestCase):
    def test_merged_table_sets_tblheader(self):
        items = [{"type": "table", "repeat_header": True,
                  "rows": [_row("表头一", "表头二"),
                           _row("数据一", "数据二")]}]
        out = os.path.join(tempfile.mkdtemp(prefix="tm_"), "m.docx")
        build_docx.build_docx(items, None, out)
        xml = zipfile.ZipFile(out).read("word/document.xml").decode("utf-8")
        self.assertIn("w:tblHeader", xml)

    def test_uniform_table_style(self):
        # 统一表样式(2026-10-02): 所有表一个模样 —— 首行表头跨页重复
        # (不再只限合并续表)、表头居中加粗、单元格单倍行距零段距垂直居中
        items = [{"type": "table",
                  "rows": [_row("表头一", "表头二"),
                           _row("数据一", "数据二")]}]
        out = os.path.join(tempfile.mkdtemp(prefix="tm_"), "p.docx")
        build_docx.build_docx(items, None, out)
        xml = zipfile.ZipFile(out).read("word/document.xml").decode("utf-8")
        self.assertIn("w:tblHeader", xml)                      # 首行跨页重复
        hdr = xml.split("<w:tr>")[1]
        self.assertIn('<w:jc w:val="center"/>', hdr)           # 表头居中
        self.assertIn("<w:b/>", hdr)                           # 表头加粗
        body = xml.split("<w:tr>")[2]
        self.assertIn('<w:spacing w:after="0" w:line="240"', body)
        self.assertIn('<w:vAlign w:val="center"/>', body)      # 垂直居中


if __name__ == "__main__":
    unittest.main()
