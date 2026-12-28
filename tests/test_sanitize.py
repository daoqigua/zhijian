# -*- coding: utf-8 -*-
"""sanitize_p2t 单元测试(pix2tex 输出净化器)。"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import math_pipeline  # noqa: E402


class TestSanitizeP2T(unittest.TestCase):

    def test_negative_space_chain_removed(self):
        """\\!\\! 负空格链(积分对位) → 清除。"""
        self.assertEqual(
            math_pipeline.sanitize_p2t(
                r"\int_{0}^{f(x)} \!\!\!\! F(t) dt"),
            r"\int_{0}^{f(x)}  F(t) dt")

    def test_object_object_rejected(self):
        """pix2tex 的 sqrt 缺陷([object Object]) → 拒绝。"""
        self.assertIsNone(
            math_pipeline.sanitize_p2t(r"\sqrt[[object Object]]{(x-x_{0})}"))

    def test_cjk_rejected(self):
        """CJK 幻觉 → 拒绝。"""
        self.assertIsNone(math_pipeline.sanitize_p2t(r"当 x \to 0"))

    def test_unbalanced_braces_rejected(self):
        """花括号不平衡 → 拒绝。"""
        self.assertIsNone(math_pipeline.sanitize_p2t(r"\frac{1}{2"))

    def test_unbalanced_brackets_rejected(self):
        """方括号不平衡 → 拒绝。"""
        self.assertIsNone(math_pipeline.sanitize_p2t(r"x [1 + 2"))

    def test_clean_passthrough(self):
        """干净公式原样通过。"""
        self.assertEqual(
            math_pipeline.sanitize_p2t(r"x \sim \sin x"),
            r"x \sim \sin x")

    def test_empty_rejected(self):
        self.assertIsNone(math_pipeline.sanitize_p2t(""))
        self.assertIsNone(math_pipeline.sanitize_p2t("   "))


if __name__ == "__main__":
    unittest.main()
