# -*- coding: utf-8 -*-
"""ocr_crosscheck.py 单测（扫描件双引擎交叉校验）

核心难点是**对齐**，不是比较。两个引擎分行粒度不同、坐标有偏差，
对齐错了就会把「同一行」判成「一边有一边没有」，整个校验结论失真。
实测踩过两次：
  1. 各自按 y 分带 → 行中心差一点就落进相邻带，干净样本一致率只有 70%
  2. 固定 6pt 容差 → 页面倾斜让长行外接框变高，切分点一不同就配不上，
     倾斜样本上只有 11/33 行能配对
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ocr_crosscheck as xc  # noqa: E402


def _line(text, y0, y1=None, x0=100.0, x1=400.0):
    y1 = y0 + 10 if y1 is None else y1
    return {"text": text, "x0": x0, "y0": y0, "x1": x1, "y1": y1, "words": []}


class TestClusterRows(unittest.TestCase):
    def test_groups_close_centers(self):
        self.assertEqual(xc.cluster_rows([10.0, 12.0, 11.0, 50.0], 6.0),
                         [(10.0, 12.0), (50.0, 50.0)])

    def test_all_separate_when_beyond_tol(self):
        self.assertEqual(xc.cluster_rows([0.0, 20.0, 40.0], 6.0),
                         [(0.0, 0.0), (20.0, 20.0), (40.0, 40.0)])

    def test_empty(self):
        self.assertEqual(xc.cluster_rows([], 6.0), [])


class TestAutoTol(unittest.TestCase):
    def test_scales_with_line_height(self):
        """倾斜会让行外接框变高，容差必须跟着放大。"""
        flat = [_line("x", i * 20.0, i * 20.0 + 10) for i in range(5)]
        tilted = [_line("x", i * 20.0, i * 20.0 + 40) for i in range(5)]
        self.assertLess(xc._auto_tol(flat, flat), xc._auto_tol(tilted, tilted))

    def test_floor_is_6pt(self):
        tiny = [_line("x", 0.0, 0.0 + 2)]
        self.assertEqual(xc._auto_tol(tiny, tiny), 6.0)

    def test_cap_is_40pt(self):
        huge = [_line("x", 0.0, 0.0 + 500)]
        self.assertEqual(xc._auto_tol(huge, huge), 40.0)

    def test_empty_falls_back(self):
        self.assertEqual(xc._auto_tol([], []), 6.0)


class TestCompareLines(unittest.TestCase):
    def test_identical_all_matched(self):
        ls = [_line("第一行", 0), _line("第二行", 20), _line("第三行", 40)]
        r = xc.compare_lines(ls, ls, tol=6.0)
        self.assertEqual(r["disagree"], 0)
        self.assertEqual(r["only_one"], 0)
        self.assertGreaterEqual(r["matched"], 3)

    def test_small_y_offset_still_matches(self):
        """两侧行中心差在容差内必须视为同一单元——这是最核心的对齐保证。"""
        a = [_line("氦气产业现状", 100.0), _line("发展趋势分析", 120.0)]
        b = [_line("氦气产业现状", 103.0), _line("发展趋势分析", 123.0)]
        r = xc.compare_lines(a, b, tol=6.0)
        self.assertEqual(r["matched"], 2)
        self.assertEqual(r["only_one"], 0)
        self.assertEqual(r["disagree"], 0)

    def test_different_text_flagged_as_disagree(self):
        a = [_line("秦胜飞等人的研究", 100.0)]
        b = [_line("奏胜飞等人的研究", 100.0)]
        r = xc.compare_lines(a, b, tol=6.0, sim_min=0.99)
        self.assertEqual(r["disagree"], 1)
        self.assertEqual(r["items"][0]["kind"], "disagree")

    def test_only_one_side_detected(self):
        a = [_line("只有这边读到", 100.0)]
        r = xc.compare_lines(a, [], tol=6.0)
        self.assertEqual(r["only_one"], 1)
        self.assertEqual(r["items"][0]["side"], "a")

    def test_split_segmentation_is_tolerated(self):
        """
        同一段文字被一个引擎切成两行、另一个引擎切成一行：
        共享聚类后应落在同一单元，不该误报为分歧。
        """
        a = [_line("氦气产业现状及", 100.0), _line("未来发展方向", 112.0)]
        b = [_line("氦气产业现状及未来发展方向", 100.0, 122.0)]
        r = xc.compare_lines(a, b, tol=12.0)
        self.assertEqual(r["disagree"], 0)
        self.assertEqual(r["only_one"], 0)
        self.assertGreaterEqual(r["matched"], 1)

    def test_returns_tol(self):
        r = xc.compare_lines([_line("x", 0)], [_line("x", 0)])
        self.assertIn("tol", r)

    def test_empty_both(self):
        r = xc.compare_lines([], [])
        self.assertEqual((r["matched"], r["disagree"], r["only_one"]), (0, 0, 0))


class TestNorm(unittest.TestCase):
    def test_whitespace_ignored(self):
        self.assertEqual(xc._norm("氦 气\n产业"), "氦气产业")


if __name__ == "__main__":
    unittest.main()
