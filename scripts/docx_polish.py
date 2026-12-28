#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""成品版面体检(docx_polish)—— 2026-10-04 借鉴官方 documents 技能的 postcheck。

与现有验收链的分工:
  - verify.audit_docx : XML 硬指标(LaTeX泄漏 / trHeight exact / lineRule exact /
    wp:anchor 计数) —— 管「真 Word 打开稳定」;
  - word_gate         : Word COM 只读开启门 —— 管「能不能打开」;
  - docx_polish(本模块): 版面层体检 —— 管「打开之后版面干不干净」:
    连排空段 / 图片拉伸变形 / 图片超版心 / SOLID 底纹 / 标题跳级 / 字体回退。

判据与阈值照抄 postcheck.py 的验证口径, 两处按转换产物语义调整:
  - 「空段」判据加计 m:oMath(OMML 公式段)与 w:object/w:pict —— postcheck 只认
    w:t/图片, 会把公式密集区连续 OMML 段误判成空段(postcheck 检 out_math.docx
    报「12 连续空段」即此假阳性, 见 tests/test_docxpolish.py);
  - 图片超版心的可用宽度取全部小节的 MAX 而非末节 —— 多节文档(双栏分节等)
    按末节算会把窄节图片误报; 取 MAX 只会漏报不会误报, 漏报留给人工。

转换产物的特殊性: 我们是「忠实还原」不是「规范重排」, 源 PDF 本来的空行、
窄图都合法 —— 所以本模块只报 errors(确定性缺陷)/ warns(观感提醒)两档,
不设「必须为 0」的硬门槛, errors 交人工定性。

跑法:
  <venv>/python.exe docx_polish.py 某文件.docx     # 单查(人话输出)
  from docx_polish import polish_check             # 库用, 返回 dict
"""
import io
import os
import re
import sys
import zipfile
import xml.etree.ElementTree as ET

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
M = "http://schemas.openxmlformats.org/officeDocument/2006/math"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
NS = {"w": W, "r": R, "m": M, "wp": WP}

# postcheck 同款白名单 + 数学/代码/模板克隆常见字体
SAFE_FONTS = {
    "宋体", "SimSun", "黑体", "SimHei", "微软雅黑", "Microsoft YaHei",
    "仿宋", "FangSong", "FangSong_GB2312", "楷体", "KaiTi", "等线", "DengXian",
    "Times New Roman", "Arial", "Calibri", "Helvetica",
    "Courier New", "Consolas", "Georgia", "Verdana", "Tahoma",
    "Symbol", "Wingdings", "Cambria Math", "OpenSymbol",
}

EMPTY_RUN_ERROR = 5      # 连排空段 >=5 报错(postcheck 同阈值)
ASPECT_DRIFT = 0.10      # 显示纵横比 vs 原始 >10% 判拉伸变形
OVERFLOW_TOL = 1.05      # 图片宽超可用版心 5% 容差判溢出
TWIPS_TO_EMU = 635


def _para_has_content(p):
    """空段判据: 有文字 / 分页符 / 图片(inline+anchor+VML) / OMML 公式 / OLE。"""
    for t in p.iter(f"{{{W}}}t"):
        if (t.text or "").strip():
            return True
    for br in p.iter(f"{{{W}}}br"):
        if br.get(f"{{{W}}}type") == "page":
            return True
    if p.find(f".//{{{WP}}}inline") is not None:
        return True
    if p.find(f".//{{{WP}}}anchor") is not None:
        return True
    if p.find(f".//{{{W}}}pict") is not None:
        return True
    if p.find(f".//{{{W}}}object") is not None:
        return True
    if p.find(f".//{{{M}}}oMath") is not None:
        return True
    if p.find(f".//{{{M}}}oMathPara") is not None:
        return True
    return False


def _heading_level(p):
    """pStyle -> 标题级数; 兼容 Heading2 与 pdf2docx 的数字样式 "2"。"""
    ppr = p.find(f"{{{W}}}pPr")
    if ppr is None:
        return None
    st = ppr.find(f"{{{W}}}pStyle")
    if st is None:
        return None
    val = st.get(f"{{{W}}}val", "")
    m = re.match(r"Heading(\d+)$", val) or re.match(r"^([1-6])$", val)
    return int(m.group(1)) if m else None


def _iter_sects(body):
    """全部小节的 pgSz/pgMar(段内 sectPr + 文末 body 级 sectPr)。"""
    out = []
    for sect in body.iter(f"{{{W}}}sectPr"):
        sz = sect.find(f"{{{W}}}pgSz")
        mar = sect.find(f"{{{W}}}pgMar")
        try:
            pw = int(sz.get(f"{{{W}}}w", "11906")) if sz is not None else 11906
            ml = int(mar.get(f"{{{W}}}left", "1701")) if mar is not None else 1701
            mr = int(mar.get(f"{{{W}}}right", "1417")) if mar is not None else 1417
        except ValueError:
            continue
        out.append((pw - ml - mr) * TWIPS_TO_EMU)
    return out or [(11906 - 1701 - 1417) * TWIPS_TO_EMU]


def _image_sizes(z, rid_to_path):
    """rId -> 嵌入图原始像素尺寸(PIL 缺席时返回 {}, 跳过变形检查)。"""
    try:
        from PIL import Image
    except ImportError:
        return {}
    sizes = {}
    for rid, path in rid_to_path.items():
        try:
            img = Image.open(io.BytesIO(z.read(path)))
            sizes[rid] = img.size
        except Exception:
            continue
    return sizes


def polish_check(docx_path):
    """版面体检主入口。返回 {errors: [], warns: [], stats: {}}。"""
    errors, warns = [], []
    stats = {"max_empty_run": 0, "images": 0, "distorted": 0, "oversized": 0,
             "solid_shd": 0, "heading_skips": 0, "risky_fonts": []}

    z = zipfile.ZipFile(docx_path)
    xml = z.read("word/document.xml")
    root = ET.fromstring(xml)
    body = root.find(f"{{{W}}}body")
    if body is None:
        z.close()
        return {"errors": ["document.xml 无 body, 文件可疑"], "warns": warns,
                "stats": stats}

    # ── 1. 连排空段(只看 body 顶层段落, 与 postcheck 同口径) ──
    run = 0
    for p in body.findall(f"{{{W}}}p"):
        if _para_has_content(p):
            run = 0
        else:
            run += 1
            stats["max_empty_run"] = max(stats["max_empty_run"], run)
    if stats["max_empty_run"] >= EMPTY_RUN_ERROR:
        errors.append("连排空段 %d(>= %d, 可能形成视觉空白页; 源 PDF 本来的"
                      "大空档除外, 需人工定性)"
                      % (stats["max_empty_run"], EMPTY_RUN_ERROR))

    # ── 2. 图片: 超版心 + 拉伸变形 ──
    rid_to_path = {}
    try:
        rels = ET.fromstring(z.read("word/_rels/document.xml.rels"))
        for rel in rels:
            if "image" in (rel.get("Type") or ""):
                tgt = rel.get("Target", "")
                rid_to_path[rel.get("Id", "")] = (
                    tgt.lstrip("/") if tgt.startswith("/")
                    else "word/" + tgt)
    except (KeyError, ET.ParseError):
        pass
    sizes = _image_sizes(z, rid_to_path)
    z.close()

    usable = max(_iter_sects(body))
    drawings = (root.findall(f".//{{{WP}}}inline")
                + root.findall(f".//{{{WP}}}anchor"))
    stats["images"] = len(drawings)
    for dwg in drawings:
        ext = dwg.find(f"{{{WP}}}extent")
        if ext is None:
            continue
        cx = int(ext.get("cx", "0"))
        cy = int(ext.get("cy", "0"))
        if cx <= 0 or cy <= 0:
            continue
        if cx > usable * OVERFLOW_TOL:
            stats["oversized"] += 1
        blip = dwg.find(f".//{{{A}}}blip")
        rid = blip.get(f"{{{R}}}embed", "") if blip is not None else ""
        native = sizes.get(rid)
        if native and native[0] and native[1]:
            drift = abs(native[0] / native[1] - cx / cy) / (native[0] / native[1])
            if drift > ASPECT_DRIFT:
                stats["distorted"] += 1
    if stats["oversized"]:
        errors.append("图片超出版心 %d 张(Word 里会顶出页边)")
    if stats["distorted"]:
        warns.append("图片拉伸变形 %d 张(显示纵横比偏离原图 >10%%, "
                     "公式/图表会被压扁或拉长)" % stats["distorted"])

    # ── 3. SOLID 底纹(WPS 渲成黑块, postcheck 同判) ──
    for shd in root.iter(f"{{{W}}}shd"):
        if (shd.get(f"{{{W}}}val") or "") == "solid":
            stats["solid_shd"] += 1
    if stats["solid_shd"]:
        errors.append("SOLID 底纹 %d 处(WPS 显示为黑块, 应改 clear)"
                      % stats["solid_shd"])

    # ── 4. 标题跳级(H1 直接到 H3) ──
    levels = [lv for lv in (_heading_level(p) for p in body.iter(f"{{{W}}}p"))
              if lv]
    skips = []
    for i in range(1, len(levels)):
        if levels[i] - levels[i - 1] > 1:
            skips.append("H%d→H%d" % (levels[i - 1], levels[i]))
    stats["heading_skips"] = len(skips)
    if skips:
        warns.append("标题跳级 %d 处(%s; 目录层级会乱)"
                     % (len(skips), ", ".join(skips[:5])))

    # ── 5. 字体回退提醒(白名单外, 仅提示不拦) ──
    used = set()
    for rf in root.iter(f"{{{W}}}rFonts"):
        for attr in ("ascii", "eastAsia", "hAnsi", "cs"):
            f = rf.get(f"{{{W}}}{attr}")
            if f:
                used.add(f)
    risky = sorted(used - SAFE_FONTS)
    stats["risky_fonts"] = risky
    if risky:
        warns.append("白名单外字体 %s(目标机器可能没有, 建议模板统一)"
                     % ", ".join(risky[:6]))

    return {"errors": errors, "warns": warns, "stats": stats}


def main():
    path = sys.argv[1]
    r = polish_check(path)
    name = os.path.basename(path)
    s = r["stats"]
    if r["errors"]:
        print(f"✘ {name}: " + "; ".join(r["errors"]))
    elif r["warns"]:
        print(f"⚠ {name}: " + "; ".join(r["warns"]))
    else:
        print(f"✔ {name}: 版面干净(空段连排 {s['max_empty_run']} / 图 "
              f"{s['images']} 张无变形)")
    sys.exit(1 if r["errors"] else 0)


if __name__ == "__main__":
    main()
