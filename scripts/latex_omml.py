"""LaTeX -> OMML(Word 原生可编辑公式)。

为什么要这一层: PDF 里的显示公式是矢量轮廓(Word 导出时被"转为路径"),
文本层取不到, 只能先 OCR 回 LaTeX。LaTeX 本身不是 Word 能渲染的东西,
必须转成 OMML(Office Math Markup Language)——这是 Word 2007+ 的
**原生公式格式**, 插进 document.xml 后双击即可编辑, 能进公式编辑器,
不是图片。

链路:
    LaTeX --latex2mathml--> MathML --XSLT--> m:oMath
两条 MathML->OMML 实现, 按可用性自动选择:
  1. Office 自带 MML2OMML.XSL(最权威, 覆盖最全)
  2. 本文件内置的纯 Python 转换器(无 Office 环境兜底)

任何一环不可用都返回 None, 由调用方回落到"公式裁图"路线 ——
公式可编辑是加分项, 不能因此让整个转换失败。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

M_NS = "http://schemas.openxmlformats.org/officeDocument/2006/math"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
MATH_FONT = "Cambria Math"

# LaTeX 包裹环境 -> 需要剥掉的外壳。align/aligned 一行的 \\ & 另行处理。
_ENVS = ("equation", "equation*", "align", "align*", "aligned", "alignat",
         "alignat*", "gather", "gather*", "gathered", "displaymath",
         "eqnarray", "eqnarray*", "multline", "multline*", "split")
_ENV_RE = re.compile(
    r"\\begin\{(?:" + "|".join(re.escape(e) for e in _ENVS) + r")\}(.*?)"
    r"\\end\{(?:" + "|".join(re.escape(e) for e in _ENVS) + r")\}", re.S)
_LABEL_RE = re.compile(r"\\(label|nonumber|notag|index|vcenter)\s*(\{[^}]*\}|\*)")
_TAG_RE = re.compile(r"\\tag\s*(\{[^}]*\}|\*)")
_GRAPHIC_RE = re.compile(r"\\includegraphics\s*(\{[^}]*\}|\[[^\]]*\])")
# 矩阵/分段函数环境: 其中的 & \\ 是行列分隔符, 不能按 align 拆行处理
_MATRIX_RE = re.compile(
    r"\\begin\{(?:\w{0,3}(?:matrix|array|cases|alignedat|dcases|rcases)\*?)\}")


# =====================================================================
# 1. LaTeX 清洗
# =====================================================================
def sanitize(latex):
    """把 OCR 出来的 LaTeX 收拾成 latex2mathml 能吃的形式。

    OCR 引擎的原始输出带一堆环境外壳和分隔符, 直接喂给转换器必然报错。
    """
    if not latex:
        return ""
    s = str(latex).strip()
    s = s.replace("\r\n", "\n").replace("\r", "\n")
    # 图片/未知命令说明 OCR 结果不可用
    if _GRAPHIC_RE.search(s) or "\\begin{tikzpicture}" in s:
        return ""
    for _ in range(4):                       # 环境可能嵌套
        s2 = _ENV_RE.sub(lambda m: m.group(1), s)
        if s2 == s:
            break
        s = s2
    s = _LABEL_RE.sub("", s)
    s = _TAG_RE.sub("", s)
    # 行分隔符 \\ 必须先保护: 下面的 "\ "→空格 清理会把 \\ 吃掉一个反斜杠,
    # 导致 align 多行公式被并成一行(实测踩过)。
    sep = "\x00rowsep\x00"
    s = s.replace("\\\\", sep)
    s = s.replace("\\!", "").replace("\\,", " ").replace("\\;", " ")
    s = s.replace("\\:", " ").replace("\\ ", " ")
    s = re.sub(r"\\displaystyle|\\textstyle|\\limits|\\nolimits", "", s)
    # 缩进换行一律当空格(真正的行分隔由 split_rows 提前抽走)
    s = s.replace("\n", " ")
    s = s.strip()
    for a, b in (("$$", ""), ("\\[", ""), ("\\]", ""), ("\\(", ""), ("\\)", "")):
        s = s.replace(a, b)
    while len(s) > 1 and s[0] == "$" and s[-1] == "$":
        s = s[1:-1]
    s = s.replace("$", "")                  # 残留的行内标记
    s = re.sub(r"\s{2,}", " ", s).strip()
    return s.replace(sep, "\\\\")


def split_rows(latex):
    """把 align 环境的多个公式行拆成独立公式(每行一条)。

    `\\` 换行 + `&` 对齐符是 align 专有的, 不拆的话转换器会当成一坨
    乱码, 拆开后每行各自成为一个居中公式段落, 视觉上与原 PDF 一致。
    但矩阵/分段函数环境里的 `&` 是**列**分隔符、`\\` 是**行**分隔符,
    必须整体保留, 否则 pmatrix 会被压成一行。
    """
    s = latex.strip()
    if not s:
        return []
    if _MATRIX_RE.search(s):
        return [s]
    parts = re.split(r"\\\\(?:\s*\[[^\]]*\])?", s)
    rows = []
    for part in parts:
        part = part.replace("&", " ").strip()
        part = re.sub(r"\s{2,}", " ", part)
        if part:
            rows.append(part)
    return rows or [s]


def looks_usable(latex, trusted=False):
    """LaTeX 是否值得写进 Word。宁可回落图片也不要写垃圾。

    trusted=True 用于**人工/模型看图确认过**的转写(转写清单)。下面两条
    "至少两个字符""必须含字母"是给 OCR 输出写的防护 —— OCR 吐一个字符
    基本是噪声; 但转写里 `I`、`j`、`t` 就是正文里一个正当的变量,
    `2^{5}` 也是完整公式, 拿这两条去卡会把它们全判废(实测行内公式
    有 1/4 是单字母)。
    """
    if not latex or len(latex) > 2000:
        return False
    s = latex.strip()
    if not s:
        return False
    if s.lower() in ("unk", "unknown", "none", "null"):
        return False
    if trusted:
        return s.count("{") - s.count("}") <= 1 \
            and s.count("}") - s.count("{") <= 1
    if len(s) < 2:
        return False
    if not re.search(r"[A-Za-z0-9\\]", s):        # 纯符号/空白没意义
        return False
    # OCR 常见的失败输出
    if s.lower() in ("unk", "unknown", "none", "null"):
        return False
    if not re.search(r"[A-Za-z\\]", s):           # 至少得有个字母或命令
        return False
    # 花括号严重不配平 = 转换必然失败
    return s.count("{") - s.count("}") <= 1 and s.count("}") - s.count("{") <= 1


# =====================================================================
# 2. MathML -> OMML
# =====================================================================
_XSLT_CANDIDATES = (
    r"C:\Program Files\Microsoft Office\root\Office16\MML2OMML.XSL",
    r"C:\Program Files (x86)\Microsoft Office\root\Office16\MML2OMML.XSL",
    r"C:\Program Files\Microsoft Office\Office16\MML2OMML.XSL",
    r"C:\Program Files (x86)\Microsoft Office\Office15\MML2OMML.XSL",
    r"C:\Program Files\Microsoft Office\Office15\MML2OMML.XSL",
)
_transformer = None
_transformer_loaded = False


def _find_xslt():
    env = os.environ.get("PDF2DOCX_MML2OMML")
    if env and Path(env).is_file():
        return env
    for p in _XSLT_CANDIDATES:
        if Path(p).is_file():
            return p
    for root in ("C:/Program Files/Microsoft Office", "C:/Program Files (x86)/Microsoft Office"):
        rp = Path(root)
        if rp.is_dir():
            hit = sorted(rp.rglob("MML2OMML.XSL"))
            if hit:
                return str(hit[0])
    return None


def _xslt_transformer():
    """加载并缓存 Office 的 XSLT(进程内复用, 只读安全)。"""
    global _transformer, _transformer_loaded
    if _transformer_loaded:
        return _transformer
    _transformer_loaded = True
    path = _find_xslt()
    if not path:
        return None
    try:
        from lxml import etree
        _transformer = etree.XSLT(etree.parse(path))
    except Exception:
        _transformer = None
    return _transformer


# --- 兜底转换器 --------------------------------------------------------
_MATHNS = "{http://www.w3.org/1998/Math/MathML}"
_NARY_CHR = {
    "\u2211": "\u2211",  # 求和
    "\u220f": "\u220f",  # 连乘
    "\u2210": "\u2210",  # 副重积分
    "\u222b": "\u222b",  # 积分
    "\u222e": "\u222e",  # 环路积分
    "\u222c": "\u222c",
    "\u222d": "\u222d",
    "\u22c3": "\u22c3",  # 大并
    "\u22c2": "\u22c2",  # 大交
    "\u2a01": "\u2a01",  # 大圈加
    "\u2a02": "\u2a02",  # 大圈乘
    "\u2a00": "\u2a00",
}


def _nary_char(node):
    """MathML 节点是否是 n-ary 大算子, 是则返回算子字符。"""
    if node is None or node.tag != _MATHNS + "mo":
        return None
    txt = "".join(node.itertext()).strip()
    return _NARY_CHR.get(txt)


def _nary(chr_, body, sub, sup, sub_hide=True, sup_hide=True, lim_loc="undOvr"):
    el = _el("nary")
    pr = _el("naryPr")
    _val(pr, "chr", chr_)
    _val(pr, "limLoc", lim_loc)
    _val(pr, "grow", "1")
    _val(pr, "subHide", "on" if sub_hide else "off")
    _val(pr, "supHide", "on" if sup_hide else "off")
    el.append(pr)
    _ctrl(pr)
    el.append(_container("sub", sub))
    el.append(_container("sup", sup))
    el.append(_container("e", body))
    return el


def _fence_mo(node):
    """是否是 \\left( \\right) 造出来的定界 mo。

    文本可以为空 —— `\\right.` 展开后就是一个空 mo, 代表"不可见定界符",
    这时必须照样识别, 否则整个左花括号会被丢掉。
    """
    return (node is not None and node.tag == _MATHNS + "mo"
            and node.get("fence") == "true")


def _delimited(node):
    """把 [定界符, 内容..., 定界符] 的 mrow 转成 OMML 的 m:d。

    不做这步的话 \\left( \\frac{a}{b} \\right) 的括号会被当成普通字符,
    在 Word 里既不随分数拉伸、也删不掉。
    """
    kids = list(node)
    if len(kids) < 3:
        return None
    if not _fence_mo(kids[0]) or kids[0].get("form") != "prefix":
        return None
    if not _fence_mo(kids[-1]) or kids[-1].get("form") != "postfix":
        return None
    beg = "".join(kids[0].itertext()).strip()
    end = "".join(kids[-1].itertext()).strip()
    inner = _merge([_convert_mml(c) for c in kids[1:-1]])
    if len(inner) == 0:
        return None
    el = _el("d")
    pr = _el("dPr")
    _val(pr, "begChr", beg)
    _val(pr, "endChr", end)
    _val(pr, "grow", "1")
    el.append(pr)
    _ctrl(pr)
    el.append(_container("e", inner))
    return el


def _el(tag, nsmap=None):
    from lxml import etree
    return etree.Element("{%s}%s" % (M_NS, tag), nsmap=nsmap or None)


def _val(parent, tag, value):
    c = _el(tag)
    c.set("{%s}val" % M_NS, value)
    parent.append(c)
    return c


def _run(text, upright=False):
    r = _el("r")
    if upright:
        rpr = _el("rPr")
        rpr.append(_el("nor"))
        r.append(rpr)
    t = _el("t")
    t.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    t.text = text
    r.append(t)
    return r


def _container(tag, *children, **kw):
    """OMML 的 m:num/m:den/m:e/m:sub/m:sup/m:lim 统一按单子元素展开。"""
    e = _el(tag)
    for c in children:
        if c is not None:
            e.append(c)
    return e


def _convert_mml(node):
    """MathML 元素 -> OMML 元素(纯 Python 兜底实现, 覆盖 LaTeX 常见输出)。"""
    tag = node.tag
    if not isinstance(tag, str) or not tag.startswith(_MATHNS):
        return None
    name = tag[len(_MATHNS):]

    if name in ("math", "mrow", "mpadded", "mstyle", "semantics", "annotation"):
        d = _delimited(node)
        if d is not None:
            return d
        kids = [_convert_mml(c) for c in node]
        return _merge([k for k in kids if k is not None])
    if name == "mi":
        return _run(node.text or "")
    if name == "mn":
        return _run(node.text or "")
    if name == "mo":
        txt = "".join(node.itertext()) or (node.text or "")
        return _run(txt)
    if name == "mtext":
        return _run("".join(node.itertext()) or (node.text or ""), upright=True)
    if name == "mspace":
        return _run(" ")
    if name in ("msub", "msup", "msubsup"):
        base = node[0] if len(node) > 0 else None
        sub = node[1] if len(node) > 1 else None
        sup = node[2] if len(node) > 2 else None
        e = _convert_mml(base) if base is not None else _run("")
        s = _convert_mml(sub) if sub is not None else None
        u = _convert_mml(sup) if sup is not None else None
        big = _nary_char(base)
        if big:
            # 大算子(∑∏∫⋃⋂⨁)带上下限 → OMML 的 nary, 才是 Word 原生的
            # 积分/求和对象; 落成 sSubSup 的话 Word 不会认成 n-ary 公式。
            return _nary(big, e, s, u,
                         sub_hide=(name != "msub"), sup_hide=(name != "msup"))
        if name == "msub":
            el = _el("sSub"); pr = _el("sSubPr"); el.append(pr); _ctrl(pr)
            el.append(_container("e", e)); el.append(_container("sub", s))
        elif name == "msup":
            el = _el("sSup"); pr = _el("sSupPr"); el.append(pr); _ctrl(pr)
            el.append(_container("e", e)); el.append(_container("sup", u))
        else:
            el = _el("sSubSup"); pr = _el("sSubSupPr"); el.append(pr); _ctrl(pr)
            el.append(_container("e", e))
            el.append(_container("sub", s)); el.append(_container("sup", u))
        return el
    if name in ("munder", "mover", "munderover"):
        base = node[0] if len(node) > 0 else None
        under = node[1] if len(node) > 1 else None
        over = node[2] if len(node) > 2 else None
        e = _convert_mml(base) if base is not None else _run("")
        u = _convert_mml(under) if under is not None else None
        o = _convert_mml(over) if over is not None else None
        big = _nary_char(base)
        if big:
            return _nary(big, e, u, o,
                         sub_hide=(name == "mover"), sup_hide=(name == "munder"),
                         lim_loc="undOvr")
        if name == "munder":
            el = _el("limLow"); pr = _el("limLowPr"); el.append(pr); _ctrl(pr)
            el.append(_container("e", e)); el.append(_container("lim", u))
        elif name == "mover":
            el = _el("limUpp"); pr = _el("limUppPr"); el.append(pr); _ctrl(pr)
            el.append(_container("e", e)); el.append(_container("lim", o))
        else:
            el = _el("undOvr"); pr = _el("undOvrPr"); el.append(pr); _ctrl(pr)
            el.append(_container("e", e))
            el.append(_container("sub", u)); el.append(_container("sup", o))
        return el
    if name == "msqrt":
        e = _merge([_convert_mml(c) for c in node])
        el = _el("rad"); pr = _el("radPr"); _val(pr, "degHide", "1"); el.append(pr); _ctrl(pr)
        el.append(_container("deg", None)); el.append(_container("e", e))
        return el
    if name == "mroot":
        e = _merge([_convert_mml(node[0])]) if len(node) > 0 else _run("")
        d = _merge([_convert_mml(node[1])]) if len(node) > 1 else None
        el = _el("rad"); pr = _el("radPr"); _val(pr, "degHide", "0"); el.append(pr); _ctrl(pr)
        el.append(_container("deg", d)); el.append(_container("e", e))
        return el
    if name == "mfrac":
        num = _merge([_convert_mml(node[0])]) if len(node) > 0 else _run("")
        den = _merge([_convert_mml(node[1])]) if len(node) > 1 else _run("")
        el = _el("f"); pr = _el("fPr"); _val(pr, "type", "bar"); el.append(pr); _ctrl(pr)
        el.append(_container("num", num)); el.append(_container("den", den))
        return el
    if name in ("mrow", "mfenced") or name == "mrow":
        return _merge([_convert_mml(c) for c in node])
    if name == "mfenced":                     # 走不到, mfenced 在上面已并入
        return _merge([_convert_mml(c) for c in node])
    if name in ("mtable", "matrix", "matrixrow"):
        el = _el("m"); pr = _el("mPr")
        mcs = _el("mcs"); mc = _el("mc"); mcpr = _el("mcPr")
        cnt = _el("count"); cnt.set("{%s}val" % M_NS, str(max(1, len(node))))
        mcpr.append(cnt); mcjc = _el("mcJc"); mcjc.set("{%s}val" % M_NS, "center")
        mcpr.append(mcjc); mc.append(mcpr); mcs.append(mc); pr.append(mcs); el.append(pr)
        rows = node if name != "matrixrow" else [node.getparent()]
        for tr in rows:
            if name == "matrixrow":
                tr = node.getparent()
            if tr is None or tr.tag != _MATHNS + "mtr":
                trs = [tr]
            else:
                trs = [tr]
            for r_ in trs:
                mr = _el("mr")
                for cell in r_:
                    ce = _merge([_convert_mml(cell)])
                    mr.append(_container("e", ce))
                el.append(mr)
        return el
    if name == "mtr":
        el = _el("mr")
        for cell in node:
            el.append(_container("e", _merge([_convert_mml(cell)])))
        return el
    if name == "mtd":
        return _merge([_convert_mml(c) for c in node])
    if name == "mphantom":
        return _merge([_convert_mml(c) for c in node])
    if name == "menclose":
        e = _merge([_convert_mml(c) for c in node])
        box = _el("e")
        pr = _el("ePr"); _val(pr, "chp", "solid"); box.append(pr)
        box.append(_container("e", e))
        return box
    if name == "mstyle":
        return _merge([_convert_mml(c) for c in node])
    # 未知标签: 退化成内容拼接, 至少不丢东西
    kids = [_convert_mml(c) for c in node]
    if kids:
        return _merge(kids)
    if node.text:
        return _run(node.text)
    return None


def _sub_pr(el, tag):                          # 兼容旧调用, 保留占位
    return el


def _ctrl(pr):
    """OMML 的 ctrlPr 指向段落属性, Word 靠它控制公式内文字的默认格式。"""
    from lxml import etree
    ctrl = _el("ctrlPr")
    rpr = etree.SubElement(ctrl, "{%s}rPr" % W_NS)
    fonts = etree.SubElement(rpr, "{%s}rFonts" % W_NS)
    for a in ("ascii", "hAnsi"):
        fonts.set("{%s}%s" % (W_NS, a), MATH_FONT)
    it = etree.SubElement(rpr, "{%s}i" % W_NS)
    it.set("{%s}val" % W_NS, "i")
    pr.append(ctrl)


def _merge(elements):
    """把一串 OMML 元素合并进一个新的 oMath。"""
    om = _el("oMath")
    for e in elements:
        if e is None:
            continue
        if e.tag == "{%s}oMath" % M_NS:
            for c in list(e):
                om.append(c)
        else:
            om.append(e)
    return om


def _mathml_to_omml_fallback(mathml):
    from lxml import etree
    root = etree.fromstring(mathml.encode("utf-8"))
    node = _convert_mml(root)
    if node is None or len(node) == 0:
        return None
    if node.tag != "{%s}oMath" % M_NS:
        node = _merge([node])
    return node


# =====================================================================
# 3. 对外接口
# =====================================================================
def _normalize_delimiters(omml):
    """把 m:d 的多个 m:e 合并成一个。

    MML2OMML.XSL 会把 \\left[..\\right] 里并列的 N 个项各放进一个 m:e, 而
    OMML 的 m:d 语义是"N 个槽位、槽位间用 sepChr 隔开"—— LibreOffice 导入
    7 个槽位时直接塌成空占位符(渲染成 ¿), 整段公式内容消失。围栏在 LaTeX
    里是一整块内容, 合并回单个 m:e 才是正确语义。

    XSL 产出的项间 `+` 是 m:d 的直接子元素(e 与 e 之间), 不合 schema,
    Word 是否显示全看心情——合并时把 e 拍平一层、夹在中间的 run 整体搬进
    第一个 m:e, 顺序不变。
    """
    from lxml import etree
    for d in omml.iter("{%s}d" % M_NS):
        es = d.findall("{%s}e" % M_NS)
        if len(es) <= 1:
            continue
        first = es[0]
        kids = list(d)
        for node in kids[kids.index(first) + 1:]:
            d.remove(node)
            if etree.QName(node).localname == "e":
                for child in list(node):
                    first.append(child)
            else:
                first.append(node)
    return omml


def _shrink_text_labels(omml, half_pts=12):
    """把 \\underbrace 下方 \\text{} 小字标注缩到 6.5pt。

    源 PDF 的标注约为正文字号的六成; 不缩的话 7 个标注会把目标函数撑到
    527pt, 超出版心 453pt, 公式整体溢出页边。只认 m:lim 里带 m:nor 的
    run(\\text{} 的产物)—— \\min_{\\eta} 这类正规上下限保持原字号。
    """
    from lxml import etree
    for lim in omml.iter("{%s}lim" % M_NS):
        for r in lim.findall("{%s}r" % M_NS):
            mrpr = r.find("{%s}rPr" % M_NS)
            if mrpr is None or mrpr.find("{%s}nor" % M_NS) is None:
                continue
            rpr = r.find("{%s}rPr" % W_NS)
            if rpr is None:
                rpr = etree.Element("{%s}rPr" % W_NS)
                r.insert(0, rpr)
            for tag in ("sz", "szCs"):
                n = rpr.find("{%s}%s" % (W_NS, tag))
                if n is None:
                    n = etree.SubElement(rpr, "{%s}%s" % (W_NS, tag))
                n.set("{%s}val" % W_NS, str(half_pts))
    return omml


def _ensure_math_font(omml):
    """给每个 m:r 补 Cambria Math 字体, 与 Word 自身输出一致。

    没有它公式在 Word 里会用正文西文字体渲染, 斜体/字重错位。
    """
    from lxml import etree
    for r in omml.iter("{%s}r" % M_NS):
        if r.find("{%s}rPr" % W_NS) is not None:
            continue
        rpr = etree.Element("{%s}rPr" % W_NS)
        fonts = etree.SubElement(rpr, "{%s}rFonts" % W_NS)
        for a in ("ascii", "hAnsi"):
            fonts.set("{%s}%s" % (W_NS, a), MATH_FONT)
        r.insert(0, rpr)
    return omml


def _no_leak(om):
    """latex2mathml 遇到不认识的控制序列会原样吐进 m:t, 出来的公式里就带一串
    字面量(比如 "\\sumi=...")。这种半成品宁可当成转换失败, 让调用方回落到
    裁图, 也不能写进正文冒充公式。"""
    if om is None:
        return None
    text = "".join(om.itertext())
    if "\\" in text or not text.strip():
        return None
    return om


def _regroup_fences(mathml):
    """把 "\\left[..\\right]" 的扁平 fence-mrow 重排成 [mo] [嵌套mrow] [mo]。

    latex2mathml 产出 <mrow><mo fence>["</mo>a<mo>+</mo>b<mo fence>]</mo></mrow>
    这种扁平结构, MML2OMML.XSL 会按非 mo 子元素切槽: N 个项变 N 个 m:e,
    中间的 mo 运算符(加号!)被整体丢掉, 公式从 a+b+c 变成 a b c。
    把两端 mo 之间的内容包进一个嵌套 mrow, XSL 就只切出一个槽位,
    加号原样保留, 括号仍是可拉伸的 m:d。
    """
    from lxml import etree
    MML = "http://www.w3.org/1998/Math/MathML"
    root = etree.fromstring(mathml.encode("utf-8"))
    for row in root.iter("{%s}mrow" % MML):
        kids = list(row)
        if len(kids) < 3:
            continue
        head, tail = kids[0], kids[-1]
        if head.tag != "{%s}mo" % MML or tail.tag != "{%s}mo" % MML:
            continue
        if head.get("fence") != "true" or head.get("form") != "prefix":
            continue
        if tail.get("fence") != "true" or tail.get("form") != "postfix":
            continue
        inner = etree.Element("{%s}mrow" % MML)
        for node in kids[1:-1]:
            row.remove(node)
            inner.append(node)
        row.insert(1, inner)          # 保持 [ 内容 ] 的顺序
    return etree.tostring(root, encoding="unicode")


def latex_to_omml(latex, trusted=False):
    """LaTeX 字符串 -> m:oMath 元素。失败返回 None。"""
    s = sanitize(latex)
    if not looks_usable(s, trusted=trusted):
        return None
    try:
        import latex2mathml.converter as conv
        mathml = conv.convert(s)
    except Exception:
        return None
    if not mathml or "<math" not in mathml:
        return None

    tr = _xslt_transformer()
    if tr is not None:
        try:
            from lxml import etree
            res = tr(etree.fromstring(
                _regroup_fences(mathml).encode("utf-8")))
            nodes = [n for n in res.getroot() if isinstance(n.tag, str)]
            om = _no_leak(_merge(nodes))
            if om is not None:
                return _ensure_math_font(_shrink_text_labels(_normalize_delimiters(om)))
        except Exception:
            pass                                   # XSLT 失败 → 走兜底
    try:
        om = _mathml_to_omml_fallback(_regroup_fences(mathml))
    except Exception:
        return None
    om = _no_leak(om)
    return _ensure_math_font(_shrink_text_labels(_normalize_delimiters(om))) if om is not None else None


def latex_rows_to_omml(latex, trusted=False):
    """多行公式(align) -> 多个 m:oMath。"""
    out = []
    for row in split_rows(sanitize(latex)):
        om = latex_to_omml(row, trusted=trusted)
        if om is not None:
            out.append(om)
    return out


def omml_available():
    """纯转换能力是否就绪(不含 OCR)。"""
    try:
        import latex2mathml  # noqa: F401
        from lxml import etree  # noqa: F401
    except ImportError:
        return False
    return True
