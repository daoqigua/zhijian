"""矢量公式 → LaTeX(字形轮廓匹配法)。

背景: Word 导出的 PDF 会把公式转成**矢量轮廓路径**——文本层里是空的,
`get_text()` 取不到, 传统 OCR 又认不准(实测 pix2tex 对中文数模论文的
公式退化严重, 反复吐 `\\ldots`)。但这些路径本身是**逐字形的闭合多边形**,
所以可以不靠识别模型, 直接拿轮廓去比对本机字库:

    路径 → 栅格化 → 归一化 → 与 N 个字体面的 M 个字形求 IoU → 取最优字符

再按几何位置还原结构(上下标、分数线、大算子), 组装成 LaTeX, 交给
latex_omml 转成 Word 原生可编辑公式。

实测: 同一条公式上本模块的还原度显著优于 pix2tex OCR, 且不需要 torch、
不需要网络、毫秒级。局限是**上下标等小字号字形分辨率不足时可能认错**,
所以每条公式都带一个置信度, 交给调用方决定用不用。
"""

from __future__ import annotations

import os
from functools import lru_cache

import fitz
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout
import numpy as np
from PIL import Image, ImageFont

# 归一化画布边长: 40 认不准 Σ/z 之类的近似形, 72 是实测甜点
SZ = 72
# 参考字库优先级: 公式字体几乎总是这几个; 放前面的不加分但先命中
FONT_BANK = (
    "timesi.ttf:0", "times.ttf:0", "timesbi.ttf:0", "timesbd.ttf:0",
    "cambria.ttc:1", "cambria.ttc:0", "cambriai.ttf:0", "cambriaz.ttf:0",
    "arial.ttf:0", "ariali.ttf:0", "seguisym.ttf:0",
)
CHARS = tuple(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    "abcdefghijklmnopqrstuvwxyz"
    "0123456789"
    "=+-*/()[]{}.,:;|<>~'"
    "\u2211\u220f\u222b\u222c\u222d\u222e\u2264\u2265\u2260\u2248"
    "\u03a9\u03c1\u03c3\u03b8\u03b1\u03b2\u03b3\u03bb\u03bc\u03bd"
    "\u0394\u0393\u03a3\u03a6\u0398\u039b\u03a0\u2202"
    "\u2192\u21d2\u2208\u2200\u2203\u2227\u2228\u00ac"
)
# LaTeX 里需要转义的字符
_ESC = {"#": r"\#", "%": r"\%", "&": r"\&", "_": r"\_", "$": r"\$"}
_NARY = {
    "\u2211": r"\sum", "\u220f": r"\prod", "\u222b": r"\int",
    "\u222c": r"\iint", "\u222d": r"\iiint", "\u222e": r"\oint",
    # 大写 Σ/Π 与 ∑/∏ 几乎同形, 轮廓匹配可能落到它身上。
    # 公式里这两个位置一律是求和/连乘, 所以两条路都收敛到运算符。
    "\u03a3": r"\sum", "\u03a0": r"\prod",
}
_SUP = {"0": "^0", "1": "^1", "2": "^2", "3": "^3", "4": "^4", "5": "^5",
        "6": "^6", "7": "^7", "8": "^8", "9": "^9", "n": "^n", "i": "^i",
        "j": "^j", "+": "^+", "-": "^-"}
_SUB = {"0": "_0", "1": "_1", "2": "_2", "3": "_3", "4": "_4", "5": "_5",
        "6": "_6", "7": "_7", "8": "_8", "9": "_9", "n": "_n", "i": "_i",
        "j": "_j"}


# =====================================================================
# 1. 归一化与参考字库
# =====================================================================
def _norm_mask(mask):
    """把二值墨迹裁紧、保持长宽比、居中放进 SZ x SZ 画布。"""
    ys, xs = np.where(mask)
    if len(xs) == 0:
        return np.zeros((SZ, SZ), bool)
    c = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    h, w = c.shape
    s = (SZ - 4) / max(h, w)
    nh, nw = max(1, int(round(h * s))), max(1, int(round(w * s)))
    im = Image.fromarray((c * 255).astype(np.uint8)).resize((nw, nh), Image.LANCZOS)
    out = np.zeros((SZ, SZ), bool)
    out[(SZ - nh) // 2:(SZ - nh) // 2 + nh, (SZ - nw) // 2:(SZ - nw) // 2 + nw] = np.array(im) > 110
    return out


def _font_path(spec):
    fn, _, idx = spec.partition(":")
    for root in (os.environ.get("PDF2DOCX_FONTDIR", ""), r"C:\Windows\Fonts",
                 "/usr/share/fonts/truetype", "/Library/Fonts"):
        if root and os.path.isfile(os.path.join(root, fn)):
            return os.path.join(root, fn), int(idx or 0)
    return None, 0


@lru_cache(maxsize=4)
def reference_bank(sz_banks=FONT_BANK):
    """构建参考字库: [(归一化掩码, 字符, 字体面)]。

    PIL 的 getmask 返回的是**覆盖度**位图(笔画=255, 背景=0), 取反了
    整个字库就全是反相的, IoU 会全部塌到 0.3 以下 —— 这个坑踩过。
    """
    bank = []
    for spec in sz_banks:
        path, idx = _font_path(spec)
        if not path:
            continue
        try:
            font = ImageFont.truetype(path, 120, index=idx)
        except Exception:
            continue
        for ch in CHARS:
            try:
                m = font.getmask(ch, mode="L")
            except Exception:
                continue
            if m.size[0] == 0 or m.size[1] == 0:
                continue
            arr = np.array(m, dtype=np.uint8).reshape(m.size[1], m.size[0])
            bank.append((_norm_mask(arr > 128), ch, spec))
    return bank


# =====================================================================
# 2. 路径 → 归一化掩码
# =====================================================================
def glyph_masks(page, bbox, min_width=0.2):
    """取 bbox 内的字形路径。

    返回 [(掩码, Rect, kind)], 按 x 递增。kind:
      "h" —— 纯横线(stroke 型、高度≈0): 等号/分数线/减号在 PDF 里就是
            这种, 没有面积、栅格化成空白, 只能靠几何判定, 不能丢;
      "v" —— 竖笔画: 加号的竖杠在 PDF 里是**实心填充矩形**(约 1.7~2.0pt
            宽), 不是细线, 所以判据不能用"宽度<1pt"。用与字体无关的
            覆盖率: 掩码填满了自己的包围盒 => 是笔画不是字形, 任何
            真实字形都不可能填满自己的 bbox;
      None —— 普通字形, 走模板匹配。
    """
    target = fitz.Rect(bbox)
    out = []
    for it in page.get_drawings():
        r = it["rect"]
        if r.width < min_width and r.height < min_width:
            continue
        if not (target.x0 - 1 <= (r.x0 + r.x1) / 2 <= target.x1 + 1
                and target.y0 - 1 <= (r.y0 + r.y1) / 2 <= target.y1 + 1):
            continue
        if r.height < 0.6:
            out.append((None, r, "h"))
            continue
        if r.width < 0.6 and r.height >= 2.0:
            out.append((None, r, "v"))       # 零宽描边竖线(如 | )
            continue
        m = _rasterize(it)
        if m is None or not m.any():
            continue
        solid = m.mean() > 0.85
        if solid and r.width < 3.0 and r.height >= 2.0:
            out.append((None, r, "v"))
            continue
        out.append((m, r, None))
    out.sort(key=lambda t: (t[1].x0, t[1].y0))
    return out


def _rasterize(it):
    """把一个填充路径重放到临时页面并栅格化。

    注意路径点存的是**页面绝对坐标**, 必须先减掉 rect 原点, 否则整条
    轮廓会被平移到页面外, 栅格化出来是全白。
    """
    r = it["rect"]
    if r.width <= 0 or r.height <= 0:
        return None
    z = 200.0 / max(r.width, r.height)
    pts = []
    for e in it["items"]:
        k = e[0]
        if k == "l":
            pts.append((e[1].x - r.x0, e[1].y - r.y0))
            pts.append((e[2].x - r.x0, e[2].y - r.y0))
        elif k == "c":
            for p in (e[1], e[2], e[3], e[4]):
                pts.append((p.x - r.x0, p.y - r.y0))
        elif k == "re":
            pts += [(e[1].x0 - r.x0, e[1].y0 - r.y0), (e[1].x1 - r.x0, e[1].y0 - r.y0),
                    (e[1].x1 - r.x0, e[1].y1 - r.y0), (e[1].x0 - r.x0, e[1].y1 - r.y0)]
        elif k == "qu":
            q = e[1].ul
            pts += [(q.x - r.x0, q.y - r.y0)]
        else:
            return None
    ded = []
    for p in pts:
        if not ded or ded[-1] != p:
            ded.append(p)
    if len(ded) < 3:
        return None
    W, H = r.width * z + 6, r.height * z + 6
    if W < 4 or H < 4 or W > 4000 or H > 4000:
        return None
    doc = fitz.open()
    try:
        pg = doc.new_page(width=W, height=H)
        sh = pg.new_shape()
        sh.draw_polyline([fitz.Point(x * z + 3, y * z + 3) for x, y in ded])
        sh.finish(fill=(0, 0, 0), color=(0, 0, 0), closePath=True)
        sh.commit()
        pm = pg.get_pixmap(matrix=fitz.Matrix(1, 1))
        a = np.frombuffer(pm.samples, np.uint8)
        a = a.reshape(pm.height, pm.width, pm.n)[..., 0]
    finally:
        doc.close()
    return _norm_mask(a < 128)


# =====================================================================
# 3. 识别
# =====================================================================
def match_glyph(mask, bank=None, aspect=1.0):
    """单个掩码 → (字符, 置信度, 次优字符, 次优置信度)。"""
    bank = bank if bank is not None else reference_bank()
    scored = []
    for ref, ch, _spec in bank:
        inter = np.logical_and(mask, ref).sum()
        union = np.logical_or(mask, ref).sum()
        iou = inter / union if union else 0.0
        ys, xs = np.where(ref)
        rar = (xs.max() - xs.min() + 1) / max(ys.max() - ys.min() + 1, 1)
        # 宽高比是廉价而有效的先验: Σ 与 z 在 72px 上轮廓相近, 但宽高比差很多
        pen = min(abs(np.log((aspect + 0.02) / (rar + 0.02))), 1.5)
        scored.append((iou - 0.22 * pen, iou, ch))
    scored.sort(reverse=True)
    if not scored:
        return None, 0.0, None, 0.0
    best = scored[0]
    second = scored[1] if len(scored) > 1 else (0, 0, "")
    return best[2], float(best[1]), second[2], float(second[1])


def recognize(page, bbox, min_conf=0.0):
    """整条公式 → {latex, confidence, glyphs}。识别不出返回 None。
    confidence = 全部字形的平均 IoU; 另给 margin(最优与次优的差距),
    两者都低说明这条公式不该被自动替换成可编辑公式。
    """
    items = glyph_masks(page, bbox)
    if len(items) < 2:
        return None
    bank = reference_bank()
    glyphs = []
    for m, r, kind in items:
        if kind is not None:
            glyphs.append({"ch": "", "conf": 0.9, "alt": "", "alt_conf": 0.0,
                           "rect": r, "line": True, "vline": (kind == "v")})
            continue
        ch, conf, ch2, conf2 = match_glyph(m, bank, r.width / max(r.height, 1e-6))
        glyphs.append({"ch": ch or "", "conf": conf, "alt": ch2,
                       "alt_conf": conf2, "rect": r, "line": False,
                       "vline": False})
    if not glyphs:
        return None
    mean_conf = sum(g["conf"] for g in glyphs) / len(glyphs)
    margin = sum(max(0.0, g["conf"] - g["alt_conf"]) for g in glyphs) / len(glyphs)
    latex = assemble_latex(glyphs)
    if not latex:
        return None
    return {"latex": latex, "confidence": mean_conf, "margin": margin,
            "glyphs": glyphs, "n": len(glyphs)}


# =====================================================================
# 4. 几何 → LaTeX
# =====================================================================
def _median(xs):
    s = sorted(xs)
    return s[len(s) // 2] if s else 0.0


def _classify(glyphs):
    """给每个字形打上 base / sup / sub / bar 标签。

    基线不能用"满尺寸字形的最低边": 大算子 ∑/∫ 会下探到基线以下, 用它
    当基线会把整行普通字母全判成上标(第二版的坑)。这里改成:
      1. 取**字高众数**当基准字号(上下标是少数派, 众数天然落在正文字号上);
      2. 用正文字号的字心位置作参照, 按字心高低分上/下标。
    """
    hs = [g["rect"].height for g in glyphs if not g.get("line")]
    h_max = max(hs) if hs else 1.0

    def _mode_height(pool):
        counts = {}
        for h in pool:
            k = round(h * 2) / 2
            counts[k] = counts.get(k, 0) + 1
        v = max(counts, key=lambda k: (counts[k], k)) if counts else h_max
        return max(float(v), 1.0)

    base_h = _mode_height(hs)
    # n-ary 算子(∑/∏/∫)比正文字高一大截, 会把"字高众数"顶到算子上,
    # 于是真正的上下标反而被当成正常字号——\sum 后面那个下标 k 就是这么
    # 丢掉的。把算子剔出去重算一次基线, 上下标判定才准。
    nary = [g for g in glyphs
            if not g.get("line") and g["rect"].height > 1.12 * base_h
            and (g.get("ch") in _NARY or g["rect"].width > 0.70 * g["rect"].height)]
    if nary:
        rest = [g["rect"].height for g in glyphs
                if not g.get("line") and g not in nary]
        if rest:
            base_h = _mode_height(rest)

    med_w = _median([g["rect"].width for g in glyphs if not g.get("line")] or [1.0])
    base_glyphs = [g for g in glyphs
                   if not g.get("line") and g["rect"].height >= base_h * 0.80
                   and g not in nary]
    if not base_glyphs:
        base_glyphs = [g for g in glyphs
                       if not g.get("line") and g["rect"].height >= h_max * 0.75
                       and g not in nary] \
            or [g for g in glyphs if not g.get("line") and g not in nary]
    cy_base = _median([(g["rect"].y0 + g["rect"].y1) / 2 for g in base_glyphs]) \
        if base_glyphs else 0.0
    for g in glyphs:
        r = g["rect"]
        h, w = r.height, r.width
        if g.get("line"):
            g["role"] = "rule"
            continue
        # 分数线: 又宽又扁
        if w > max(med_w * 2.2, 14) and h < base_h * 0.30:
            g["role"] = "bar"
            continue
        small = h < base_h * 0.85
        cy = (r.y0 + r.y1) / 2
        if small and cy < cy_base - base_h * 0.25:
            g["role"] = "sup"
        elif small and cy > cy_base + base_h * 0.20:
            g["role"] = "sub"
        else:
            g["role"] = "base"
    return cy_base, base_h


def _tok(ch, role):
    """单个字形 → LaTeX 片段。"""
    if role == "eq":
        return "="
    if role == "minus":
        return "-"
    if role == "plus":
        return "+"
    # 小数点和逗号天生就矮, 很容易被基线判定误当成下标, 于是 0.5 变成
    # 0_{.}5。标点永远按基线输出。
    if role in ("sub", "sup") and ch in ".,":
        return ch
    if role == "sup":
        return _SUP.get(ch, "^{" + _escape(ch) + "}")
    if role == "sub":
        return _SUB.get(ch, "_{" + _escape(ch) + "}")
    if ch in _NARY:
        return _NARY[ch]
    if ch in _ESC:
        return _ESC[ch]
    # 括号原样交给 latex2mathml: 它会标成 fence, XSLT/兜底转换器再包成
    # OMML 的 m:d(可随分数拉伸), 手工拼 \left( \right) 反而配对不上
    return _escape(ch)


def _escape(ch):
    if ch in _ESC:
        return _ESC[ch]
    if ch in "{}":
        return "\\" + ch
    return ch


def _frac_latex(left, bar, right):
    """分数线左侧/右侧的笔画 → \\frac{分子}{分母}; 没有就退化成线性拼接。"""
    bar_top, bar_bot = bar["rect"].y0, bar["rect"].y1
    mid = (bar_top + bar_bot) / 2

    def pick(gs):
        up = [g for g in gs if g["rect"].y1 <= mid + 0.5]
        dn = [g for g in gs if g["rect"].y0 >= mid - 0.5]
        midg = [g for g in gs if g not in up and g not in dn]
        return up, dn, midg

    if not left or not right:
        return None
    lu, ld, lm = pick(left)
    ru, rd, rm = pick(right)
    if not lu or not ld or not ru or not rd:
        return None
    num = "".join(_tok(g["ch"], "base") for g in sorted(lu + rm, key=lambda g: g["rect"].x0))
    den = "".join(_tok(g["ch"], "base") for g in sorted(ld, key=lambda g: g["rect"].x0))
    lpre = "".join(_tok(g["ch"], "base") for g in sorted(lm, key=lambda g: g["rect"].x0))
    rpre = "".join(_tok(g["ch"], "base") for g in sorted(rm, key=lambda g: g["rect"].x0))
    return lpre + r"\frac{" + num + "}{" + den + "}" + rpre


def assemble_latex(glyphs):
    """按 x 顺序 + 角色标签拼出 LaTeX(含等号/分数线/减号的几何还原)。"""
    if not glyphs:
        return ""
    _classify(glyphs)
    rules = [g for g in glyphs if g["role"] == "rule"]
    bars = [g for g in glyphs if g["role"] == "bar"]
    shapes = [g for g in glyphs if g["role"] not in ("rule", "bar")]

    # 横向直线按 x 区间归组: 同区间 2 条 = 等号, 1 条且上下都有内容 = 分数线
    groups = []
    for r in sorted((g for g in rules if not g.get("vline")),
                    key=lambda g: g["rect"].x0):
        for grp in groups:
            if abs(grp[0]["rect"].x0 - r["rect"].x0) < 2.5 \
                    and abs(grp[0]["rect"].x1 - r["rect"].x1) < 2.5:
                grp.append(r)
                break
        else:
            groups.append([r])
    h_ref = _median([g["rect"].height for g in shapes]) or 1.0
    med_w = _median([g["rect"].width for g in shapes]) or 1.0
    # 加号的竖笔画比横笔画窄约 3pt, 按 x 区间根本配不上, 只能靠几何认。
    # 注意竖笔画在本 PDF 里是**零宽描边**(w=0), 高度≈0.99×横线宽度(≈1em),
    # 所以判据必须相对**横线自身**而不是相对字高——字高是 x 字高(0.45em),
    # 量纲差一倍, 用它当基准会把真加号全滤掉。
    vlines = [g for g in rules if g.get("vline")]
    used_v = set()
    for grp in groups:
        grp.sort(key=lambda g: g["rect"].y0)
        hlines = grp
        crossed = []
        for h0 in hlines:
            b = h0["rect"]
            bcx, bcy = (b.x0 + b.x1) / 2, (b.y0 + b.y1) / 2
            for v in vlines:
                if id(v) in used_v:
                    continue
                vb = v["rect"]
                vcx, vcy = (vb.x0 + vb.x1) / 2, (vb.y0 + vb.y1) / 2
                if (abs(vcx - bcx) <= 3.2 and vb.y0 < b.y0 and vb.y1 > b.y1):
                    crossed.append(v)
                    used_v.add(id(v))
        if len(hlines) >= 2:
            gap = hlines[1]["rect"].y0 - hlines[0]["rect"].y1
            if 0.10 * h_ref < gap < 1.0 * h_ref:
                hlines[0]["role"] = "plus" if crossed else "eq"
                for extra in hlines[1:]:
                    extra["role"] = "drop"
                continue
        if len(crossed) == 1 and len(hlines) == 1:
            hlines[0]["role"] = "plus"
            continue
        for h0 in hlines:
            b = h0["rect"]
            # 分数线: 必须横跨分子分母, 且比普通字形明显宽
            span = [g for g in shapes
                    if g["rect"].x0 >= b.x0 - 2.0 and g["rect"].x1 <= b.x1 + 2.0]
            above = [g for g in span if g["rect"].y1 <= b.y0 + 0.6]
            below = [g for g in span if g["rect"].y0 >= b.y1 - 0.6]
            if above and below and b.width >= med_w * 1.4:
                h0["role"] = "bar"
            else:
                h0["role"] = "minus"

    shapes = [g for g in glyphs
              if g["role"] in ("base", "sup", "sub", "eq", "minus", "plus")]
    bars = [g for g in glyphs if g["role"] == "bar"]

    if len(bars) == 1:
        bar = max(bars, key=lambda g: g["rect"].width)
        bx0, bx1 = bar["rect"].x0, bar["rect"].x1
        left = [g for g in shapes if g["role"] in ("base", "sup", "sub", "minus", "plus")
                and g["rect"].x1 <= bx0 + 1.5]
        right = [g for g in shapes if g["role"] in ("base", "sup", "sub", "minus", "plus")
                 and g["rect"].x0 >= bx1 - 1.5]
        inside = [g for g in shapes
                  if g["role"] in ("base", "sup", "sub", "minus", "plus")
                  and g not in left and g not in right]
        if not inside and left and right:
            frac = _frac_latex(left, bar, right)
            if frac:
                return " " + frac + " "

    # 逐字形拼装。n-ary 算子(∑/∏/∫)后面紧跟的上下标是它的**上下限**,
    # 不是独立字形——\sum 后面那个小 k 属于 \sum_k, 不属于后面的表达式。
    out = []
    after_nary = False
    for g in sorted(shapes, key=lambda g: (round(g["rect"].x0, 1), g["rect"].y0)):
        if g["role"] in ("base", "sup", "sub") and not g["ch"]:
            after_nary = False
            continue          # 没认出来的字形, 拼上去只会变成 ^{} 这种空壳
        tok = _tok(g["ch"], g["role"])
        if after_nary and g["role"] in ("sub", "sup"):
            out.append(("_{" if g["role"] == "sub" else "^{") + tok + "}")
            after_nary = False
            continue
        out.append(tok)
        if tok in _NARY.values():
            # 后面没挂上下限时必须留空格: 裸 "\sum" 紧跟字母会被解析成
            # 未知命令 \sumi, 原样吐进 OMML, Word 里就显示成 "\sumi=..."
            out.append(" ")
            after_nary = True
        else:
            after_nary = False
    s = "".join(out)
    s = s.replace("__", "_").replace("^^", "^")
    return s.strip()


# =====================================================================
# 5. 对外
# =====================================================================
def available():
    return len(reference_bank()) > 0


def recognize_page_formulas(page, boxes, min_conf=0.35):
    """对一批公式框逐条识别, 返回 [(latex, conf, margin)]。"""
    res = []
    for b in boxes:
        r = recognize(page, b)
        res.append((r["latex"], r["confidence"], r["margin"]) if r else (None, 0.0, 0.0))
    return res
