# -*- coding: utf-8 -*-
"""ocr_scan.py 单测（扫描件 OCR 路线）

只测**纯逻辑**部分（行拼接、段落重组、引擎探测），不依赖真扫描件与 OCR 引擎：
  1. 中文行拼接不能插空格；拉丁文行拼接必须插空格；行尾连字符要吃掉
  2. 段落重组：缩进起新段 / 上一行没撑满即段末 / 大行距断段
     —— 这三条沿用 build_docx 的经验，但必须收窄到局部，不能用全页 min/max
     （全局极值必吃页眉页脚污染，是本项目反复踩过的坑）
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ocr_scan as os_  # noqa: E402


def _line(text, x0, y0, x1, y1):
    return {"text": text, "x0": x0, "y0": y0, "x1": x1, "y1": y1, "words": []}


class TestJoinLines(unittest.TestCase):
    def test_cjk_joined_without_space(self):
        self.assertEqual(os_._join_lines("氦气产业", "现状分析"), "氦气产业现状分析")

    def test_latin_joined_with_space(self):
        self.assertEqual(os_._join_lines("the quick", "brown fox"),
                         "the quick brown fox")

    def test_latin_hyphenation_removed(self):
        """英文行尾连字符是断词标记，拼接时要吃掉，否则出现 exam-ple。"""
        self.assertEqual(os_._join_lines("exam-", "ple"), "example")

    def test_cjk_then_latin_no_space(self):
        self.assertEqual(os_._join_lines("共", "43个"), "共43个")

    def test_empty_sides(self):
        self.assertEqual(os_._join_lines("", "x"), "x")
        self.assertEqual(os_._join_lines("x", ""), "x")
        self.assertEqual(os_._join_lines("", ""), "")


class TestCleanLineText(unittest.TestCase):
    """
    Windows 系统 OCR 会在每个汉字之间插空格，实测产出
    「应 用 科 学 学 院」——不处理的话整篇 Word 每字一个空格，基本不可用。
    """

    def test_removes_spaces_between_cjk(self):
        self.assertEqual(os_.clean_line_text("应 用 科 学 学 院"), "应用科学学院")

    def test_removes_spaces_around_cjk_punctuation(self):
        self.assertEqual(os_.clean_line_text("成 员 ： 王 林 鑫 、 张 家"),
                         "成员：王林鑫、张家")

    def test_keeps_space_between_latin_words(self):
        """英文单词之间的空格是必需的，绝不能删。"""
        self.assertEqual(os_.clean_line_text("the quick brown fox"),
                         "the quick brown fox")

    def test_keeps_space_between_digits(self):
        """
        数字之间的空格不能删：程序分不清「2015 2016」(两个数)
        与「2 0 1 5」(一个数)，贸然合并会把财报数据搞错。
        """
        self.assertEqual(os_.clean_line_text("2015 2016"), "2015 2016")

    def test_cjk_digit_boundary_is_left_alone(self):
        """
        CJK↔数字 的空格**故意不处理**。

        原文「实验1 顺序表」里 1 后面本来就有空格；程序无法区分
        「第 34 卷」（空格无意义）与「实验1 顺序表」（空格有意义），
        所以不去猜。只删 CJK↔CJK 这个无争议且主要的缺陷——
        残留一两个空格是局部问题，而每个汉字都被隔开是整篇不可用。
        """
        self.assertEqual(os_.clean_line_text("实 验 1 顺 序 表"),
                         "实验 1 顺序表")

    def test_idempotent_on_clean_text(self):
        s = "应用科学学院实践环节报告书"
        self.assertEqual(os_.clean_line_text(s), s)

    def test_empty(self):
        self.assertEqual(os_.clean_line_text(""), "")
        self.assertEqual(os_.clean_line_text(None), "")


class TestMode(unittest.TestCase):
    def test_mode_uses_most_common_bucket(self):
        # 多数在 100 附近，一个离群值 300 不应改变结果
        self.assertEqual(os_._mode([100, 100, 101, 100, 300], 2.0), 100)

    def test_mode_empty(self):
        self.assertEqual(os_._mode([], 2.0), 0.0)


class TestLinesToParagraphs(unittest.TestCase):
    """合成行数据（单位：px，h≈10 → char_w≈5）。right_mode=400, left_mode=100。"""

    def test_empty(self):
        self.assertEqual(os_.lines_to_paragraphs([]), [])

    def test_single_line(self):
        self.assertEqual(os_.lines_to_paragraphs([_line("独占一行", 100, 0, 400, 10)]),
                         ["独占一行"])

    def test_continuous_lines_merge_into_one_paragraph(self):
        ls = [_line("第一行内容撑满整行", 100, 0, 400, 10),
              _line("第二行继续写下去", 100, 12, 400, 22)]
        self.assertEqual(os_.lines_to_paragraphs(ls),
                         ["第一行内容撑满整行第二行继续写下去"])

    def test_indent_starts_new_paragraph(self):
        ls = [_line("上一行撑满了右缘", 100, 0, 400, 10),
              _line("缩进两格是新段", 120, 12, 400, 22)]
        self.assertEqual(os_.lines_to_paragraphs(ls),
                         ["上一行撑满了右缘", "缩进两格是新段"])

    def test_short_previous_line_ends_paragraph(self):
        """上一行没撑到右缘 = 段末（两端对齐正文的段中行必满宽）。"""
        ls = [_line("这一行很短", 100, 0, 200, 10),
              _line("这是新的一段开始了", 100, 12, 400, 22)]
        self.assertEqual(os_.lines_to_paragraphs(ls),
                         ["这一行很短", "这是新的一段开始了"])

    def test_large_vertical_gap_breaks_paragraph(self):
        """行距 > 1.7×行高 → 断段（跨标题、跨段间距）。"""
        ls = [_line("上面一段的内容", 100, 0, 400, 10),
              _line("下面隔了很远的内容", 100, 40, 400, 50)]
        self.assertEqual(os_.lines_to_paragraphs(ls),
                         ["上面一段的内容", "下面隔了很远的内容"])

    def test_page_header_does_not_shift_baseline(self):
        """
        回归：页眉/页脚这类短行不得污染缩进基线。
        这里第 1 行是页眉（左移且很短），其后正文三行必须并成一段。
        """
        ls = [_line("页眉", 40, 0, 90, 10),
              _line("正文第一行写满了右边缘", 100, 30, 400, 40),
              _line("正文第二行接着写", 100, 42, 400, 52),
              _line("正文第三行结束", 100, 54, 400, 64)]
        paras = os_.lines_to_paragraphs(ls)
        self.assertIn("正文第一行写满了右边缘正文第二行接着写正文第三行结束", paras)


class TestOcrAvailable(unittest.TestCase):
    def test_returns_tuple(self):
        ok, why = os_.ocr_available()
        self.assertIsInstance(ok, bool)
        self.assertIsInstance(why, str)
        if not ok:
            self.assertTrue(why, "不可用时必须给出原因，不能是空串")


if __name__ == "__main__":
    unittest.main()
