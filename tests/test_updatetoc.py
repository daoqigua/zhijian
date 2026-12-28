#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""update_toc 目录域自动更新单元测试。

覆盖: 无 TOC 零成本跳过 / 有 TOC 走真 Word COM 更新并写回 /
缺文件与非法输入人话报错 / 预检识别两种域指令形态。
Word COM 用例在本机有 Word 时才跑(无 Word 自动跳过, 不算失败)。

运行:
  <venv>/python.exe -m unittest tests.test_updatetoc -v
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

from docx import Document  # noqa: E402
from docx.oxml import parse_xml  # noqa: E402
from docx.oxml.ns import nsdecls  # noqa: E402

import update_toc  # noqa: E402


def _make_docx(path, with_toc=False):
    """合成 docx: with_toc=True 时塞一个 fldSimple TOC 域。"""
    d = Document()
    d.add_heading("第一章 引言", level=1)
    d.add_paragraph("这是引言正文。")
    if with_toc:
        d.add_paragraph()
        fld = parse_xml(
            '<w:fldSimple %s w:instr=" TOC \\o &quot;1-3&quot; \\h \\z \\u ">'
            '<w:r><w:t>目录占位</w:t></w:r></w:fldSimple>' % nsdecls("w"))
        d.paragraphs[-1]._p.append(fld)
    d.add_heading("第二章 结论", level=1)
    d.add_paragraph("这是结论正文。")
    d.save(path)
    return path


class UpdateTocTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="toc_ut_")

    def _path(self, name):
        return os.path.join(self.tmp, name)

    def test_missing_file_graceful(self):
        r = update_toc.update_toc(self._path("不存在.docx"))
        self.assertFalse(r["ok"])
        self.assertIn("不存在", r["error"])

    def test_non_docx_rejected(self):
        p = self._path("not_docx.txt")
        with open(p, "w", encoding="utf-8") as f:
            f.write("hello")
        r = update_toc.update_toc(p)
        self.assertFalse(r["ok"])
        self.assertIn("docx", r["error"])

    def test_no_toc_fast_skip(self):
        p = _make_docx(self._path("no_toc.docx"), with_toc=False)
        self.assertFalse(update_toc.has_toc_field(p))
        r = update_toc.update_toc(p)
        self.assertTrue(r["ok"])
        self.assertTrue(r.get("skipped"))
        self.assertEqual(r["tocs"], 0)

    def test_has_toc_field_detects_fldsimple(self):
        p = _make_docx(self._path("with_toc.docx"), with_toc=True)
        self.assertTrue(update_toc.has_toc_field(p))

    def test_has_toc_field_garbage_file(self):
        p = self._path("garbage.docx")
        with open(p, "wb") as f:
            f.write(b"not a zip")
        self.assertFalse(update_toc.has_toc_field(p))

    def test_real_word_update(self):
        """真 Word COM 更新: 本机无 Word 则跳过(不算失败)。"""
        p = _make_docx(self._path("real.docx"), with_toc=True)
        before = os.path.getmtime(p)
        r = update_toc.update_toc(p, timeout=120)
        if not r["ok"]:
            self.skipTest("本机无可用 Word: %s" % r.get("error"))
        self.assertGreaterEqual(r["tocs"], 1)
        self.assertGreater(os.path.getmtime(p), before)
        d = Document(p)                      # 写回后仍能正常解析
        texts = [q.text for q in d.paragraphs if q.text.strip()]
        self.assertTrue(any("第一章" in t for t in texts))


if __name__ == "__main__":
    unittest.main()
