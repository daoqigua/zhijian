#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""段落重建与分栏表格识别单元测试 (2026-10-03, 用户上报"与原文不符")。

背景(缺陷一, 一行一段): col_lefts 缩进基线取全页 body 行 min x0, 被页
眉/页脚短行拉偏 —— CNKI p1 "收稿日期"块 x0=57、正文边距 94, 每条顶格
续行被判成缩进 37pt 的新段, 摘要 15 行塌成 15 段。修复 = 基线取众数
(_mode_edge) + 边距带/区域内行不投票 + 行宽判据(上一行没撑到右缘众数
基线 = 段落结束, 两端对齐排版的通行重建判据)。

背景(缺陷二, 表格塌平): detect_tables 的"散文切界"对 y 带内**不分栏**
的行投票 —— 双栏页右栏表格的表头/数据带里混着的左栏正文把线组拦腰切
断, CNKI 表1 的三条线永远凑不齐, 整表漏成流水正文。修复 = 散文投票只
算与当前线组 x 范围重叠的行。

运行:
  <venv>/python.exe -m unittest tests.test_paraflow -v
"""
import collections
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import fitz  # noqa: E402

import build_docx  # noqa: E402


def _mode_edge_case():
    return [
        ([94.1, 94.2, 94.0, 57.0, 57.3], False, 94.0),
        ([100.2, 200.4], False, 100.0),          # 平局取外侧(左小)
        ([100.2, 200.4], True, 200.0),           # 平局取外侧(右大)
        ([], False, None),
        ([312.7], True, 313.0),
    ]


class TestModeEdge(unittest.TestCase):
    """行缘众数基线: 抗页眉/页脚短行污染, 平局取外侧。"""

    def test_cases(self):
        for vals, hi, want in _mode_edge_case():
            self.assertEqual(build_docx._mode_edge(vals, hi=hi), want)


def _mk_page(spans, rules=(), width=595.0, height=420.0):
    """spans: [(x, baseline_y, text, size)]; rules: [(y, x0, x1)]。"""
    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    for y, x0, x1 in rules:
        page.draw_line((x0, y), (x1, y), color=(0, 0, 0), width=0.8)
    for x, y, t, sz in spans:
        page.insert_text((x, y), t, fontsize=sz, fontname="china-s")
    return page


def _assemble(page):
    media = tempfile.mkdtemp(prefix="pf_")
    return build_docx.assemble(page.parent, media,
                               collections.defaultdict(int))


def _paras(items):
    out = []
    for it in items:
        if it["type"] == "para":
            out.append("".join(p for k, p in it["runs"] if k == "text"))
    return out


# 34 个全角字 @9.7pt: x 94.1 → x1≈424, 四行同宽即"两端对齐的段中行"
FULL = "氦是自然界中熔点和沸点最低的元素兼具化学惰性与强扩散性等独特物理化性"
assert len(FULL) >= 32


class TestParaMerge(unittest.TestCase):
    """缩进基线众数 + 行宽判据: 页眉短行不许把正文打散成一行一段。"""

    def test_header_short_line_does_not_poison_baseline(self):
        # 页眉行 x0=57(y=40, 边距带), 正文四行顶格 x0=94.1:
        # 旧 min 基线=57 → 每行被判缩进 37pt → 4 段; 众数基线=94 → 1 段。
        spans = [(57.1, 46.0, "第 34 卷第 12 期", 8.2)]
        for k in range(4):
            spans.append((94.1, 100.0 + k * 15.0, FULL, 9.7))
        paras = _paras(_assemble(_mk_page(spans)))
        body = [t for t in paras if "氦是自然界" in t]
        self.assertEqual(len(body), 1)
        self.assertIn(FULL, body[0])
        self.assertEqual(body[0].count(FULL), 4)   # 四行全部并入一段

    def test_short_line_ends_paragraph(self):
        # 第 3 行只写到 x≈288(段末短行), 第 4 行顶格 → 必须断成两段。
        spans = [(94.1, 100.0, FULL, 9.7),
                 (94.1, 115.0, FULL, 9.7),
                 (94.1, 130.0, FULL[:20], 9.7),
                 (94.1, 145.0, FULL, 9.7)]
        paras = _paras(_assemble(_mk_page(spans)))
        self.assertEqual(len(paras), 2)
        self.assertTrue(paras[0].endswith(FULL[:20]))
        self.assertEqual(paras[1], FULL)

    def test_big_vertical_gap_breaks_even_without_punct(self):
        # 上一行与下一行间隙 30pt+ (跨显示公式/图的形态), 行末无标点
        # 也要断, 否则公式前后两截句子焊死成一段。
        spans = [(94.1, 100.0, FULL, 9.7),
                 (94.1, 145.0, FULL, 9.7)]
        paras = _paras(_assemble(_mk_page(spans)))
        self.assertEqual(len(paras), 2)

    def test_true_first_line_indent_still_breaks(self):
        # 防过度合并: 第 3 行是真首行缩进(x0=115, +21pt) → 断段。
        spans = [(94.1, 100.0, FULL, 9.7),
                 (94.1, 115.0, FULL, 9.7),
                 (115.0, 130.0, FULL, 9.7)]
        paras = _paras(_assemble(_mk_page(spans)))
        self.assertEqual(len(paras), 2)
        self.assertEqual(paras[0].count(FULL), 2)
        self.assertEqual(paras[1].count(FULL), 1)


class TestBandProseColumnFilter(unittest.TestCase):
    """detect_tables 散文切界必须分栏: 右栏表格 y 带里的左栏正文
    不许把线组切断(CNKI 表1 塌平的根源)。"""

    def test_left_prose_does_not_kill_right_table(self):
        # 右栏三线表 x 333..538 (y=100 顶线/125 表头线/250 底线),
        # 左栏同 y 带铺满长散文行。
        spans = []
        for k, y in enumerate((106.0, 116.0, 131.0, 141.0, 151.0,
                               161.0, 171.0, 181.0, 191.0, 201.0)):
            spans.append((57.0, y, FULL, 9.7))
        # 右栏表头碎片(短) 与数据行(短数字)
        spans += [(340.0, 112.0, "自产量/", 9.0),
                  (410.0, 112.0, "消耗量/", 9.0),
                  (340.0, 122.0, "25.0", 9.0),
                  (410.0, 122.0, "1614.00", 9.0),
                  (340.0, 136.0, "28.0", 9.0),
                  (410.0, 136.0, "1802.00", 9.0)]
        page = _mk_page(spans, rules=[(100.0, 333.6, 538.3),
                                      (125.0, 333.6, 538.3),
                                      (250.0, 333.6, 538.3)])
        rows = build_docx.page_rows(page)
        tabs = build_docx.detect_tables(page, rows)
        self.assertTrue(tabs, "右栏三线表被左栏散文切断, 未识别成表")
        self.assertGreater(tabs[0]["x0"], 300)

    def test_same_column_prose_still_cuts(self):
        # 回归守卫: 同栏的散文行依然要切断线组(两张上下相邻的表)。
        spans = [(65.0, 144.0, FULL + "氦气供应链安全面临严峻挑战。", 9.7)]
        page = _mk_page(spans, rules=[(100.0, 57.0, 538.0),
                                      (115.0, 57.0, 538.0),
                                      (130.0, 57.0, 538.0),
                                      (150.0, 57.0, 538.0),
                                      (165.0, 57.0, 538.0),
                                      (180.0, 57.0, 538.0)])
        rows = build_docx.page_rows(page)
        tabs = build_docx.detect_tables(page, rows)
        self.assertEqual(len(tabs), 2)


if __name__ == "__main__":
    unittest.main()
