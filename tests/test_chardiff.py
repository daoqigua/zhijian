# -*- coding: utf-8 -*-
"""char_diff.py 单测（致命错误判据 #4：错字检测）

锁定的三类回归：
  1. autojunk 必须 False —— 否则中文长文本会虚报错字
  2. docx 抽取必须含表格文字 —— 否则整表被误判为丢失
  3. **错字 ≠ 结构差异** —— 块搬移、长替换、增删都不得计入错字率
     （第一版在 CNKI 期刊上把「表格搬到别处」报成 28% 错字率，全为误报）
"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import char_diff as cd  # noqa: E402


def _tmp_docx(paragraphs=(), table=None, path=None):
    """建一个临时 docx。table 是单张二维表（行 → 单元格文本）。"""
    import docx
    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    if table:
        tb = d.add_table(rows=len(table), cols=max(len(r) for r in table))
        for ri, row in enumerate(table):
            for ci, val in enumerate(row):
                tb.cell(ri, ci).text = str(val)
    path = path or os.path.join(tempfile.mkdtemp(), "t.docx")
    d.save(path)
    return path


class TestNormalize(unittest.TestCase):
    def test_strips_whitespace_and_zero_width(self):
        self.assertEqual(cd.normalize("秦 胜\n飞​"), "秦胜飞")

    def test_empty(self):
        self.assertEqual(cd.normalize(None), "")
        self.assertEqual(cd.normalize(""), "")

    def test_nfc_folds_combining_marks(self):
        """基字符+组合记号 vs 预组合字符：渲染一样，不得报成错字。"""
        decomposed = "e\u0301"      # e + COMBINING ACUTE
        precomposed = "\u00e9"      # é
        self.assertEqual(cd.normalize(decomposed), cd.normalize(precomposed))
        r = cd.char_diff(cd.normalize("Ångström " + decomposed),
                         cd.normalize("Ångström " + precomposed))
        self.assertEqual((r["typo"], r["deleted"], r["inserted"]), (0, 0, 0))

    def test_digits_are_never_folded(self):
        """数字差异必须保留：财报里数字错了最致命。"""
        r = cd.char_diff("2024年产量448.5万立方米", "2024年产量484.5万立方米")
        self.assertGreater(r["typo"], 0)


class TestCharDiffTypo(unittest.TestCase):
    def test_identical_has_zero_error(self):
        s = "氦气产业现状及发展趋势。本文分析了全球氦气资源分布。"
        r = cd.char_diff(s, s)
        self.assertEqual((r["typo"], r["deleted"], r["inserted"]), (0, 0, 0))

    def test_single_char_substitution_is_typo(self):
        """核心场景：字还在，但字错了。相似度类指标完全看不见这个。"""
        a = "秦胜飞等人的研究表明氦气资源集中。"
        b = "奏胜飞等人的研究表明氦气资源集中。"
        r = cd.char_diff(a, b, min_run=1)
        self.assertEqual(r["typo"], 1)
        self.assertEqual(r["struct_subst"], 0)
        self.assertEqual([s["from"] for s in r["samples"]], ["秦"])
        self.assertEqual(r["samples"][0]["kind"], "错字")

    def test_long_substitution_is_structural_not_typo(self):
        """整块换成别的内容 = 结构差异，不是错字。"""
        a = "一二三四五六七八九十。"
        b = "甲乙丙丁戊己庚辛壬癸。"
        r = cd.char_diff(a, b, min_run=1)
        self.assertEqual(r["typo"], 0, "长替换不得计入错字")
        self.assertEqual(r["struct_subst"], 10)

    def test_max_subst_boundary(self):
        """6 字替换（无共享字符）：max_subst=4 判结构，=9 判错字。"""
        a = "前文。研究表明氦气产业现状分析。后文。"
        b = "前文。研究表明氦气甲乙丙丁戊己。后文。"
        r4 = cd.char_diff(a, b, min_run=1, max_subst=4)
        r9 = cd.char_diff(a, b, min_run=1, max_subst=9)
        self.assertEqual(r4["typo"], 0)
        self.assertGreater(r4["struct_subst"], 0)
        self.assertGreater(r9["typo"], 0)

    def test_fragmented_structural_diff_not_counted_as_typo(self):
        """
        difflib 会把长替换切碎（「分」字成了锚点），碎片看着都 <=4 字。
        靠「至少一侧需有足够相同上下文」这条把它们挡在错字之外。
        """
        a = "前文。研究表明氦气产业现状分析。后文。"
        b = "前文。研究表明氦气资源分布统计。后文。"
        r = cd.char_diff(a, b, min_run=1, max_subst=4, min_ctx=4)
        self.assertEqual(r["typo"], 0, "碎片化的结构差异不得计入错字")
        self.assertGreater(r["struct_subst"], 0)

    def test_in_place_typo_needs_context(self):
        """真错字周围是大段相同文字，应当被判为错字（而非结构差异）。"""
        a = "研究表明氦气产业现状分析完成。"
        b = "研究表明氦气产业现状分析成桥。"
        r = cd.char_diff(a, b, min_run=1)
        self.assertGreater(r["typo"], 0)
        self.assertEqual(r["struct_subst"], 0)
        self.assertEqual(r["samples"][0]["kind"], "错字")

    def test_min_run_filters_noise(self):
        a = "秦胜飞等人的研究表明。"
        b = "奏胜飞等人的研究表明。"
        samples = cd.char_diff(a, b, min_run=2)["samples"]
        self.assertEqual(samples, [], "min_run=2 应滤掉单字替换")

    def test_deletion_is_structural(self):
        a = "氦气资源分布与产业现状分析。"
        b = "氦气资源分布分析。"
        r = cd.char_diff(a, b, min_run=1)
        self.assertEqual(r["typo"], 0)
        self.assertEqual(r["deleted"], 5)   # 与产业现状

    def test_insertion_is_structural(self):
        a = "氦气资源分布分析。"
        b = "氦气资源分布与产业现状分析。"
        r = cd.char_diff(a, b, min_run=1)
        self.assertEqual(r["typo"], 0)
        self.assertEqual(r["inserted"], 5)

    def test_whitespace_differences_ignored(self):
        """PDF 换行位置与 Word 不同是常态，不能算错字。"""
        a = cd.normalize("氦气产业现状\n及发展趋势。")
        b = cd.normalize("氦气产业现状及发展\n趋势。")
        r = cd.char_diff(a, b)
        self.assertEqual((r["typo"], r["deleted"], r["inserted"]), (0, 0, 0))


class TestMovedBlocks(unittest.TestCase):
    """CNKI 实战教训：表格搬到别处 ≠ 错字。"""

    def test_reordered_blocks_match_exactly(self):
        a = "第一节资源分布。第二节产业现状。第三节发展趋势。"
        b = "第三节发展趋势。第一节资源分布。第二节产业现状。"
        r = cd.char_diff(a, b)
        self.assertEqual(r["exact_blocks"], 3)
        self.assertEqual(r["typo"], 0)
        self.assertEqual(r["deleted"], 0)
        self.assertEqual(r["inserted"], 0)

    def test_moved_table_content_not_reported_as_typo(self):
        """一张大表整体搬位，一字不差 → 命中精确匹配，不计任何错字。"""
        table = "年份自产量消耗量对外依存度201525.01614.0098.46201628.01802.0098.45"
        a = f"前文描述。{table}。后续分析。"
        b = f"{table}。前文描述。后续分析。"
        r = cd.char_diff(a, b)
        self.assertEqual(r["exact_blocks"], 3)
        self.assertEqual(r["typo"], 0)
        self.assertEqual(r["deleted"], 0)
        self.assertEqual(r["inserted"], 0)

    def test_moved_block_with_one_typo_still_caught(self):
        """搬位 + 错字：并列的干净块先被精确匹配掉，剩下带错字的块仍要暴露。"""
        a = "甲段内容。氦气产业现状分析完成。"
        b = "氦气产业现状分桥。甲段内容。"
        r = cd.char_diff(a, b, min_run=1)
        self.assertGreaterEqual(r["exact_blocks"], 1)   # 甲段内容。命中
        self.assertGreater(r["typo"], 0)                # 析->桥 被抓到


class TestAutojunk(unittest.TestCase):
    def test_long_text_autojunk_regression(self):
        """autojunk=True 会把高频字当 junk，导致长文本虚报。锁定必须为 False。"""
        base = "氦气是一种稀缺的战略资源广泛应用于半导体与医疗领域"
        a = base * 60          # 远超 200 字符
        r = cd.char_diff(a, a)
        self.assertEqual((r["typo"], r["deleted"], r["inserted"]), (0, 0, 0))


class TestDocxText(unittest.TestCase):
    def test_tables_included(self):
        """python-docx 的 paragraphs 不含表格文字，漏掉会整表误判为丢失。"""
        p = _tmp_docx(paragraphs=["正文一段"], table=[["年份", "产量"], ["2020", "43"]])
        t = cd.docx_text(p)
        self.assertIn("正文一段", t)
        self.assertIn("年份", t)
        self.assertIn("43", t)

    def test_nested_tables_included(self):
        import docx
        d = docx.Document()
        outer = d.add_table(rows=1, cols=1)
        inner = outer.cell(0, 0).add_table(rows=1, cols=1)
        inner.cell(0, 0).text = "嵌套单元格"
        path = os.path.join(tempfile.mkdtemp(), "n.docx")
        d.save(path)
        self.assertIn("嵌套单元格", cd.docx_text(path))


class TestDiffReport(unittest.TestCase):
    def _pair(self, a_text, b_text):
        pa = _tmp_docx(paragraphs=[a_text], path=os.path.join(tempfile.mkdtemp(), "a.docx"))
        pb = _tmp_docx(paragraphs=[b_text], path=os.path.join(tempfile.mkdtemp(), "b.docx"))
        return pa, pb

    def test_pass_when_clean(self):
        pa, pb = self._pair("氦气产业现状及发展趋势分析", "氦气产业现状及发展趋势分析")
        r = cd.diff_report(pa, pb)
        self.assertTrue(r["ok"])
        self.assertEqual(r["error_rate"], 0.0)
        self.assertTrue(r["passed"])

    def test_fail_when_typo_rate_above_threshold(self):
        pa, pb = self._pair("氦气产业现状及发展趋势", "奏气产业现状及发展趋式")
        r = cd.diff_report(pa, pb)
        self.assertFalse(r["passed"])
        self.assertGreater(r["error_rate"], r["threshold"])

    def test_structural_only_still_passes(self):
        """整块搬移但无错字 → 错字率 0，应判 PASS（结构差异不参与判定）。"""
        pa, pb = self._pair("甲段内容。乙段内容。丙段内容。",
                            "丙段内容。甲段内容。乙段内容。")
        r = cd.diff_report(pa, pb)
        self.assertEqual(r["error_rate"], 0.0)
        self.assertTrue(r["passed"])

    def test_empty_source_reports_skip(self):
        """扫描件无文本层，必须明确跳过而不是报 100% 丢失。"""
        pa = _tmp_docx(paragraphs=[""], path=os.path.join(tempfile.mkdtemp(), "e.docx"))
        pb = self._pair("x", "氦气")[1]
        r = cd.diff_report(pa, pb)
        self.assertFalse(r["ok"])
        self.assertIn("无文本层", r["reason"])

    def test_report_fields_present(self):
        pa, pb = self._pair("氦气产业现状分析", "氦气产业现状分桥")
        r = cd.diff_report(pa, pb)
        for k in ("src_chars", "dst_chars", "typo_chars", "structural_chars",
                  "exact_blocks", "total_blocks", "error_rate",
                  "structural_rate", "passed", "top_samples", "src_pdf_warnings"):
            self.assertIn(k, r)


if __name__ == "__main__":
    unittest.main()
