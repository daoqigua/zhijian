#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2word 一键入口单元测试。

用合成 PDF 验证体检(扫描件拒绝/加密拒绝/正常通过)、路线映射、输出保护。
运行:
  <venv>/python.exe -m unittest tests.test_entry -v
"""
import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
sys.path.insert(0, SCRIPTS)

import fitz  # noqa: E402

import pdf2word  # noqa: E402

LINE = "这是一段测试正文内容一二三四五"      # 15 字


def _text_pdf(path, pages=2, lines=30):
    """文字层正常的 PDF: 每页逐行写入 lines 行 × 30 字 = 900 字/页。"""
    doc = fitz.open()
    for _ in range(pages):
        pg = doc.new_page()
        for k in range(lines):
            pg.insert_text((60, 60 + k * 24), LINE * 2,
                           fontname="china-s", fontsize=10.5)
    doc.save(path)
    doc.close()
    return path


def _image_pdf(path):
    """无文字层的扫描件形态: 整页一张图。"""
    doc = fitz.open()
    pix = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 200, 100))
    pix.clear_with(90)
    for _ in range(2):
        pg = doc.new_page()
        pg.insert_image(pg.rect, pixmap=pix)
    doc.save(path)
    doc.close()
    return path


def _encrypted_pdf(path):
    doc = fitz.open()
    doc.new_page().insert_text((72, 100), "secret", fontsize=12)
    doc.save(path, encryption=fitz.PDF_ENCRYPT_AES_256,
             owner_pw="o", user_pw="u")
    doc.close()
    return path


class TestPreflight(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="p2w_")

    def test_text_pdf_passes(self):
        p = _text_pdf(os.path.join(self.dir, "ok.pdf"))
        r = pdf2word.preflight(p)
        self.assertTrue(r["ok"], r)
        self.assertIsNone(r["refuse"])
        self.assertGreaterEqual(r["chars_per_page"], pdf2word.THIN_CHARS)

    def test_image_pdf_routes_to_ocr_or_refuses(self):
        """
        扫描件的行为在 v4.8 变了：以前一律拒绝，现在**有系统 OCR 就走 OCR 路线**，
        只有本机没有可用 OCR 引擎时才拒绝（并给出安装指引）。
        两种结果都合法，取决于运行环境；但拒绝时必须说清是缺 OCR。
        """
        p = _image_pdf(os.path.join(self.dir, "scan.pdf"))
        r = pdf2word.preflight(p)
        try:
            import ocr_scan
            has_ocr = ocr_scan.ocr_available()[0]
        except Exception:
            has_ocr = False

        if has_ocr:
            self.assertTrue(r["ok"], r)
            self.assertTrue(r.get("scanned"), "应标记为扫描件以走 OCR 路线")
            self.assertTrue(any("扫描件" in w for w in r["warns"]), r["warns"])
        else:
            self.assertFalse(r["ok"])
            self.assertIn("OCR", r["refuse"])

    def test_encrypted_pdf_refused(self):
        p = _encrypted_pdf(os.path.join(self.dir, "enc.pdf"))
        r = pdf2word.preflight(p)
        self.assertFalse(r["ok"])
        self.assertIn("加密", r["refuse"])

    def test_missing_file_refused(self):
        r = pdf2word.preflight(os.path.join(self.dir, "none.pdf"))
        self.assertFalse(r["ok"])

    def test_thin_layer_warns_not_refuses(self):
        # 3 行 × 30 字 = 90 字/页: 在 60 拒绝线之上、300 警告线之下
        p = _text_pdf(os.path.join(self.dir, "thin.pdf"), lines=3)
        r = pdf2word.preflight(p)
        self.assertGreaterEqual(r["chars_per_page"], pdf2word.REFUSE_CHARS)
        self.assertTrue(r["ok"], r)
        self.assertTrue(any("偏薄" in w for w in r["warns"]), r["warns"])


class TestRouteMapping(unittest.TestCase):
    def test_resume_poster_goes_convert(self):
        self.assertEqual(pdf2word.route_of("resume-poster"), "convert")

    def test_paper_scenarios_go_build(self):
        for sc in ("text-math", "two-column", "latex-paper", "plain-report",
                   "path-math", "cnki-journal"):
            self.assertEqual(pdf2word.route_of(sc), "build", sc)


class TestLayoutGate(unittest.TestCase):
    """版面优先实测门(2026-10-03): 阈值在 12 份测试集 convert 产物上量出,
    真好与真丢内容被 (相似度≥0.90 且 页数比∈[0.8,1.35]) 完全分开。"""

    def test_eligible_scenarios_exclude_math(self):
        # path-math 绝不试保版式: pdf2docx 会把路径字形公式整个丢掉。
        # text-math 2026-10-07 解禁: 公式在文本层时 pdf2docx 接得住
        # (实测论文(1) sim 0.995/26 表/19 页), 由版面实测门定去留, 失败自动回落。
        self.assertNotIn("path-math", pdf2word.LAYOUT_ELIGIBLE)
        self.assertIn("text-math", pdf2word.LAYOUT_ELIGIBLE)
        self.assertIn("cnki-journal", pdf2word.LAYOUT_ELIGIBLE)
        self.assertIn("plain-report", pdf2word.LAYOUT_ELIGIBLE)

    def _gate_with(self, sim, pages, src_pages=12):
        orig_sim = pdf2word.verify.text_similarity
        orig_doc = pdf2word.verify._docx_text
        orig_pdf = pdf2word.verify._pdf_text
        orig_wp = pdf2word._docx_pages_word
        pdf2word.verify.text_similarity = lambda a, b: sim
        pdf2word.verify._docx_text = lambda p: "x"
        pdf2word.verify._pdf_text = lambda p: "y"
        pdf2word._docx_pages_word = (lambda p: pages) if pages is not None \
            else (lambda p: None)
        try:
            return pdf2word._layout_gate("a.pdf", "b.docx", src_pages)
        finally:
            pdf2word.verify.text_similarity = orig_sim
            pdf2word.verify._docx_text = orig_doc
            pdf2word.verify._pdf_text = orig_pdf
            pdf2word._docx_pages_word = orig_wp

    def test_keep_cnki_like(self):
        keep, info = self._gate_with(0.999, 12)
        self.assertTrue(keep)
        self.assertEqual(info["ratio"], 1.0)

    def test_fallback_content_lost(self):
        # ResNet 实测: 相似 0.615/页比 0.67, 必须拦下回落 build
        keep, _ = self._gate_with(0.615, 8)
        self.assertFalse(keep)

    def test_fallback_page_ratio_only(self):
        # 考研数学实测: 相似 0.985 但页比 0.64 —— 相似度单独不够,
        # 页数比是丢内容的第二道闸
        keep, info = self._gate_with(0.985, 21, src_pages=33)
        self.assertFalse(keep)
        self.assertLess(info["ratio"], 0.8)

    def test_no_word_pages_uses_stricter_sim(self):
        keep, _ = self._gate_with(0.91, None)      # 低于 0.93 替代阈值
        self.assertFalse(keep)
        keep2, _ = self._gate_with(0.95, None)
        self.assertTrue(keep2)


class TestUniqueOut(unittest.TestCase):
    def test_keeps_path_when_absent(self):
        p = os.path.join(tempfile.mkdtemp(prefix="p2w_"), "new.docx")
        self.assertEqual(pdf2word._unique_out(p), p)

    def test_timestamps_when_exists(self):
        d = tempfile.mkdtemp(prefix="p2w_")
        p = os.path.join(d, "exist.docx")
        open(p, "w").close()
        q = pdf2word._unique_out(p)
        self.assertNotEqual(q, p)
        self.assertTrue(q.startswith(p[:-5]))
        self.assertTrue(q.endswith(".docx"))


class TestReportFormat(unittest.TestCase):
    def test_refuse_report(self):
        r = {"pdf": r"D:\x\扫描件.pdf", "refuse": "没有有效文字层", "warns": []}
        txt = pdf2word._fmt_report(r)
        self.assertIn("✘", txt)
        self.assertIn("没有有效文字层", txt)

    def test_success_report_has_key_lines(self):
        r = {"pdf": r"D:\x\论文.pdf", "ok": True, "refuse": None, "warns": [],
             "route": "build", "scenario": "text-math", "secs": 3.2,
             "out": r"D:\x\论文.docx", "similarity": 0.981,
             "audit": {"paras": 10, "headings": 2, "tables": 1, "images": 3,
                       "omath": 0, "latex_leaks": 0, "trH_exact": 0,
                       "anchors": 0},
             "hint": ["若文档含目录, 在 Word 中全选(Ctrl+A)后按 F9 更新页码。"]}
        txt = pdf2word._fmt_report(r)
        self.assertIn("✔", txt)
        self.assertIn("内容完整率 ≈ 98.1%", txt)
        self.assertIn("F9", txt)
        self.assertIn("Word 打开稳定", txt)

    def test_hard_metric_failure_flagged(self):
        r = {"pdf": "x.pdf", "ok": True, "refuse": None, "warns": [],
             "route": "build", "scenario": "plain-report", "secs": 1,
             "out": "x.docx", "similarity": 0.9,
             "audit": {"paras": 5, "headings": 0, "tables": 0, "images": 0,
                       "omath": 0, "latex_leaks": 3, "trH_exact": 1,
                       "anchors": 0},
             "hint": []}
        self.assertIn("有隐患", pdf2word._fmt_report(r))


if __name__ == "__main__":
    unittest.main()
