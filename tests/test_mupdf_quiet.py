# -*- coding: utf-8 -*-
"""_mupdf_quiet 单测。

这个模块的意义只有一个：**别让 MuPDF 的告警漏到 stdout**。
MuPDF 遇到损坏 PDF 会往 stdout 打印（不是 stderr），会污染 `--json`，
而最坏的情况是静默的——消费方以为"没输出"，其实是"多了一行"。
"""

import io
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import _mupdf_quiet as mq  # noqa: E402


class TestApiShape(unittest.TestCase):
    def test_available(self):
        self.assertIsInstance(mq.available(), bool)

    def test_quiet_is_idempotent_and_never_raises(self):
        for _ in range(3):
            self.assertIsInstance(mq.quiet(), bool)

    def test_drain_returns_str_and_clears(self):
        w1 = mq.drain_warnings()
        self.assertIsInstance(w1, str)
        w2 = mq.drain_warnings()
        self.assertIsInstance(w2, str)
        self.assertEqual(w2, "", "第二次取回应为空（取回即清空）")

    def test_quiet_emits_nothing(self):
        """quiet() 自身绝不能往 stdout 写东西——否则就是本末倒置。"""
        buf = io.StringIO()
        with redirect_stdout(buf):
            mq.quiet()
            mq.drain_warnings()
        self.assertEqual(buf.getvalue(), "")


class TestSuppressionEffective(unittest.TestCase):
    """用真实 PDF 验证：打开文档过程中 stdout 必须保持干净。"""

    def _find_pdf(self):
        root = os.environ.get(
            "PDF2WORD_TEST_PDFS",
            os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "test_pdfs")),
        )
        if not os.path.isdir(root):
            return None
        for dirpath, _dirs, files in os.walk(root):
            if os.sep + "_out" in dirpath:
                continue
            for f in files:
                if f.lower().endswith(".pdf"):
                    return os.path.join(dirpath, f)
        return None

    def test_no_mupdf_noise_on_stdout(self):
        pdf = self._find_pdf()
        if pdf is None:
            self.skipTest("本机无测试 PDF（测试集不入库，属预期）")
        if not mq.available():
            self.skipTest("未安装 PyMuPDF")

        import pymupdf
        mq.quiet()                      # 确保已静默（import 时已生效，这里显式一次）
        buf = io.StringIO()
        with redirect_stdout(buf):
            d = pymupdf.open(pdf)
            try:
                for page in d:
                    page.get_text()
            finally:
                d.close()
        out = buf.getvalue()
        self.assertNotIn("MuPDF error", out, f"stdout 被 MuPDF 告警污染: {out[:200]!r}")
        self.assertNotIn("MuPDF warning", out)
        self.assertEqual(out, "", "打开并抽取文本期间 stdout 应为空")


if __name__ == "__main__":
    unittest.main()
