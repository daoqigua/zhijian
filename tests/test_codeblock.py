#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2docx-spec :: build_docx 代码框识别单元测试。

覆盖 detect_code_regions 及它的两个前提: 彩色 span 聚框 + _extend_code_ends
把框外"还没被着色"的代码行吃回来。后者是必须有的——真实报告里一页开头/
结尾那几行纯黑代码落在框外, 会被当成两端对齐的正文, 好几条语句挤成一行。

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


# ---------- fixtures ----------

def _row(text, y0, x0=95.9, colored=False, h=13.3, x1=None):
    """造一行 page_rows 形状的行。colored=True 模拟语法高亮 span。"""
    if x1 is None:
        x1 = x0 + max(len(text) * 5.0, 10.0)
    spans = [{"text": text, "bbox": (x0, y0, x1, y0 + h),
              "size": 12.0, "color": 0xFF0000 if colored else 0}]
    return {"spans": spans, "text": text, "bbox": (x0, y0, x1, y0 + h),
            "x0": x0, "x1": x1, "y0": y0, "y1": y0 + h, "size": 12.0}


class _FakePage(object):
    def __init__(self, number=0):
        self.number = number


def _covered(region, row, pad=3.0):
    bb = region["bbox"]
    return bb[1] - pad <= row["y0"] and row["y1"] <= bb[3] + pad


# ---------- _looks_like_code ----------

class TestLooksLikeCode(unittest.TestCase):
    def test_plain_assignment(self):
        self.assertTrue(build_docx._looks_like_code(_row("D = 2874", 100)))

    def test_comment_only_chinese(self):
        """纯中文注释行合法——早期用"中文标点计数"做守卫会误杀它。"""
        self.assertTrue(build_docx._looks_like_code(_row("# 第二阶段决策变量", 100)))

    def test_cjk_comment_after_assignment(self):
        self.assertTrue(build_docx._looks_like_code(
            _row("kappa = 0.5     # 应急采购上限系数", 100)))

    def test_wrapped_cjk_comment(self):
        """折行的中文注释: 中文字符占比高, 但仍带代码记号, 要认。"""
        r = _row("v = 300  # 缺口惩罚单价（元/m³，进一步调整为销售均价1.25 倍，更", 100)
        self.assertTrue(build_docx._looks_like_code(r))

    def test_prose_rejected(self):
        self.assertFalse(build_docx._looks_like_code(
            _row("假设所有标记为“建设中”的国内提氦厂均能在 2024 年底前顺利投产", 100)))

    def test_code_label_rejected(self):
        """'问题二代码'是块标签, 不能被当成代码行吞掉。"""
        self.assertFalse(build_docx._looks_like_code(_row("问题二代码", 100)))

    def test_empty_rejected(self):
        self.assertFalse(build_docx._looks_like_code(_row("", 100)))


# ---------- _grow_code_edge ----------

class TestGrowCodeEdge(unittest.TestCase):
    def _box(self, top):
        return (91.9, 200.0, 500.0, 500.0) if top else (91.9, 100.0, 500.0, 400.0)

    def test_grows_up_over_uncolored_code(self):
        # outward 由近及远: 180 贴着框顶 200, 165 再往上
        outward = [_row("D = 1", 180), _row("import os", 165)]
        out = build_docx._grow_code_edge(outward, 95.9, self._box(True), True)
        self.assertEqual(out[1], 163.0)

    def test_stops_at_label_row(self):
        """"问题N代码"是块标签, 即使下一行就是代码也不并进去。"""
        outward = [_row("问题二代码", 180), _row("D = 1", 165)]
        out = build_docx._grow_code_edge(outward, 95.9, self._box(True), True)
        self.assertEqual(out[1], 200.0)          # 没扩

    def test_stops_on_gap(self):
        outward = [_row("D = 1", 100)]           # 距框顶 87pt
        out = build_docx._grow_code_edge(outward, 95.9, self._box(True), True)
        self.assertEqual(out[1], 200.0)

    def test_stops_on_x_mismatch(self):
        """正文行左边距 90.0, 与代码块 95.9 差 5.9pt, 超出容差不能并进来。"""
        outward = [_row("D = 1", 180, x0=90.0)]
        out = build_docx._grow_code_edge(outward, 95.9, self._box(True), True)
        self.assertEqual(out[1], 200.0)

    def test_absorbs_wrapped_comment_tail(self):
        """'符合实际）' 本身没有代码记号, 但下一行又是代码 → 当折行尾巴吞掉。"""
        outward = [_row("符合实际）", 380), _row("kappa = 0.5", 400)]
        out = build_docx._grow_code_edge(outward, 95.9, self._box(False), False)
        self.assertAlmostEqual(out[3], 415.3, places=1)

    def test_does_not_absorb_prose_before_code(self):
        """散文行即使下一行是代码也不吞——以句号收尾说明是完整句子。"""
        outward = [_row("以上代码完成了求解。", 380), _row("kappa = 0.5", 400)]
        out = build_docx._grow_code_edge(outward, 95.9, self._box(False), False)
        self.assertEqual(out[3], 400.0)

    def test_bottom_does_not_swallow_above(self):
        out = build_docx._grow_code_edge([], 95.9, self._box(False), False)
        self.assertEqual(out[3], 400.0)


# ---------- detect_code_regions 端到端 ----------

class TestDetectCodeRegions(unittest.TestCase):
    def _page_rows(self):
        rows = []
        y = 100.0
        for t in ("D = 2874  # 2027 年总需求（万m³）",
                  "P = 241   # 氦气销售均价（元/m³）"):
            rows.append(_row(t, y, colored=True))
            y += 15.6
        for _ in range(6):                       # 中间一串彩色行, 保证框高 > 60
            rows.append(_row("x_%d = %d" % (len(rows), len(rows)), y, colored=True))
            y += 15.6
        return rows, y

    def test_absorbs_uncolored_head(self):
        rows, y = self._page_rows()
        head = _row("import pulp as lp", 84.4)
        tail = _row("y_max =", y)
        regs = build_docx.detect_code_regions(_FakePage(22), [head] + rows + [tail])
        self.assertEqual(len(regs), 1)
        self.assertTrue(_covered(regs[0], head))
        self.assertTrue(_covered(regs[0], tail))

    def test_keeps_label_as_boundary(self):
        rows, y = self._page_rows()
        label = _row("问题二代码", y + 4.0)
        regs = build_docx.detect_code_regions(_FakePage(22), rows + [label])
        self.assertEqual(len(regs), 1)
        self.assertFalse(_covered(regs[0], label))

    def test_prose_page_yields_no_region(self):
        """正文页不该凭空长出代码框。"""
        rows = [_row("氦气需求持续增长，我国资源匮乏，进口依存度高达 97%，来源集中", 100.0),
                _row("随着高科技与工业领域快速发展，供应链风险加剧，亟需优化模型", 115.6),
                _row("在此基础上，本文建立了多周期随机规划模型并给出求解结果", 131.2)]
        self.assertEqual(build_docx.detect_code_regions(_FakePage(0), rows), [])

    def test_empty_page(self):
        self.assertEqual(build_docx.detect_code_regions(_FakePage(0), []), [])


if __name__ == "__main__":
    unittest.main()
