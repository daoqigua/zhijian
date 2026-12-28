#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""横向分页表格续接单元测试 (A4 财报宽表修复)。

背景: Excel 宽表"先横后纵"打印, 每页是同一行带的列切片(14 列横切 3 页)。
旧管线只会纵向续接, 右页列整块丢失; 且列聚类把密排数字焊成巨列、表头行
被 y 守卫吞掉。修复三件套: 竖线权威列界(v_rules)+表头行 -3 守卫+切片链
合并(_table_continues_h/_merge_table_h)。

覆盖: 三片网格表合并成一张宽表(表头拼接/数据右接)、重复表头的同位表
(纵向续表形态)不横向误并、竖线不全(只有部分列界)时内容不丢。
运行:
  <venv>/python.exe -m unittest tests.test_hmerge -v
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import fitz  # noqa: E402

import build_docx  # noqa: E402


def _slice_page(cols, doc, n_rows=4, y0=60.0, row_h=18.0, x0=54.0,
                col_w=162.0, vlines=None, footer=True):
    """往同一 doc 追加一页网格表切片: cols[j]=第 j 列(表头+数据, 共
    n_rows 项)。共用 doc 保证页号递增(横向切片链的前提)。列宽取
    162pt=整版心 3 列, 左片才会"贴右缘"(横向判据的前提)。"""
    page = doc.new_page(width=595, height=320)
    ys = [y0 + i * row_h for i in range(n_rows + 1)]
    for y in ys:
        page.draw_line((x0, y), (x0 + col_w * len(cols), y),
                       color=(0, 0, 0), width=0.8)
    xs = [x0 + i * col_w for i in range(len(cols) + 1)]
    for x in (vlines if vlines is not None else xs):
        if x0 <= x <= xs[-1]:
            page.draw_line((x, ys[0]), (x, ys[-1]),
                           color=(0, 0, 0), width=0.8)
    for ci, col in enumerate(cols):
        page.insert_text((xs[ci] + 6, ys[0] + 13), col[0],
                         fontsize=9, fontname="china-s")
        for ri in range(1, n_rows):
            page.insert_text((xs[ci] + 6, ys[ri] + 13), col[ri],
                             fontsize=9, fontname="china-s")
    if footer:
        page.insert_text((54, 300), "footer", fontsize=8)
    return page


def _assemble_pages(doc):
    """跑装配层的表格合并(不写 docx): 直接复用 assemble 的合并语义。
    注意: 内存 doc 连续 new_page 会让早先的 Page 包装失效(PyMuPDF),
    必须重新从 doc 取页。"""
    pages = list(doc)
    tabs = []
    for page in pages:
        rows = build_docx.page_rows(page)
        for t in build_docx.detect_tables(page, rows):
            if t.get("type") != "table":
                continue
            blobs = build_docx.path_blobs(page, [])
            trs = build_docx.table_rows(page, t, rows, blobs)
            if trs:
                t["rows"] = trs
                t["page_h"] = page.rect.height   # 装配层注入的字段
                tabs.append(t)
    # 复刻 assemble 的合并循环(纵向优先, 横向对最近一张表)
    out = []
    last_tab = None
    for it in tabs:
        if out and build_docx._table_continues(out[-1], it):
            build_docx._merge_table(out[-1], it)
            last_tab = out[-1]
            continue
        if last_tab is not None and build_docx._table_continues_h(last_tab, it):
            build_docx._merge_table_h(last_tab, it)
            continue
        out.append(it)
        last_tab = it
    return out


def _cell(c):
    if isinstance(c, list):
        return "".join(p for k, p in c if k == "text")
    return str(c)


class TestHorizontalMerge(unittest.TestCase):

    def test_three_slices_merge_into_one_wide_table(self):
        """三片 3+3+2 列 → 一张 8 列表; 表头拼接、数据右接。"""
        doc = fitz.open()
        for cols in (
            [("项目", "甲", "乙"), ("一", "11", "12"), ("二", "21", "22")],
            [("四", "41", "42"), ("五", "51", "52"), ("六", "61", "62")],
            [("同比", "s1", "s2"), ("备注", "n1", "n2")],
        ):
            _slice_page(cols, doc, n_rows=3)
        out = _assemble_pages(doc)
        self.assertEqual(len(out), 1, "三片应合并成一张")
        rows = out[0]["rows"]
        self.assertEqual(len(rows), 3)
        self.assertEqual(len(rows[0]), 8, "表头 3+3+2 列全拼接")
        self.assertEqual([_cell(c) for c in rows[0]],
                         ["项目", "一", "二", "四", "五", "六", "同比", "备注"])
        self.assertEqual([_cell(c) for c in rows[1]],
                         ["甲", "11", "21", "41", "51", "61", "s1", "n1"])
        self.assertEqual([_cell(c) for c in rows[2]],
                         ["乙", "12", "22", "42", "52", "62", "s2", "n2"])

    def test_repeated_header_not_merged_horizontally(self):
        """每页同位同表头的两张表(纵向续表形态)不许横向误并。"""
        cols = [("项目", "甲", "乙"), ("一", "11", "12"), ("二", "21", "22")]
        doc = fitz.open()
        _slice_page(cols, doc, n_rows=3)
        _slice_page(cols, doc, n_rows=3)
        out = _assemble_pages(doc)
        self.assertEqual(len(out), 2, "表头重复=不是切片, 保持两张")

    def test_partial_vlines_keep_content(self):
        """竖线只画了左半(生成器常样): 右半靠带内内容细分, 内容不丢。"""
        cols = [("项目", "甲", "乙"), ("一", "11", "12"), ("二", "21", "22"),
                ("三", "31", "32")]
        doc = fitz.open()
        _slice_page(cols, doc, n_rows=3, col_w=120.0,
                    vlines=[54, 174, 294, 414])
        page = doc[0]
        rows = build_docx.page_rows(page)
        t = build_docx.detect_tables(page, rows)[0]
        trs = build_docx.table_rows(page, t, rows, [])
        texts = [_cell(c) for c in trs[1]]
        self.assertIn("31", texts, "竖线外的列内容不能丢")
        hdr = [_cell(c) for c in trs[0]]
        self.assertIn("三", hdr, "竖线外的列表头不能丢")

    def test_header_row_kept(self):
        """表头行 bbox 压线也不许被吞(旧 +2 守卫的教训)。"""
        cols = [("项目", "甲", "乙"), ("一", "11", "12")]
        doc = fitz.open()
        _slice_page(cols, doc, n_rows=3)
        page = doc[0]
        rows = build_docx.page_rows(page)
        t = build_docx.detect_tables(page, rows)[0]
        trs = build_docx.table_rows(page, t, rows, [])
        first = [_cell(c) for c in trs[0]]
        self.assertIn("项目", first, "表头行必须在")


if __name__ == "__main__":
    unittest.main()
