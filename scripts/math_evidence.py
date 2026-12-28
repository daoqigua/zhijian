# -*- coding: utf-8 -*-
"""数学区域证据链 → LaTeX(公式裁图 → 原生 OMML 的判定器)。

思想来源: ToolKnit pdf-to-word 调研(ToolKnit技术调研-可学思想清单.md 思想 A)
—— 单一几何特征(细横线)不可靠, 多条独立证据同时成立时误判率骤降。

分数线五重证据(全过才认定为分数):
  ①横线上方与下方都各有文字(分子/分母非空)
  ②两组文字都落在横线 x 范围内(±0.6×字号 容差)
  ③两组文字各自居中于横线(中心偏差 ≤ 0.55×字号)
  ④无竖笔画穿越横线(穿越竖线=表格竖规则或括号)
  ⑤两侧合计含数学特征(字母/数字 —— 纯标点不算)

保守性契约: 任何一步不确定(未知字符/多线嵌套/span 未全消费)→ 返回 None,
调用方回落裁图 —— 本模块"只增不坏"。

v1 范围: 恰好一条分数线的区域(原生转换); 零线区域走上下标链(纯行内
上/下标); ≥2 条线(嵌套/并列分数)→ None, 后续版本再放开。

输入 span 契约: {text, x0, y0, x1, y1, size, base}(base=基线 y, 取
origin[1] 或 y1)。返回 LaTeX 由 build_docx._omml_para / _omml_inline
转 OMML, 转换失败自动回落裁图(双重保险)。
"""
import re

# --- 符号映射(只收 latex2mathml 消化得了的, 探针实测子集) ---
_SYM = {
    '−': '-',
    '−': '-',
    '∼': '\\sim',
    '∽': '\\backsim',
    '≅': '\\cong',
    '≡': '\\equiv',
    '≍': '\\asymp',
    '∥': '\\parallel',
    '⊥': '\\perp',
    '∠': '\\angle',
    '∇': '\\nabla',
    '∂': '\\partial',
    '∅': '\\emptyset',
    '∀': '\\forall',
    '∃': '\\exists',
    '⊂': '\\subset',
    '⊃': '\\supset',
    '⊆': '\\subseteq',
    '⊇': '\\supseteq',
    '∗': '\\ast',
    '∘': '\\circ',
    '•': '\\bullet',
    '⇔': '\\Leftrightarrow',
    '←': '\\leftarrow',
    '→': '\\to',
    '↑': '\\uparrow',
    '↓': '\\downarrow',
    'ℓ': '\\ell',
    '′': "'",
    '″': "''",
    '⋯': '\\cdots',
    '…': '\\ldots',
    '°': '^{\\circ}',
    'ϑ': '\\vartheta',
    'ϕ': '\\phi',
    'ϖ': '\\varpi',
    'ϱ': '\\varrho',
    'ς': '\\varsigma',
    'υ': '\\upsilon',
    'ν': '\\nu',
    'ψ': '\\psi',
    'χ': '\\chi',
    'ι': '\\iota',
    'κ': '\\kappa',
    'ζ': '\\zeta',
    'Ξ': '\\Xi',
    'Υ': '\\Upsilon',
    'Ψ': '\\Psi',
    '∑': '\\sum',
    '∏': '\\prod',
    '∫': '\\int',
    '∬': '\\iint',
    '∞': '\\infty',
    '±': '\\pm',
    '∓': '\\mp',
    '×': '\\times',
    '÷': '\\div',
    '≤': '\\le',
    '≥': '\\ge',
    '≈': '\\approx',
    '≠': '\\ne',
    '∈': '\\in',
    'α': '\\alpha',
    'β': '\\beta',
    'γ': '\\gamma',
    'δ': '\\delta',
    'ε': '\\varepsilon',
    'θ': '\\theta',
    'λ': '\\lambda',
    'μ': '\\mu',
    'µ': '\\mu',
    'π': '\\pi',
    'ρ': '\\rho',
    'σ': '\\sigma',
    'τ': '\\tau',
    'φ': '\\phi',
    'ω': '\\omega',
    'η': '\\eta',
    'ξ': '\\xi',
    'Γ': '\\Gamma',
    'Δ': '\\Delta',
    'Θ': '\\Theta',
    'Λ': '\\Lambda',
    'Π': '\\Pi',
    'Σ': '\\Sigma',
    'Φ': '\\Phi',
    'Ω': '\\Omega',
}
_SUP = {"²": "^{2}", "³": "^{3}", "¹": "^{1}", "⁴": "^{4}", "ⁿ": "^{n}",
        "″": "''"}
_SUB = {c: "_{%s}" % d for c, d in zip("₀₁₂₃₄₅₆₇₈₉", "0123456789")}

# 直接透传的字符(数字/字母/常见成对符号与标点)
_PASSTHROUGH = set(
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    ".,+=()[]<>:;'\"!?/| \t")
# LaTeX 保留字符 → 转义(latex2mathml 能消化这些转义, 探针实测)
_ESCAPE = {"%": r"\%", "&": r"\&", "#": r"\#"}
# 拿不准的字符 → None(回落裁图): ^ _ { } ~ \ 和一切未列出的符号


def _base(s):
    return s.get("base") or s["y1"]


def _cx(s):
    return (s["x0"] + s["x1"]) / 2.0


def _term(s):
    """单个 span → LaTeX 文本; 含拿不准的字符 → None。"""
    out = []
    for ch in s["text"]:
        if ch in _SYM:
            out.append(_SYM[ch])
        elif ch in _SUP:
            out.append(_SUP[ch])
        elif ch in _SUB:
            out.append(_SUB[ch])
        elif ch in _ESCAPE:
            out.append(_ESCAPE[ch])
        elif ch in _PASSTHROUGH:
            out.append(ch)
        else:
            return None
    return "".join(out) or None


def thin_strokes(page, bbox):
    """bbox 内的细笔画 → (bars, vsegs)。
    bars: [(y, x0, x1)] 水平细线; vsegs: [(x, y0, y1)] 竖直细线。"""
    bx0, by0, bx1, by1 = bbox
    bars, vsegs = [], []

    def _in(v, lo, hi, tol=2.0):
        return lo - tol <= v <= hi + tol

    for d in page.get_drawings():
        for it in d["items"]:
            if it[0] == "re":
                r = it[1]
                if r.height <= 2.5 and r.width >= 5 \
                        and _in((r.x0 + r.x1) / 2, bx0, bx1) \
                        and _in(r.y0 + r.height / 2, by0, by1):
                    # 杆常常比文字略宽(两端各伸出 2~8pt), 用中心点判据,
                    # 两端点判据会把杆扔掉(实测 260 > 文字右缘 252+2)
                    bars.append((r.y0 + r.height / 2, r.x0, r.x1))
                elif r.width <= 2.5 and r.height >= 4 \
                        and _in(r.x0 + r.width / 2, bx0, bx1) \
                        and _in(r.y0, by0, by1) and _in(r.y1, by0, by1):
                    vsegs.append((r.x0 + r.width / 2, r.y0, r.y1))
            elif it[0] == "l":
                p1, p2 = it[1], it[2]
                if abs(p1.y - p2.y) <= 1.5 and abs(p1.x - p2.x) >= 5 \
                        and _in((p1.y + p2.y) / 2, by0, by1) \
                        and _in((p1.x + p2.x) / 2, bx0, bx1):
                    bars.append(((p1.y + p2.y) / 2,
                                 min(p1.x, p2.x), max(p1.x, p2.x)))
                elif abs(p1.x - p2.x) <= 1.5 and abs(p1.y - p2.y) >= 4 \
                        and _in((p1.x + p2.x) / 2, bx0, bx1) \
                        and _in(min(p1.y, p2.y), by0, by1) \
                        and _in(max(p1.y, p2.y), by0, by1):
                    vsegs.append(((p1.x + p2.x) / 2,
                                  min(p1.y, p2.y), max(p1.y, p2.y)))
    # 同一条线可能被 re 和 l 双重提取: y 相近且 x 范围重叠的 bar 去重
    dedup = []
    for b in sorted(bars):
        if dedup and abs(b[0] - dedup[-1][0]) <= 1.5 \
                and b[1] <= dedup[-1][2] and b[2] >= dedup[-1][1]:
            py, px0, px1 = dedup[-1]
            dedup[-1] = (min(py, b[0]), min(px0, b[1]), max(px1, b[2]))
        else:
            dedup.append(list(b))
    return [tuple(b) for b in dedup], vsegs


def _seq(spans):
    """一行内按 x 排序的 span 序列 → LaTeX(含上下标链); 不确定 → None。

    空格规则(数学模式): 只在**两个拉丁字母**之间补词间空格(sin x 这类),
    其余间隙是排版字距不补 —— LaTeX 数学模式里空格不影响渲染,
    "y=" 与 "y =" 等价。CJK 已在入口被拒。"""
    if not spans:
        return None
    seq = sorted(spans, key=_cx)
    out = []
    prev = None
    i = 0
    while i < len(seq):
        m = seq[i]
        ms = max(float(m["size"]), 1.0)
        mb = _base(m)
        if (prev is not None and m["x0"] - prev["x1"] > 0.15 * ms
                and re.search(r"[A-Za-z]$", prev["text"].strip())
                and re.match(r"[A-Za-z]", m["text"].strip())):
            out.append(" ")
        sup, sub = [], []
        j = i + 1
        while j < len(seq):
            s = seq[j]
            if s["size"] > ms * 0.78:
                break
            if _cx(s) > m["x1"] + ms * 0.7:
                break
            db = _base(s) - mb
            if -0.85 * ms <= db < -0.10 * ms:
                sup.append(s)
            elif 0.10 * ms <= db <= 0.95 * ms:
                sub.append(s)
            else:
                break
            j += 1
        t = _term(m)
        if t is None:
            return None
        # 控制序列后跟字母必须补空格: \sim + sin → "\sim sin",
        # 直接连写会被 latex2mathml 当成未知命令 \simsin(实测)
        if out and re.search(r"\\[A-Za-z]+$", out[-1]) \
                and re.match(r"[A-Za-z]", t):
            out.append(" ")
        out.append(t)
        last = m
        if sup or sub:
            for grp, op in ((sup, "^"), (sub, "_")):
                if not grp:
                    continue
                parts = [_term(s) for s in sorted(grp, key=_cx)]
                if any(p is None for p in parts):
                    return None
                out.append(op + "{" + "".join(parts) + "}")
                last = grp[-1]
        prev = last
        i = j if j > i else i + 1
    latex = "".join(out)
    return latex if latex.strip() else None


def _fraction(spans, bar, vsegs):
    """单条分数线的五重证据。全过 → (latex, 剩余 span); 任一不过 → None。"""
    y, bx0, bx1 = bar
    msz = max((s["size"] for s in spans), default=10.0)
    above, below, sides = [], [], []
    for s in spans:
        cxs = _cx(s)
        within_x = bx0 - 0.6 * s["size"] <= cxs <= bx1 + 0.6 * s["size"]
        if s["y1"] <= y + 0.2 * s["size"] + 0.5 and within_x:
            above.append(s)
        elif s["y0"] >= y - 0.2 * s["size"] - 0.5 and within_x:
            below.append(s)
        else:
            sides.append(s)
    if not above or not below:
        return None
    # 证据③: 两组各自居中
    msz = max(s["size"] for s in above + below)
    bcx = (bx0 + bx1) / 2
    for grp in (above, below):
        if abs(sum(_cx(s) for s in grp) / len(grp) - bcx) > 0.55 * msz:
            return None
    # 证据④: 无竖笔画穿越
    for vx, vy0, vy1 in vsegs:
        if bx0 + 1 < vx < bx1 - 1 and vy0 < y - 1 and vy1 > y + 1:
            return None
    # 证据⑤: 含数学特征
    if not re.search(r"[0-9A-Za-z]",
                     "".join(s["text"] for s in above + below)):
        return None
    num = _seq(above)
    den = _seq(below)
    if num is None or den is None:
        return None
    # 剩余 span 必须严格在横线左右两侧(竖跨横线的 = 结构不确定)
    left, right = [], []
    for s in sides:
        if s["y0"] < y < s["y1"] and bx0 <= _cx(s) <= bx1:
            return None
        (left if _cx(s) < bcx else right).append(s)
    ltx = _seq(left) if left else ""
    rtx = _seq(right) if right else ""
    if ltx is None or rtx is None:
        return None
    # 分数与左侧直接衔接(= 号后不加空格), 右侧留空格(LaTeX 渲染等价)
    return ltx + "\\frac{" + num + "}{" + den + "}" + \
        ((" " + rtx) if rtx else ""), sides


def region_latex(spans, page, bbox):
    """证据链入口。spans: 页面行 span 子集(契约见文件头); page: fitz 页;
    bbox: 数学区域 (x0,y0,x1,y1)。返回 LaTeX 或 None(回落裁图)。

    v1 保守范围: 恰好一条分数线的区域(五重证据 → \\frac);
    零线区域走上下标链; ≥2 条线(嵌套/并列分数)→ None 保持裁图。"""
    if not spans or len(spans) > 300:
        return None
    norm = []
    for s in spans:
        bb = s.get("bbox") or (s["x0"], s["y0"], s["x1"], s["y1"])
        base = s.get("base")
        if base is None:
            org = s.get("origin")
            base = org[1] if org else bb[3]
        cxs = (bb[0] + bb[2]) / 2.0
        cys = (bb[1] + bb[3]) / 2.0
        if bbox[0] - 2 <= cxs <= bbox[2] + 2 and bbox[1] - 2 <= cys <= bbox[3] + 2:
            norm.append({"text": s["text"], "x0": bb[0], "y0": bb[1],
                         "x1": bb[2], "y1": bb[3],
                         "size": float(s.get("size") or 10), "base": base})
    spans = norm
    mspans = spans
    if len(mspans) < 2:
        return None
    text_all = "".join(s["text"] for s in mspans)
    if not re.search(r"[0-9A-Za-z]", text_all):
        return None
    if re.search(r"[\u4e00-\u9fff]", text_all):
        return None
    bars, vsegs = thin_strokes(page, bbox)
    if len(bars) >= 2:
        return None                     # 嵌套/并列分数: v1 不做, 保持裁图
    if not bars:
        return _seq(mspans)             # 纯行内上下标/符号链
    res = _fraction(mspans, bars[0], vsegs)
    if res is None:
        return None
    latex, _sides = res
    return latex if latex.strip() else None
