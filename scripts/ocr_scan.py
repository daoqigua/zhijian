#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ocr_scan.py — 扫描件（无文本层 PDF）→ Word

为什么必须补这一块
------------------
classify.py 遇到无文本层的 PDF 会 STOP 并提示「先 OCR」，但本技能此前**不内置
OCR 引擎**。而日常办公里扫描件占比最高：盖章合同、发票回单、档案、证件复印件。
这是「给所有人用」的硬门槛——不解决它，办公场景集里 B 类 12 份全部落空。

两种输出模式
------------
  text    （默认）OCR 纯文字重建：按行/段重组为标准排版。**可编辑**，适合要改内容。
  overlay 图片衬底 + 文字层：整页原图作为背景（衬于文字下方），OCR 文字用
          `w:framePr` 逐行绝对定位覆盖其上。**版式 100% 与原件一致**且可搜索可复制，
          适合盖章合同 / 红头文件这类「版式不能变、但要能检索」的场景。

OCR 引擎
--------
默认使用 Windows 系统自带的 **Windows.Media.Ocr**（经 winrt 调用）：
零下载、离线、支持简体中文。需要以下包（见 requirements-ocr.txt）：
    winrt-runtime winrt-Windows.Media.Ocr winrt-Windows.Graphics.Imaging
    winrt-Windows.Storage winrt-Windows.Storage.Streams
    winrt-Windows.Foundation winrt-Windows.Foundation.Collections
    winrt-Windows.Globalization
若系统未安装对应语言包，`--lang` 指定的引擎会创建失败并给出人话错误。

责任边界（必须写进产物）
------------------------
OCR 结果**不是**原件，印章/签名以图片形式保留，不具法律效力。overlay 模式下
图片是权威视觉层，文字层仅供检索；text 模式下一律以原扫描件为准。

用法
----
  python ocr_scan.py --pdf 扫描件.pdf --out out.docx
  python ocr_scan.py --pdf 合同.pdf --out 合同.docx --mode overlay
  python ocr_scan.py --pdf x.pdf --out x.docx --dpi 300 --lang zh-Hans-CN
  python ocr_scan.py --pdf x.pdf --dump-ocr ocr.json      # 只出 OCR 结果，便于验收
"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import re
import sys
import tempfile

import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout

DEFAULT_DPI = 200
DEFAULT_LANG = "zh-Hans-CN"

# 中日韩统一表意文字：用于决定行拼接时要不要加空格
_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef]")

# 两个 CJK 字符之间的空格（含中文标点）：必须删掉。
# 实测 Windows 系统 OCR 会在**每个汉字之间插空格**：
#   「应 用 科 学 学 院 实 践 环 节 报 告 书」
# 若不处理，整篇 Word 每个字都被空格隔开，文档基本不可用。
# 只删 CJK 与 CJK 之间的空格——数字之间不动（「2015 2016」是两个数，
# 「2 0 1 5」是一个数，程序无法区分，贸然合并会把财报数据搞错）。
_SPACE_IN_CJK = re.compile(
    r"(?<=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef])"
    r"[ \t]+"
    r"(?=[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3000-\u303f\uff00-\uffef])")


def clean_line_text(t: str) -> str:
    """清掉 CJK 字符之间被 OCR 插入的空格（幂等，对干净文本无副作用）。"""
    return _SPACE_IN_CJK.sub("", t or "").strip()


# ============================================================ OCR 引擎
#
# 两个引擎，接口统一为 engine.recognize(png_path) -> [行 dict]：
#
#   winrt    Windows 系统自带（Windows.Media.Ocr）。零下载、离线、Windows-only。
#            中文召回约 96.5%（实测，见 SKILL.md「扫描件 OCR」节）。默认引擎。
#   rapidocr RapidAI/RapidOCR，Apache-2.0。ONNX Runtime 跑 PaddleOCR 的中文模型，
#            **不需要 torch/paddle**，模型小、离线、跨平台。作为可选增强。
#
# 选哪个不靠感觉：用 `bench_ocr.py` 在同一批样本、同一套指标（中文召回 /
# 内容召回 / 内容准确）上对拍，再定默认值。

def _winrt_available() -> tuple:
    try:
        from winrt.windows.media.ocr import OcrEngine
    except ImportError:
        return False, ("未安装 WinRT OCR 依赖。安装方式：\n"
                       "  python -m pip install -r requirements-ocr.txt")
    try:
        langs = [l.language_tag for l in OcrEngine.available_recognizer_languages]
    except Exception as e:
        return False, f"无法枚举系统 OCR 语言包：{type(e).__name__}: {e}"
    if not langs:
        return False, ("系统未安装任何 OCR 语言包。请在「设置 → 时间和语言 → 语言」"
                       "中为所需语言添加「可选功能 → 光学字符识别」。")
    return True, "可用语言：" + ", ".join(langs)


def _rapid_available() -> tuple:
    try:
        import rapidocr  # noqa: F401
    except ImportError:
        return False, ("未安装 RapidOCR。安装方式：\n"
                       "  python -m pip install rapidocr onnxruntime\n"
                       "（首次识别会自动下载模型，约数十 MB，之后完全离线）")
    try:
        import onnxruntime  # noqa: F401
    except ImportError:
        return False, "RapidOCR 需要 onnxruntime：python -m pip install onnxruntime"
    return True, "RapidOCR 可用（ONNX Runtime 后端，模型首次使用时下载）"


_ENGINE_PROBE = {"winrt": _winrt_available, "rapidocr": _rapid_available}


def ocr_available(engine: str = "auto") -> tuple:
    """
    返回 (是否可用, 说明)。不抛异常，供体检前置调用。
    engine: auto(任一可用即可) / winrt / rapidocr
    """
    if engine in _ENGINE_PROBE:
        return _ENGINE_PROBE[engine]()
    reasons = []
    for name in ("winrt", "rapidocr"):
        ok, why = _ENGINE_PROBE[name]()
        if ok:
            return True, f"{name} — {why}"
        reasons.append(f"{name}: {why}")
    return False, "；".join(reasons)


class WinRTEngine:
    """Windows 系统自带 OCR。零下载。"""

    name = "windows-media-ocr"

    def __init__(self, lang: str = DEFAULT_LANG):
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.globalization import Language

        eng = OcrEngine.try_create_from_language(Language(lang))
        if eng is None:
            avail = [l.language_tag for l in OcrEngine.available_recognizer_languages]
            raise RuntimeError(
                f"系统没有 {lang} 的 OCR 语言包。当前可用：{avail or '（无）'}\n"
                f"请在「设置 → 时间和语言 → 语言和区域」为该语言添加"
                f"「可选功能 → 光学字符识别」，或改用 --lang 指定已装语言。")
        self._eng = eng
        self.lang = lang

    async def _recognize_async(self, png_path: str):
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.storage import FileAccessMode, StorageFile

        f = await StorageFile.get_file_from_path_async(os.path.abspath(png_path))
        stream = await f.open_async(FileAccessMode.READ)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        result = await self._eng.recognize_async(bitmap)

        lines = []
        for line in result.lines:
            words = []
            for w in line.words:
                r = w.bounding_rect
                words.append({"t": w.text, "x": r.x, "y": r.y,
                              "w": r.width, "h": r.height})
            if not words:
                continue
            lines.append({
                "text": clean_line_text(line.text),
                "x0": min(w["x"] for w in words),
                "y0": min(w["y"] for w in words),
                "x1": max(w["x"] + w["w"] for w in words),
                "y1": max(w["y"] + w["h"] for w in words),
                "words": words,
                "score": 1.0,   # 系统 OCR 无逐行置信度；缺省满分
            })
        return lines

    def recognize(self, png_path: str) -> list:
        # 同步封装（脚本式调用，不值得引入事件循环管理）
        return asyncio.run(self._recognize_async(png_path))


class RapidOCREngine:
    """RapidOCR：ONNX Runtime 跑 PaddleOCR 中文模型，无需 torch/paddle。"""

    name = "rapidocr"

    def __init__(self, lang: str = DEFAULT_LANG):
        import logging

        # RapidOCR 默认把模型加载信息打到 stderr（不污染 stdout，但很吵）
        logging.getLogger("RapidOCR").setLevel(logging.WARNING)

        from rapidocr import RapidOCR

        self._eng = RapidOCR()
        self.lang = lang

    def recognize(self, png_path: str) -> list:
        res = self._eng(png_path)
        boxes = txts = None
        if hasattr(res, "boxes"):                 # v2/v3 对象式返回
            boxes, txts = res.boxes, res.txts
        elif isinstance(res, (tuple, list)) and res and res[0] is not None:
            r0 = res[0]                           # 旧版 (result, elapse) 元组式
            if isinstance(r0, (list, tuple)) and r0 and len(r0[0]) == 3:
                boxes = [x[0] for x in r0]
                txts = [x[1] for x in r0]
        if txts is None:
            return []
        scores = getattr(res, "scores", None)
        lines = []
        for i, t in enumerate(txts):
            if not t:
                continue
            try:
                pts = boxes[i]
                xs = [float(pt[0]) for pt in pts]
                ys = [float(pt[1]) for pt in pts]
            except Exception:
                continue
            try:
                score = float(scores[i]) if scores is not None else 1.0
            except Exception:
                score = 1.0
            lines.append({"text": clean_line_text(str(t)), "x0": min(xs),
                          "y0": min(ys), "x1": max(xs), "y1": max(ys),
                          "words": [], "score": score})
        return lines


def make_engine(engine: str = "auto", lang: str = DEFAULT_LANG):
    """
    构造引擎。

    auto 的顺序是 **rapidocr 优先，winrt 兜底**——依据是实测对拍（同一批样本、
    同一套指标，见 bench_ocr.py）：

        引擎        中文(无序)  内容(无序)  顺序一致   单页耗时
        winrt       99.79%     97.80%     94.50%     0.24s
        rapidocr    99.93%     99.84%     85.92%     1.28s

    RapidOCR 的**识别质量更好**（内容召回高 2 个百分点，数字/字母差距更大——
    对合同金额、发票数字这类必须逐字准确的内容是刚需），代价是慢约 5 倍、
    多约 100MB 依赖。而它在「阅读顺序」上的劣势是**可以修的**（按行重排即可，
    见 lines_to_paragraphs），识别质量则不可修。所以质量优先。

    显式指定引擎时不可用就抛错——静默换引擎会让验收结论失去可比性。
    """
    order = ("rapidocr", "winrt") if engine == "auto" else (engine,)
    errs = []
    for name in order:
        if name == "winrt":
            ok, why = _winrt_available()
            if ok:
                try:
                    return WinRTEngine(lang)
                except Exception as e:
                    errs.append(f"winrt: {e}")
                    continue
        else:
            ok, why = _rapid_available()
            if ok:
                try:
                    return RapidOCREngine(lang)
                except Exception as e:
                    errs.append(f"rapidocr: {e}")
                    continue
        errs.append(f"{name}: {why}")
    raise RuntimeError("没有可用的 OCR 引擎：\n  " + "\n  ".join(errs))


# 旧名保留（外部脚本/测试仍在使用）
def _make_engine(lang: str = DEFAULT_LANG):
    return make_engine("winrt", lang)


def _estimate_skew(png_path: str, max_deg: float = 8.0) -> float:
    """估页面倾斜角(度)。用 OpenCV 二值化后 Hough 线投票: 取近水平线
    的倾角中位数。扫描件/手机拍照件靠它摆正后再 OCR——倾斜会让同一
    视觉行的字框 y 抖动, 行被劈开, 词内字序颠倒(B1 实测 3.3° 倾斜,
    「权利与义务」被读成「利与权」+「义务」)。返回 0 表示无需校正。"""
    import math
    import cv2
    import numpy as np
    a = cv2.imread(png_path, cv2.IMREAD_GRAYSCALE)
    if a is None:
        return 0.0
    h, w = a.shape[:2]
    scale = 1200.0 / max(h, w) if max(h, w) > 1200 else 1.0
    if scale < 1.0:
        a = cv2.resize(a, (int(w * scale), int(h * scale)),
                       interpolation=cv2.INTER_AREA)
    thr = cv2.threshold(a, 0, 255, cv2.THRESH_BINARY_INV +
                        cv2.THRESH_OTSU)[1]
    lines = cv2.HoughLinesP(thr, 1, math.pi / 180.0, threshold=100,
                            minLineLength=int(a.shape[1] * 0.25),
                            maxLineGap=8)
    if lines is None:
        return 0.0
    segs = np.asarray(lines).reshape(-1, 4)   # 版本差异: (N,1,4) / (N,4)
    angs = []
    for x1, y1, x2, y2 in segs:
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        if x2 == x1:
            continue
        deg = math.degrees(math.atan2(y2 - y1, x2 - x1))
        if abs(deg) <= max_deg:        # 只认近水平线
            angs.append(deg)
    if len(angs) < 5:
        return 0.0
    angs.sort()
    med = angs[len(angs) // 2]
    return med if abs(med) >= 0.3 else 0.0      # 小于 0.3° 不值得插值损失


def _deskew(png_path: str, angle: float) -> None:
    """按角度旋转摆正(白色填充), 就地改写 PNG。"""
    from PIL import Image
    im = Image.open(png_path).convert("RGB")
    im = im.rotate(angle, resample=Image.BICUBIC, expand=False,
                   fillcolor=(255, 255, 255))
    im.save(png_path)


def _seal_mask(png_path: str):
    """返回 (red_bool_array, 是否需要处理)。供印章文字剔除用。"""
    import numpy as np
    from PIL import Image
    a = np.array(Image.open(png_path).convert("RGB")).astype(np.int16)
    red = (a[:, :, 0] - np.maximum(a[:, :, 1], a[:, :, 2])) > 40
    ratio = float(red.mean())
    if ratio < 0.002 or ratio > 0.15:
        return None
    return red


def _drop_seal_text(lines: list, red) -> list:
    """剔除**印章上的文字**: 公章(含"合同专用章")是压在正文上的红色
    图形, OCR 会把它读成正文行塞进段落(B1 实测多出「合同专用章」5 字)。

    判据: 该行框内 >25% 像素是红色 → 它是章面文字, 不是正文。
    章是半透明覆盖, 章下正文行只有少量红像素(<10%), 不会误剔。

    **不要加"章心附近+左缘偏离"那条判据**(试过, 全量回退): 章心半径
    估成 2.5 倍章高会罩住整页下半部, 把正文成片剔掉(B1 相似度 0.999
    → 0.799、B3/B5 全崩)。章边残留的「朋禾园於载」只有 5 字, 留着比
    误剔整页便宜得多。
    """
    if red is None or not lines:
        return lines
    h, w = red.shape[:2]
    keep = []
    for l in lines:
        y0 = max(0, int(l["y0"]))
        y1 = min(h, int(l["y1"]))
        x0 = max(0, int(l["x0"]))
        x1 = min(w, int(l["x1"]))
        if y1 > y0 and x1 > x0:
            blk = red[y0:y1, x0:x1]
            # 阈值 0.20: B1-02 的章面文字实测红占比 0.24, 卡在 0.25 上
            # 会漏剔; 正文行红占比 <0.10(实测 0.07), 0.20 有安全余量
            if blk.size and float(blk.mean()) > 0.20:
                continue
        # 低置信度 + 短行: 章边灰圈会被读成无意义字串(B1「朋禾园於载」
        # 置信度 0.63, 正常正文 >0.95), 只剔这种双重弱信号, 不碰正文
        sc = l.get("score")
        if sc is not None and sc < 0.75 and len((l["text"] or "")) <= 8:
            continue
        keep.append(l)
    return keep


def ocr_png(png_path: str, engine) -> list:
    """识别单张 PNG。engine 是 make_engine() 返回的引擎对象。"""
    return engine.recognize(png_path)


def _suppress_red_seal(png_path: str) -> bool:
    """红章抑制(WPS 法律 OCR 同思路): 红章在 B 通道几乎不可见, 用
    R - max(G,B) 提取红色蒙版置白——黑字 RGB 同低零损伤, 红章与透印
    淡红一并压掉。红色占比不在 [0.2%, 15%] 的页面直接跳过: 没章的
    普通件不碰, 整页偏红(彩色照片/暖光)也不碰(免误伤)。就地改写 PNG。

    关键修正(B1 实测): 章是**半透明覆盖**, 蒙版里的黑字笔画不能被一起
    抹掉——原版直接置白, 把「双方对在履约过程中知悉的」整段识别掉了
    (去章前能认出, 去章后只剩「双方对」)。现在只抹"红而亮"的像素,
    暗像素(黑字)保留: 红章 RGB≈(200,60,60) 亮度高, 黑字 RGB≈(40,40,40)。
    返回是否处理过。"""
    import numpy as np
    from PIL import Image
    im = Image.open(png_path).convert("RGB")
    a = np.array(im)          # 拷贝: asarray 给只读视图, 赋值会炸
    r = a[:, :, 0].astype(np.int16)
    g = a[:, :, 1].astype(np.int16)
    b = a[:, :, 2].astype(np.int16)
    red = (r - np.maximum(g, b)) > 40
    ratio = float(red.mean())
    if ratio < 0.002 or ratio > 0.15:
        return False
    lum = (r * 299 + g * 587 + b * 114) // 1000
    # 只抹掉"红且亮"的章面; 章下透出的黑字(暗)保留, 供 OCR 认出
    erase = red & (lum > 90)
    a[erase] = 255
    # 章压得很重、字几乎全黑的区域, 做一次轻度提亮让笔画更清楚
    dark = red & (lum <= 90)
    if dark.any():
        a[dark] = np.clip(a[dark].astype(np.int16) - 60, 0, 255).astype(
            np.uint8)
    Image.fromarray(a).save(png_path)
    return True


# ============================================================ 渲染

def render_pages(pdf_path: str, dpi: int, workdir: str,
                 max_pages: int = 0) -> list:
    """把 PDF 每页渲染成 PNG。返回 [{png, w_px, h_px, w_pt, h_pt}]。"""
    import fitz

    doc = fitz.open(pdf_path)
    try:
        if doc.needs_pass:
            raise RuntimeError("PDF 已加密，请先解除密码保护")
        zoom = dpi / 72.0
        out = []
        n = len(doc) if not max_pages else min(len(doc), max_pages)
        for i in range(n):
            page = doc[i]
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), alpha=False)
            png = os.path.join(workdir, f"p{i:04d}.png")
            pix.save(png)
            # 顺序有讲究: ①先取红章掩膜(供后续剔除章面文字, 去章后就没了)
            # ②估倾斜(靠原图表格线) ③摆正 ④去章
            red = _seal_mask(png)
            skew = _estimate_skew(png)
            if skew:
                _deskew(png, skew)
            _suppress_red_seal(png)     # 盖章件 OCR 前预处理(自动判定)
            out.append({"png": png, "w_px": pix.width, "h_px": pix.height,
                        "w_pt": page.rect.width, "h_pt": page.rect.height,
                        "_red": red})
        return out
    finally:
        doc.close()


# ============================================================ 行 → 段落

def _join_lines(a: str, b: str) -> str:
    """拼接两行。CJK 直接接，拉丁文之间补空格（避免 'the' + 'cat' → 'thecat'）。"""
    if not a:
        return b
    if not b:
        return a
    if _CJK.search(a[-1]) or _CJK.search(b[0]):
        return a + b
    if a.endswith("-"):                       # 英文行尾连字符
        return a[:-1] + b
    return a + " " + b


def _mode(vals: list, bucket: float = 2.0) -> float:
    """众数（按 bucket 分桶）。用众数而不是 min/max——全局极值必吃页边距污染，
    这是本项目反复踩过的坑（页眉/页脚把缩进基线拉偏）。"""
    if not vals:
        return 0.0
    from collections import Counter
    c = Counter(round(v / bucket) * bucket for v in vals)
    return c.most_common(1)[0][0]


def _reading_order(lines: list) -> list:
    """阅读序重排: 先按垂直中心聚视觉行(容差随行高自适应), 行内按 x 排。

    旧实现直接 `(round(y0/3), x0)` 排序有两个实测硬伤(B1 盖章件):
    ①同一视觉行里各单元格的检测框 y0 天然不齐(表头 期次 923.7 /
       支付条件 917.0 / 金额 904.8, 相差近 19px), 按 y0/3 会劈成多行,
       再按 x 升序就成了"期次→支付条件→比例→金额"——与源表头顺序
       恰好相反, 整张表被读成乱序;
    ②倾斜扫描让同一行的字框 y 抖动, 一行被劈开 → 词内字序颠倒
       (权利与义务 → 利与权, 知识产权 → 识产权)。
    """
    if not lines:
        return []
    heights = sorted(l["y1"] - l["y0"] for l in lines
                     if l["y1"] > l["y0"])
    h_med = heights[len(heights) // 2] if heights else 10.0
    tol = max(6.0, 0.45 * h_med)          # 行高 45% 以内视为同一视觉行
    rows = []                             # [[中心y, [行...]]]
    for l in sorted(lines, key=lambda l: (l["y0"] + l["y1"]) / 2.0):
        c = (l["y0"] + l["y1"]) / 2.0
        if rows and abs(c - rows[-1][0]) <= tol:
            rows[-1][1].append(l)
            n = len(rows[-1][1])
            rows[-1][0] = (rows[-1][0] * (n - 1) + c) / n   # 滑动中心
        else:
            rows.append([c, [l]])
    out = []
    for _c, mem in rows:
        out.extend(sorted(mem, key=lambda l: l["x0"]))
    return out


def _drop_chart_labels(lines: list) -> list:
    """剔除**图内文字**(坐标轴刻度/图注): 扫描件 OCR 会把图表里的数字
    读成正文行(B3 实测把 320/300/250/210/200/150/95/100/50/0 全读成
    段落, 正文凭空多 12 个数字)。

    判据(区域法, 比逐行判更稳): 先把行按 y 切成"段落带"(y 间隙 > 1.8
    行高即断), 某带内**没有任何长正文行**(≥12 字)且带内短行 ≥3 条 →
    整带是图内文字, 全部剔除。图表区天然满足(刻度纵向排布、无正文);
    正文段与表格不会满足(表格行虽短, 但带内必有表头/标题长行, 且表格
    的短格是横向密集的——见下面表格守卫)。
    """
    if len(lines) < 8:
        return lines
    heights = sorted(l["y1"] - l["y0"] for l in lines if l["y1"] > l["y0"])
    h_med = heights[len(heights) // 2] if heights else 10.0
    ordered = sorted(lines, key=lambda l: (l["y0"] + l["y1"]) / 2.0)
    bands = []
    for l in ordered:
        cy = (l["y0"] + l["y1"]) / 2.0
        if bands and cy - bands[-1]["bottom"] <= 1.2 * h_med:
            bands[-1]["rows"].append(l)
            bands[-1]["bottom"] = max(bands[-1]["bottom"], cy)
        else:
            bands.append({"rows": [l], "bottom": cy})
    drop = set()
    for b in bands:
        rows = b["rows"]
        # 图注行(以「图」开头且整体很短)不算正文长行 —— V2 的图表区里
        # OCR 把图注读成「图图图图图周图图图」(9 字), 会被当成正文长行
        # 而让整带逃过剔除。
        def _is_long_body(r):
            t = (r["text"] or "").strip()
            if t.startswith("图") and len(t) <= 12:
                return False
            return len(t) >= 12
        longs = [r for r in rows if _is_long_body(r)]
        shorts = [r for r in rows if len((r["text"] or "").strip()) <= 12]
        if not longs and len(shorts) >= 3:
            # 表格守卫: 表格的短格横向密集(同一 y 上 ≥3 个), 图刻度纵向
            # 排布(每 y 只 1 个)。这里已经按 y 分带, 带内短行 ≥3 且无
            # 长行时, 再看它们是否横向错开: 若同 y 有 ≥3 个 → 表格。
            ys = [round((r["y0"] + r["y1"]) / 2.0 / max(h_med, 1.0))
                  for r in shorts]
            same_y = max([ys.count(v) for v in set(ys)] or [0])
            if same_y < 3:
                for r in rows:
                    drop.add(id(r))
    if not drop:
        drop = set()
    # 兜底: 孤立的纯数字/极短行(≤3 字, 无中文), 且左右 ±2.5 行高内没有
    # 长正文行 → 刻度残留。V1 的 320/300/50/0 被 1.2 倍间隙切成 1~2 行的
    # 独立带(不足 3 条), 区域法够不着, 这条补上。
    longs_all = [r for r in lines
                 if len((r["text"] or "").strip()) >= 12]
    for l in lines:
        if id(l) in drop:
            continue
        t = (l["text"] or "").strip()
        if len(t) <= 3 and not any("\u4e00" <= ch <= "\u9fff" for ch in t):
            cy = (l["y0"] + l["y1"]) / 2.0
            # 表格守卫: 同一 y 上有 ≥3 个短行 → 表格的数值格(B1 的 30%、
            # B2 的金额), 不能剔。容差收紧到 0.3 倍行高、要求 ≥3:
            # 表格一行横排各格 y 极整齐(同一基线); 图表的数据标签是散点
            # (B3-V2 的 42/38/40 在 y=418/442/454, 相邻差 12~24px, 用 0.6
            # 倍行高会误判成"同行表格"把 38 留下)。
            same_row = sum(
                1 for o in lines
                if o is not l and len((o["text"] or "").strip()) <= 12
                and abs(((o["y0"] + o["y1"]) / 2.0) - cy) <= 0.3 * h_med)
            if same_row >= 3:
                continue
            if not any(abs(((o["y0"] + o["y1"]) / 2.0) - cy) <= 2.5 * h_med
                       and o["x0"] - 40 <= (l["x0"] + l["x1"]) / 2.0
                       <= o["x1"] + 40
                       for o in longs_all):
                drop.add(id(l))
    if not drop:
        return lines
    return [l for l in lines if id(l) not in drop]


def lines_to_paragraphs(lines: list) -> list:
    """
    把 OCR 行重组成段落。判据（沿用 build_docx 的经验，收窄到局部）：
      1. 行间距 > 1.7× 行高中位数 → 断段
      2. 上一行右端没撑到右缘众数（-2 个字宽容差）→ 该行是段末
      3. 本行左端明显缩进（> 1.2 个字宽 且 明显大于众数左缘）→ 新段起
    """
    if not lines:
        return []
    ls = _reading_order(_drop_chart_labels(lines))
    heights = [l["y1"] - l["y0"] for l in ls if l["y1"] > l["y0"]]
    h_med = _mode(heights, 1.0) or 10.0
    left_mode = _mode([l["x0"] for l in ls], 2.0)
    right_mode = max((l["x1"] for l in ls), default=0.0)

    paras, cur = [], ""
    prev = None
    for l in ls:
        text = (l["text"] or "").strip()
        if not text:
            continue
        char_w = max(1.0, h_med * 0.5)
        new_para = False
        if prev is not None:
            gap = l["y0"] - prev["y1"]
            if gap > h_med * 1.7:
                new_para = True
            elif prev["x1"] < right_mode - char_w * 2.0:
                new_para = True                      # 上一行没撑满 = 段末
            elif l["x0"] > left_mode + char_w * 1.2:
                new_para = True                      # 本行缩进 = 新段起
        if new_para and cur:
            paras.append(cur)
            cur = ""
        cur = _join_lines(cur, text)
        prev = l
    if cur:
        paras.append(cur)
    return paras


# ============================================================ docx 生成

_EMU_PER_PT = 12700


def _set_page(section, w_pt: float, h_pt: float) -> None:
    from docx.shared import Pt
    section.page_width = Pt(w_pt)
    section.page_height = Pt(h_pt)
    for m in ("left_margin", "right_margin", "top_margin", "bottom_margin"):
        setattr(section, m, Pt(0))


def _add_floating_page_image(doc, page: dict, first: bool):
    """
    插入整页图片：浮动锚定在页面左上角，衬于文字下方（behindDoc=1）。
    python-docx 无此能力，直接构造 DrawingML。
    """
    from docx.shared import Emu
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls

    rel_id, _ = doc.part.get_or_add_image(page["png"])
    cx, cy = int(page["w_pt"] * _EMU_PER_PT), int(page["h_pt"] * _EMU_PER_PT)
    xml = (
        f'<w:r {nsdecls("w","wp","a","pic","r")}>'
        f'<w:drawing><wp:anchor distT="0" distB="0" distL="0" distR="0" '
        f'simplePos="0" relativeHeight="1" behindDoc="1" locked="0" '
        f'layoutInCell="1" allowOverlap="1">'
        f'<wp:simplePos x="0" y="0"/>'
        f'<wp:positionH relativeFrom="page"><wp:posOffset>0</wp:posOffset></wp:positionH>'
        f'<wp:positionV relativeFrom="page"><wp:posOffset>0</wp:posOffset></wp:positionV>'
        f'<wp:extent cx="{cx}" cy="{cy}"/>'
        f'<wp:effectExtent l="0" t="0" r="0" b="0"/>'
        f'<wp:wrapNone/>'
        f'<wp:docPr id="{1000 + (0 if first else 1)}" name="pagebg"/>'
        f'<a:graphic><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
        f'<pic:pic><pic:nvPicPr><pic:cNvPr id="0" name="pagebg"/>'
        f'<pic:cNvPicPr/></pic:nvPicPr>'
        f'<pic:blipFill><a:blip r:embed="{rel_id}"/><a:stretch><a:fillRect/></a:stretch></pic:blipFill>'
        f'<pic:spPr><a:xfrm><a:off x="0" y="0"/><a:ext cx="{cx}" cy="{cy}"/></a:xfrm>'
        f'<a:prstGeom prst="rect"><a:avLst/></a:prstGeom></pic:spPr>'
        f'</pic:pic></a:graphicData></a:graphic></wp:anchor></w:drawing></w:r>')
    return parse_xml(xml)


def _add_frame_line(doc, text: str, x_pt: float, y_pt: float,
                    w_pt: float, h_pt: float, font_pt: float,
                    text_mode: str = "white"):
    """
    一行 OCR 文字，用 w:framePr 绝对定位到页面上（无框无底纹）。
    比 DrawingML 文本框简单得多，且 Word 原生支持页面锚定。

    text_mode 决定文字层的可见性——这是 overlay 模式的关键：
      white   默认。字设为白色，白纸上不可见 → 视觉上只有原扫描图，
              文字层仅用于检索/复制（即商业「可搜索 PDF」的做法）。
      hidden  设为隐藏文字（w:vanish），任何底色下都不可见；Word 需开启
              「显示隐藏文字」才能看到，但**搜索与复制始终有效**。
      visible 照常显示。**只应在调试定位时使用**：实测 OCR 文字与图片文字
              无法像素级重合，直接显示会形成「重影」，比纯图片或纯文字都难看。
    """
    from docx.oxml import parse_xml
    from docx.oxml.ns import nsdecls
    from docx.shared import Pt, RGBColor

    p = doc.add_paragraph()
    pPr = p._p.get_or_add_pPr()
    frame = parse_xml(
        f'<w:framePr {nsdecls("w")} w:w="{int(w_pt*20)}" w:h="{int(h_pt*20)}" '
        f'w:x="{int(x_pt*20)}" w:y="{int(y_pt*20)}" '
        f'w:hAnchor="page" w:vAnchor="page" w:wrap="none" w:hRule="auto"/>')
    pPr.insert(0, frame)
    run = p.add_run(text)
    run.font.size = Pt(font_pt)
    if text_mode == "hidden":
        run.font.hidden = True
    elif text_mode == "white":
        run.font.color.rgb = RGBColor(0xFF, 0xFF, 0xFF)
    return p


def build_text_mode(doc, pages: list, ocr_pages: list, title: str) -> None:
    """text 模式：OCR 纯文字重建为标准排版。"""
    from docx.shared import Pt

    if title:
        doc.add_heading(title, level=1)
    for idx, lines in enumerate(ocr_pages):
        paras = lines_to_paragraphs(lines)
        if not paras:
            continue
        if len(ocr_pages) > 1:
            doc.add_paragraph(f"—— 第 {idx + 1} 页 ——")
        for t in paras:
            p = doc.add_paragraph(t)
            p.paragraph_format.first_line_indent = Pt(24)
            p.paragraph_format.space_after = Pt(0)


def build_overlay_mode(doc, pages: list, ocr_pages: list,
                       text_mode: str = "white") -> None:
    """overlay 模式：整页图片衬底 + 逐行 framePr 文字覆盖（文字层默认不可见）。"""
    from docx.shared import Pt

    for idx, (page, lines) in enumerate(zip(pages, ocr_pages)):
        sec = doc.sections[-1] if idx == 0 else doc.add_section()
        _set_page(sec, page["w_pt"], page["h_pt"])
        # 图片锚定在本节第一个段落上（锚必须挂在某个段落里）
        holder = doc.add_paragraph()
        holder._p.append(_add_floating_page_image(doc, page, idx == 0))
        holder.paragraph_format.space_after = Pt(0)
        # 像素 → 点 的换算：渲染 DPI 与页面点数之比
        k = page["w_pt"] / float(page["w_px"]) if page["w_px"] else 0.75
        for l in lines:
            txt = (l["text"] or "").strip()
            if not txt:
                continue
            h_px = max(1.0, l["y1"] - l["y0"])
            _add_frame_line(doc, txt,
                            x_pt=l["x0"] * k, y_pt=l["y0"] * k,
                            w_pt=max(4.0, (l["x1"] - l["x0"]) * k * 1.15),
                            h_pt=max(6.0, h_px * k * 1.25),
                            font_pt=max(4.0, h_px * k * 0.78),
                            text_mode=text_mode)


# ============================================================ 主流程

def convert(pdf_path: str, out_path: str, mode: str = "text",
            dpi: int = DEFAULT_DPI, lang: str = DEFAULT_LANG,
            max_pages: int = 0, title: str = "",
            overlay_text: str = "white", engine_name: str = "auto") -> dict:
    import docx

    engine = make_engine(engine_name, lang)

    with tempfile.TemporaryDirectory(prefix="ocrscan_") as wd:
        pages = render_pages(pdf_path, dpi, wd, max_pages)
        if not pages:
            raise RuntimeError("PDF 没有可渲染的页面")
        ocr_pages = []
        for p in pages:
            ls = ocr_png(p["png"], engine)
            ls = _drop_seal_text(ls, p.get("_red"))   # 章面文字(合同专用章)
            ocr_pages.append(ls)
        n_lines = sum(len(x) for x in ocr_pages)
        n_chars = sum(len(l["text"]) for x in ocr_pages for l in x)

        doc = docx.Document()
        if mode == "overlay":
            build_overlay_mode(doc, pages, ocr_pages, overlay_text)
        else:
            build_text_mode(doc, pages, ocr_pages, title)
        doc.save(out_path)

    return {"pdf": pdf_path, "out": out_path, "mode": mode, "dpi": dpi,
            "lang": lang, "pages": len(pages), "lines": n_lines,
            "chars": n_chars, "engine": engine.name,
            "overlay_text": overlay_text if mode == "overlay" else None}


def _human(r: dict) -> str:
    return (f"{os.path.basename(r['pdf'])}  ->  {os.path.basename(r['out'])}\n"
            f"  模式 {r['mode']}   渲染 {r['dpi']}dpi   语言 {r['lang']}"
            f"   引擎 {r.get('engine', '?')}\n"
            f"  识别 {r['pages']} 页 / {r['lines']} 行 / {r['chars']} 字\n"
            f"  ⚠ OCR 结果不是原件，印章与签名以图片形式保留，不具法律效力；\n"
            f"    重要文件请以原扫描件为准。")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="扫描件（无文本层 PDF）→ Word，内置系统 OCR")
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--out", help="输出 docx（--dump-ocr 时不需要）")
    ap.add_argument("--mode", choices=("text", "overlay"), default="text",
                    help="text=纯文字重建可编辑(默认) / overlay=图片衬底+文字层, 版式不变")
    ap.add_argument("--dpi", type=int, default=DEFAULT_DPI,
                    help=f"渲染 DPI，默认 {DEFAULT_DPI}；扫描件建议 300")
    ap.add_argument("--lang", default=DEFAULT_LANG, help=f"OCR 语言，默认 {DEFAULT_LANG}")
    ap.add_argument("--engine", choices=("auto", "winrt", "rapidocr"), default="auto",
                    help="OCR 引擎：auto=优先系统自带(零下载), 不可用退 RapidOCR / "
                         "winrt=Windows 系统 OCR / rapidocr=ONNX 版 PaddleOCR 中文模型")
    ap.add_argument("--max-pages", type=int, default=0, help="只处理前 N 页（调试用）")
    ap.add_argument("--title", default="", help="text 模式下的一级标题")
    ap.add_argument("--overlay-text", choices=("white", "hidden", "visible"),
                    default="white",
                    help="overlay 模式下文字层可见性：white=白字不可见(默认, 即可搜索PDF做法) / "
                         "hidden=隐藏文字 / visible=显示(仅调试定位用, 会重影)")
    ap.add_argument("--dump-ocr", help="只做 OCR 并把结果写 JSON（用于验收/对账）")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if not os.path.exists(args.pdf):
        print(f"[错误] 文件不存在: {args.pdf}", file=sys.stderr)
        return 2
    if not args.dump_ocr and not args.out:
        ap.error("需要 --out，或使用 --dump-ocr")

    try:
        if args.dump_ocr:
            engine = make_engine(args.engine, args.lang)
            with tempfile.TemporaryDirectory(prefix="ocrscan_") as wd:
                pages = render_pages(args.pdf, args.dpi, wd, args.max_pages)
                data = [{"page": i + 1, "lines": ocr_png(p["png"], engine)}
                        for i, p in enumerate(pages)]
            with io.open(args.dump_ocr, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
            n = sum(len(d["lines"]) for d in data)
            print(f"OCR 完成：{len(data)} 页 / {n} 行 -> {args.dump_ocr}")
            return 0
        r = convert(args.pdf, args.out, args.mode, args.dpi, args.lang,
                    args.max_pages, args.title, args.overlay_text, args.engine)
    except Exception as e:
        print(f"[错误] {type(e).__name__}: {e}", file=sys.stderr)
        return 2

    print(json.dumps(r, ensure_ascii=False, indent=2) if args.json else _human(r))
    return 0


if __name__ == "__main__":
    sys.exit(main())
