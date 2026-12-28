#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""混合式表格行聚类单元测试 (v4.6)。

背景: 旧 10pt y0 逐对比较被行内下标当桥焊死相邻行(CNKI 表3 实测:
行距 12.7pt、下标到下行主字 ~9pt, 五口井并成一行); 纯带式归属(拿
rules_y 当行真值)在缺横线表上多行落一带。混合式 = 横线带硬边界 +
基线行锚聚视觉行 + 行距众数窗口吸并竖跨居中单元格。

覆盖: 下标/上标链不焊接、上标抢行首锚(正锚修正)、稀疏 2× 行距表、
两级表头分带、竖跨居中单元格吸收、正常满线表零扰动、行距众数估计。
断言按内容取列(不绑列位, 只验行切分与行内配对)。
运行:
  <venv>/python.exe -m unittest tests.test_tablerows -v
"""
import os
import re
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import fitz  # noqa: E402

import build_docx  # noqa: E402


def _cell_text(c):
    if not isinstance(c, list):
        return c if isinstance(c, str) else ""
    return "".join(p for k, p in c if k == "text")


def _make_page(spans, rule_ys, width=595.0, height=320.0,
               x_left=57.0, x_right=538.0):
    """spans: [(x, baseline_y, text, size)], rules: 整宽横线 y 列表。"""
    doc = fitz.open()
    page = doc.new_page(width=width, height=height)
    for y in rule_ys:
        page.draw_line((x_left, y), (x_right, y), color=(0, 0, 0), width=0.8)
    for x, y, t, sz in spans:
        page.insert_text((x, y), t, fontsize=sz, fontname="china-s")
    return page


def _rows_for(page):
    rows = build_docx.page_rows(page)
    tabs = build_docx.detect_tables(page, rows)
    assert tabs, "合成表未被识别"
    return build_docx.table_rows(page, tabs[0], rows, [])


def _texts(trows):
    return [[_cell_text(c) for c in r] for r in (trows or [])]


def _data_rows(got, well_re=r"^W\d"):
    """取含井号的数据行(保持行序), 返回 (井号, 行内数值) 序列。"""
    out = []
    for row in got:
        wells = [c for c in row if re.match(well_re, c)]
        vals = [c for c in row if re.fullmatch(r"\d+\.\d+", c)]
        if wells:
            out.append((wells[0], vals[0] if vals else None))
    return out


# 井号列 x=207, 层位列 x=271, 数值列 x=311 (仿 CNKI 表3 列位)
X_WELL, X_LAYER, X_VAL = 207.0, 271.0, 311.0


class TestSubscriptNoWeld(unittest.TestCase):
    def test_subscript_rows_not_welded(self):
        # 5 行数据 pitch 13pt, 每行层位 K+下标'1'(4.1pt, 基线 +1),
        # 数据区无横线(缺线表)。旧 10pt 逐对比较会把 5 行焊成 1-2 行。
        spans = [(57.0, 60.0, "井号", 7.3), (311.0, 60.0, "产量", 7.3)]
        for i in range(5):
            base = 80.0 + i * 13.0
            spans += [(X_WELL, base, f"W{i + 1}", 7.3),
                      (X_LAYER, base, "K", 7.3),
                      (X_LAYER + 6.0, base + 1.0, "1", 4.1),
                      (X_VAL, base, f"{10 + i}.0", 7.3)]
        got = _texts(_rows_for(_make_page(spans, [50.0, 65.0, 160.0])))
        self.assertEqual(got[0][0], "井号")            # 表头行独立
        self.assertEqual(_data_rows(got),
                         [(f"W{i + 1}", f"{10 + i}.0") for i in range(5)])

    def test_subscript_text_attached_to_own_row(self):
        # 下标必须跟本行主字, 不能落到下一行
        spans = [(X_WELL, 80.0, "W1", 7.3), (X_LAYER, 80.0, "K", 7.3),
                 (X_LAYER + 6.0, 81.0, "1", 4.1),
                 (X_WELL, 93.0, "W2", 7.3), (X_LAYER, 93.0, "C", 7.3)]
        got = _texts(_rows_for(_make_page(spans, [50.0, 65.0, 120.0])))
        k1 = [r for r in got if any("K" in c for c in r)]
        self.assertEqual(len(k1), 1)
        self.assertIn("K1", k1[0])

    def test_superscript_canon_anchor(self):
        # DP305/DPH302 实测bug: 行2 的上标(3.3pt, 基线 -3.5)基线排序在前
        # 抢走行首锚, 表观行距 12.7→9.2 被 0.75×p 窗口误吸。正锚修正后
        # 必须分成两行。
        spans = [(X_WELL, 80.0, "W1", 7.3), (X_VAL, 80.0, "10.0", 7.3),
                 (X_WELL, 92.7, "W2", 7.3), (X_VAL, 92.7, "20.0", 7.3),
                 (X_LAYER + 8.0, 89.2, "2", 3.3)]   # 上标, 基线高于主字
        got = _texts(_rows_for(_make_page(spans, [50.0, 65.0, 120.0])))
        self.assertEqual(_data_rows(got), [("W1", "10.0"), ("W2", "20.0")])

    def test_tight_pitch_table_not_welded(self):
        # 行距 8pt(<10) 的密排表: 旧 10pt 整表焊死, 基线锚必须逐行劈开
        spans = [(57.0, 60.0, "井号", 7.3)]
        for i in range(6):
            spans += [(X_WELL, 76.0 + i * 8.0, f"W{i + 1}", 7.3)]
        got = _texts(_rows_for(_make_page(spans, [50.0, 65.0, 130.0])))
        self.assertEqual([w for w, _ in _data_rows(got)],
                         [f"W{i + 1}" for i in range(6)])


class TestBandAndPitch(unittest.TestCase):
    def test_sparse_double_pitch_rows_split(self):
        # 稀疏表行距均匀 2×p(26pt): 众数=26, 窗口 19.5 < 26 → 行照样劈开。
        # (带高/1.6×p 版会因 26 < 1.6×26 把 4 行焊成 2 行)
        spans = []
        for i in range(4):
            spans += [(X_WELL, 80.0 + i * 26.0, f"W{i + 1}", 7.3)]
        got = _texts(_rows_for(_make_page(spans, [50.0, 65.0, 190.0])))
        self.assertEqual([w for w, _ in _data_rows(got)],
                         [f"W{i + 1}" for i in range(4)])

    def test_two_level_header_bands(self):
        # 两级表头: 带1=竖跨父行, 带2=子表头行, 数据区缺横线 4 行
        spans = [(380.0, 60.0, "主要组分", 7.3),
                 (57.0, 73.0, "井号", 7.3), (311.0, 73.0, "产量", 7.3)]
        for i in range(4):
            spans += [(X_WELL, 92.0 + i * 13.0, f"W{i + 1}", 7.3),
                      (X_VAL, 92.0 + i * 13.0, f"{20 + i}.0", 7.3)]
        got = _texts(_rows_for(_make_page(spans,
                                          [50.0, 65.0, 78.0, 150.0])))
        self.assertEqual(len(got), 6)
        self.assertIn("主要组分", got[0])             # 父行独占一带
        self.assertIn("井号", got[1])                 # 子表头行
        self.assertEqual([w for w, _ in _data_rows(got)],
                         [f"W{i + 1}" for i in range(4)])

    def test_centered_label_absorbed(self):
        # 竖跨居中单元格('气田甲')在行1/行2 之间(锚差 6.5 < 0.75×13),
        # 应并入相邻行而不是自成一 junk 行
        spans = [(57.0, 60.0, "井号", 7.3)]
        for i in range(3):
            spans += [(X_WELL, 80.0 + i * 13.0, f"W{i + 1}", 7.3)]
        spans.append((140.0, 86.5, "气田甲", 7.3))    # 行1 锚 +6.5
        got = _texts(_rows_for(_make_page(spans, [50.0, 65.0, 130.0])))
        self.assertEqual([w for w, _ in _data_rows(got)],
                         [f"W{i + 1}" for i in range(3)])
        label_rows = [r for r in got if any("气田甲" in c for c in r)]
        self.assertEqual(len(label_rows), 1)
        self.assertTrue(any(c.startswith("W") for c in label_rows[0]))

    def test_fully_ruled_table_unchanged(self):
        # 满线表(每行间都有横线): 新旧行为必须一致
        spans = [(57.0, 60.0, "井号", 7.3), (311.0, 60.0, "产量", 7.3)]
        rule_ys = [50.0, 65.0]
        for i in range(4):
            base = 78.0 + i * 13.0
            spans += [(X_WELL, base, f"W{i + 1}", 7.3),
                      (X_VAL, base, f"{30 + i}.0", 7.3)]
            rule_ys.append(base + 6.5)
        got = _texts(_rows_for(_make_page(spans, rule_ys)))
        self.assertEqual(_data_rows(got),
                         [(f"W{i + 1}", f"{30 + i}.0") for i in range(4)])


class TestLinePitch(unittest.TestCase):
    def test_mode_beats_centered_noise(self):
        # 竖跨居中单元格插出 ~0.5×p 伪行距, 众数必须落在真实行距桶
        anchors = [100.0, 106.2, 112.6, 125.3, 138.0, 144.4, 157.1]
        self.assertEqual(build_docx._table_line_pitch(anchors), 12.5)

    def test_tie_prefers_larger_bucket(self):
        # 12.7×2 与 6.4×2 并列 → 取大桶(数据行距优先, 宁可少并不误并)
        self.assertEqual(build_docx._table_line_pitch(
            [0.0, 12.7, 25.4, 31.8, 38.2]), 12.5)

    def test_median_fallback(self):
        # 稀疏表各行距互不相同 → 退中位数
        self.assertAlmostEqual(build_docx._table_line_pitch(
            [0.0, 10.1, 30.4, 60.9]), 20.3, places=1)

    def test_none_for_single_line_or_noise(self):
        self.assertIsNone(build_docx._table_line_pitch([100.0]))
        self.assertIsNone(build_docx._table_line_pitch([100.0, 101.3]))


class TestGutterSplit(unittest.TestCase):
    """横线 y 对齐的左右两张真表 → 按无横线空档切分(ResNet p11 实测)。"""

    def test_side_by_side_tables_split(self):
        # 左表 x[57,260] 右表 x[300,538], 横线同 y、间隙 40pt
        rule_ys = [50.0, 65.0, 130.0]
        spans = []
        for base in (60.0, 92.0, 105.0):
            spans += [(70.0, base, "甲", 7.3), (150.0, base, "乙", 7.3),
                      (330.0, base, "丙", 7.3), (430.0, base, "丁", 7.3)]
        doc = fitz.open()
        page = doc.new_page(width=595.0, height=200.0)
        for y in rule_ys:
            page.draw_line((57, y), (260, y), color=(0, 0, 0), width=0.8)
            page.draw_line((300, y), (538, y), color=(0, 0, 0), width=0.8)
        for x, y, t, sz in spans:
            page.insert_text((x, y), t, fontsize=sz, fontname="china-s")
        rows = build_docx.page_rows(page)
        tabs = build_docx.detect_tables(page, rows)
        self.assertEqual(len(tabs), 2)
        left = next(t for t in tabs if t["x1"] < 300)
        right = next(t for t in tabs if t["x0"] > 260)
        lrows = _texts(build_docx.table_rows(page, left, rows, []))
        rrows = _texts(build_docx.table_rows(page, right, rows, []))
        self.assertTrue(any(any("甲" in c for c in r) for r in lrows))
        self.assertTrue(any(any("乙" in c for c in r) for r in lrows))
        self.assertTrue(any(any("丙" in c for c in r) for r in rrows))
        # 左表内容不得串进右表, 反之亦然
        self.assertFalse(any(any("甲" in c for c in r) for r in rrows))
        self.assertFalse(any(any("丙" in c for c in r) for r in lrows))

    def test_real_table_with_column_gap_not_split(self):
        # 满宽横线跨过列距的真表 → 不切分(列距再宽也有横线盖着)
        spans = [(X_WELL, 80.0, "W1", 7.3), (X_VAL, 80.0, "10.0", 7.3),
                 (X_WELL, 93.0, "W2", 7.3), (X_VAL, 93.0, "20.0", 7.3)]
        page = _make_page(spans, [50.0, 65.0, 120.0])
        rows = build_docx.page_rows(page)
        self.assertEqual(len(build_docx.detect_tables(page, rows)), 1)


class TestParentSpan(unittest.TestCase):
    """两级表头父格: 带底部分横线的段范围 = 跨列真值 → TBL_SPAN 哨兵,
    writer 转 w:gridSpan(宿主格居中), 哨兵本身绝不落进 XML。"""

    def _two_level_page(self):
        # 仿 CNKI 表3: 满宽线按列分段画, 65 处的部分横线只盖 col4-9
        seg_edges = [57.0, 117.0, 184.0, 251.0, 299.7, 339.9, 377.8,
                     417.9, 458.0, 498.1, 538.3]
        doc = fitz.open()
        page = doc.new_page(width=595.0, height=200.0)
        for y in (50.0, 78.0, 150.0):
            for a, b in zip(seg_edges, seg_edges[1:]):
                page.draw_line((a, y), (b, y), color=(0, 0, 0), width=0.8)
        for a, b in zip(seg_edges[4:], seg_edges[5:]):   # 部分横线
            page.draw_line((a, 65.0), (b, 65.0), color=(0, 0, 0), width=0.8)
        spans = [(390.0, 60.0, "主要组分", 7.3)]
        for i, x in enumerate(seg_edges[4:-1]):
            spans.append((x + 8.0, 71.0, f"C{i}", 7.3))
        for i, x in enumerate(seg_edges[:4]):
            spans.append((x + 8.0, 71.0, f"L{i}", 7.3))
        for j, base in enumerate((92.0, 105.0)):
            spans.append((X_WELL, base, f"W{j + 1}", 7.3))
            spans.append((311.0, base, f"{10 + j}.0", 7.3))
        for x, y, t, sz in spans:
            page.insert_text((x, y), t, fontsize=sz, fontname="china-s")
        return page

    def test_gridspan_emitted_and_no_leak(self):
        page = self._two_level_page()
        rows = build_docx.page_rows(page)
        tabs = build_docx.detect_tables(page, rows)
        self.assertEqual(len(tabs), 1)
        trows = build_docx.table_rows(page, tabs[0], rows, [])
        self.assertEqual(trows[0][0], "")              # 覆盖列外的格不动
        self.assertEqual(trows[0][5], build_docx.TBL_SPAN)
        self.assertEqual(trows[0][-1], build_docx.TBL_SPAN)
        host = "".join(p for k, p in trows[0][4] if k == "text")
        self.assertEqual(host, "主要组分")
        items = [{"type": "table", "rows": trows,
                  "cols": tabs[0].get("_cols")}]
        out = os.path.join(tempfile.mkdtemp(prefix="sp_"), "s.docx")
        build_docx.build_docx(items, None, out)
        xml = zipfile.ZipFile(out).read("word/document.xml").decode("utf-8")
        self.assertIn('w:gridSpan w:val="6"', xml)
        self.assertNotIn(build_docx.TBL_SPAN, xml)     # 哨兵零泄漏
        self.assertIn('w:jc w:val="center"', xml)      # 宿主格居中

    def test_full_width_rule_no_span(self):
        # 满宽表(无部分横线) → 无哨兵无 gridSpan
        spans = [(X_WELL, 80.0, "W1", 7.3), (X_VAL, 80.0, "10.0", 7.3),
                 (X_WELL, 93.0, "W2", 7.3), (X_VAL, 93.0, "20.0", 7.3)]
        page = _make_page(spans, [50.0, 65.0, 120.0])
        rows = build_docx.page_rows(page)
        tabs = build_docx.detect_tables(page, rows)
        trows = build_docx.table_rows(page, tabs[0], rows, [])
        self.assertNotIn(build_docx.TBL_SPAN,
                         [c for r in trows for c in r])
        items = [{"type": "table", "rows": trows,
                  "cols": tabs[0].get("_cols")}]
        out = os.path.join(tempfile.mkdtemp(prefix="sp_"), "p.docx")
        build_docx.build_docx(items, None, out)
        xml = zipfile.ZipFile(out).read("word/document.xml").decode("utf-8")
        self.assertNotIn("w:gridSpan", xml)


class TestStrayRuleTrim(unittest.TestCase):
    """_trim_stray_rules: 只剪远离主体的孤立端点线。"""

    def test_trims_far_tail_rule(self):
        # ResNet p5 实测形状: 6 条线聚在 79~139, 一条孤线掉到 664
        ys = [79.0, 83.7, 105.8, 124.2, 129.3, 139.0, 664.0]
        self.assertEqual(build_docx._trim_stray_rules(ys),
                         [79.0, 83.7, 105.8, 124.2, 129.3, 139.0])

    def test_trims_far_head_rule(self):
        ys = [71.0, 465.0, 500.0, 530.0, 566.0, 620.0]
        self.assertEqual(build_docx._trim_stray_rules(ys),
                         [465.0, 500.0, 530.0, 566.0, 620.0])

    def test_keeps_dense_rule_group(self):
        # ResNet p4 整页真表: 18 条线最远间隙 71pt, 一条都不该剪
        ys = [72.1, 80.9, 89.7, 98.5, 124.1, 150.0, 175.8, 201.7,
              210.5, 219.3, 261.5, 289.3, 317.3, 345.1, 351.1, 371.9,
              443.2, 455.6, 480.1]
        self.assertEqual(build_docx._trim_stray_rules(ys), ys)

    def test_never_drops_below_min(self):
        # 只剩 3 条时即使间距 >120pt 也必须停手(否则区域被剪空)
        ys = [10.0, 300.0, 600.0]
        self.assertEqual(build_docx._trim_stray_rules(ys), ys)

    def test_dedup_and_gap_filter(self):
        # 去重: 与前一条相差 ≤0.5pt 的线算同一条(CNKI p2 实测有 578.9
        # 零高带), 差 1pt 的算两条不同的线
        ys = [50.0, 50.0, 50.2, 51.0, 120.0, 121.0]
        self.assertEqual(build_docx._trim_stray_rules(ys),
                         [50.0, 51.0, 120.0, 121.0])

    def test_trims_both_ends(self):
        ys = [5.0, 200.0, 260.0, 320.0, 380.0, 900.0]
        self.assertEqual(build_docx._trim_stray_rules(ys),
                         [200.0, 260.0, 320.0, 380.0])


class TestRegionRowRelease(unittest.TestCase):
    """区域吞行判据与 table_rows 准入(in_tab)对齐: 中心点落进表格 bbox
    但整行 x 超出表格的行必须放行, 否则主循环跳过、表格不收, 整行丢失
    (实测 12 份 59 行: ResNet 'VGG-16 is based on our test…' 等)。"""

    def _assemble(self, spans, rule_ys):
        import collections
        page = _make_page(spans, rule_ys, width=595.0, height=320.0)
        # _make_page 返回的 page 属于独立 Document, assemble 直接收它
        media = tempfile.mkdtemp(prefix="rel_")
        items = build_docx.assemble(page.parent, media,
                                    collections.defaultdict(int))
        return items

    @staticmethod
    def _para_text(items):
        out = []
        for it in items:
            if it["type"] in ("para", "caption", "heading"):
                out.append("".join(p for k, p in it.get("runs", [])
                                   if k == "text"))
        return "".join(out)

    def test_row_overhanging_right_edge_released(self):
        # 表 x 57~538; 一行正文 x 420~575(右伸 37pt, 中心在 bbox 内)
        spans = [(207.0, 60.0, "井号", 7.3), (311.0, 60.0, "产量", 7.3),
                 (X_WELL, 80.0, "W1", 7.3), (X_VAL, 80.0, "10.0", 7.3),
                 (X_WELL, 93.0, "W2", 7.3), (X_VAL, 93.0, "20.0", 7.3),
                 (480.0, 106.0, "ResNet-50 tests", 7.3)]  # x1≈582, 右伸 44pt
        items = self._assemble(spans, [50.0, 65.0, 160.0])
        hay = self._para_text(items).replace(" ", "")
        self.assertIn("ResNet-50tests", hay)
        # 表格里不该有它
        tbl_txt = "".join(_cell_text(c) for it in items if it["type"] == "table"
                          for r in it["rows"] for c in r)
        self.assertNotIn("ResNet-50", tbl_txt.replace(" ", ""))

    def test_row_overhanging_left_edge_released(self):
        # 表注行 x 20~180(左伸 37pt, 中心在 bbox 内)
        spans = [(207.0, 60.0, "井号", 7.3), (311.0, 60.0, "产量", 7.3),
                 (X_WELL, 80.0, "W1", 7.3), (X_VAL, 80.0, "10.0", 7.3),
                 (20.0, 106.0, "Note: data source is the annual report of "
                                "helium industry", 7.3)]
        items = self._assemble(spans, [50.0, 65.0, 160.0])
        hay = self._para_text(items).replace(" ", "")
        self.assertIn("datasourceistheannualreport", hay)

    def test_normal_table_rows_still_intact(self):
        # 回帰守卫: 放行逻辑不许把真正的表行也放出去
        spans = [(207.0, 60.0, "井号", 7.3), (311.0, 60.0, "产量", 7.3),
                 (X_WELL, 80.0, "W1", 7.3), (X_VAL, 80.0, "10.0", 7.3),
                 (X_WELL, 93.0, "W2", 7.3), (X_VAL, 93.0, "20.0", 7.3)]
        items = self._assemble(spans, [50.0, 65.0, 160.0])
        tbls = [it for it in items if it["type"] == "table"]
        self.assertEqual(len(tbls), 1)
        got = [_cell_text(c) for r in tbls[0]["rows"] for c in r]
        self.assertIn("W1", got)
        self.assertIn("10.0", got)


class TestFragmentGate(unittest.TestCase):
    """公式碎片堆统一回落裁图(2026-10-02): solid≥2 拦不住"行有形、列无
    骨"的公式堆, 它们恰好凑得出 2 个内容格。碎片堆与其他不成表区域走
    同一条裁图路, 输出里不再有垃圾表。"""

    def _assemble(self, spans, rule_ys):
        import collections
        page = _make_page(spans, rule_ys, width=595.0, height=320.0)
        st = collections.defaultdict(int)
        items = build_docx.assemble(page.parent,
                                    tempfile.mkdtemp(prefix="fg_"), st)
        return items, st

    def test_formula_fragments_become_crop(self):
        # 分数线横线把导数公式切成格子: 大部分格子带算子字符, 零 CJK
        spans = [(207.0, 60.0, "x′", 7.3), (311.0, 60.0, "=−csc", 7.3),
                 (207.0, 80.0, "2x", 7.3), (311.0, 80.0, "∗cos", 7.3),
                 (207.0, 100.0, "ln", 7.3), (311.0, 100.0, "=a", 7.3)]
        items, st = self._assemble(spans, [50.0, 65.0, 120.0])
        kinds = [it["type"] for it in items]
        self.assertNotIn("table", kinds)
        self.assertIn("formula", kinds)
        # 触发留痕: 批测审计据此暴露"真表被误裁"
        falls = st.get("fragment_falls")
        self.assertEqual(len(falls), 1)
        self.assertEqual(falls[0]["page"], 0)
        self.assertGreaterEqual(falls[0]["op"], 0.25)
        self.assertLessEqual(falls[0]["cjk"], 0.2)
        self.assertTrue(falls[0]["preview"])

    def test_real_table_with_times_sign_survives(self):
        # × 不算算子: ResNet 表1 "7×7, 64"、数值表不受闸门影响
        spans = [(207.0, 60.0, "尺寸", 7.3), (311.0, 60.0, "卷积", 7.3),
                 (207.0, 80.0, "112×112", 7.3), (311.0, 80.0, "7×7,64", 7.3),
                 (207.0, 100.0, "56×56", 7.3), (311.0, 100.0, "3×3,64", 7.3)]
        items, st = self._assemble(spans, [50.0, 65.0, 120.0])
        self.assertIn("table", [it["type"] for it in items])
        self.assertNotIn("fragment_falls", st)


if __name__ == "__main__":
    unittest.main()
