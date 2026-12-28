"""显示公式 → 可编辑 Word 公式(OMML) 的策略层。

设计前提(实测结论, 别推翻它):
  约束式 PDF 里的公式是**矢量轮廓**, 没有文字层, 也就没有"标准答案"可比对。
  两个识别引擎都做不到 100% 正确:
    - glyph_math: 按字形轮廓匹配, 无依赖、毫秒级, 结构大体对、常用字符对,
      但小号上下标容易糊(把 land 读成 l^{a}k^{Π}d 这种);
    - pix2tex: 简单公式可以, 复杂公式会退化成重复循环, 静默输出不可信。
  所以这里**不做"自动替换"**, 只做"带门控的建议 + 审计报告":
    置信度不够的公式一律回落到原图, 一张图都不会被错公式顶掉;
    每条公式的 LaTeX / 置信度 / 判定理由都写进报告, 由人来决定采信哪几条。

策略(--math):
    off   全部用裁图(等价于 v4 行为, 默认)
    glyph 字形轮廓匹配
    ocr   pix2tex(需要单独的 ocr venv, 慢; 用环境变量 PDF2DOCX_OCR_PYTHON
          指向该 venv 的 python.exe, 未设置则该引擎不可用)
    both  先 glyph, 失败再 ocr
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
# 不再硬编码私人路径: 由环境变量指定, 未设置则 ocr 引擎不可用(降级, 不报错)
OCR_PYTHON = os.environ.get("PDF2DOCX_OCR_PYTHON", "")

POLICIES = ("off", "glyph", "ocr", "both")
DEFAULT_MIN_CONF = 0.72
DEFAULT_MIN_MARGIN = 0.15

# 明显是识别残渣的 LaTeX, 出现即判废
_BAD = re.compile(r"(\^\{\s*\}|_\{\s*\}|\bun?k\b|\\unk|\{\}|\(\s*\)|"
                  r"\\frac\s*\{\s*\}\s*\{\s*\}|_{2,}|\^{2,})")
# 连续运算符: 真实公式里 "- - -" 这种连排基本只可能是识别把一条横线
# 拆成了好几段(分数线被误当减号), 例如 `P----(1+0.08)`。
_OP_RUN = re.compile(r"[-+=]{3,}")
# LaTeX 控制序列 + 花括号 + 上下标修饰, 都不算"实义字符"
_NOISE = re.compile(r"\\[A-Za-z]+|[{}^_\\ ]")
_PAIRS = {")": "(", "]": "["}


def _structure(latex):
    """结构性体检。置信度(IoU 均值)抓不住结构错, 这道才抓得住。"""
    core = _OP_RUN.sub("", latex)
    if _OP_RUN.search(latex):
        return False, "连续运算符"
    # 括号必须配平: 识别把 ( 认成 [ 是最常见的错, 而代数式里括号一定配平
    stack = []
    for ch in core:
        if ch in "([":
            stack.append(ch)
        elif ch in _PAIRS:
            if not stack or stack.pop() != _PAIRS[ch]:
                return False, "括号不配平"
    if stack:
        return False, "括号不配平"
    body = _NOISE.sub("", core)
    if not body:
        return False, "无实义字符"
    letters = sum(c.isalnum() for c in body)
    if letters / len(body) < 0.45:
        return False, "符号过多(字母数字占比 %.0f%%)" % (100 * letters / len(body))
    return True, ""


def _valid(latex, trusted=False):
    """trusted=True 用于转写清单里已确认的内容, 只做硬校验。

    _structure 那套启发式(连续运算符/括号配平/字母占比)是拿来给**自动识别
    的不可信输出**当筛子的, 对已确认的转写继续套用就是误伤 —— 实测它会把
    `r_j = \\theta\\cdot\\frac{\\mu_j-\\mu_{\\min}}{...}` 这种完全正常的公式
    按"符号过多 35%"判废, 而这类公式本来符号占比就高。
    """
    if not latex or not latex.strip():
        return False, "空"
    if latex.count("{") != latex.count("}"):
        return False, "花括号不配对"
    # 长度上限是给自动识别的垃圾输出当筛子的; trusted 内容是人工核对过的,
    # 只受宽松上限约束(实测带 7 个 underbrace 中文标注的 415 字公式是合法的)
    limit = 4000 if trusted else 400
    if len(latex) > limit:
        return False, "过长"
    if trusted:
        return True, ""
    if _BAD.search(latex):
        return False, "含残渣"
    return _structure(latex)


def _glyph_engine():
    try:
        import glyph_math
        return glyph_math
    except Exception:
        return None


def _ocr_engine():
    """pix2tex 只装在独立 venv 里, 用子进程调用, 免得污染主环境。"""
    if not OCR_PYTHON or not os.path.exists(OCR_PYTHON):
        return None
    if _ocr_engine._proc is None:
        import subprocess
        _ocr_engine._proc = subprocess.Popen(
            [OCR_PYTHON, "-u", os.path.join(HERE, "_ocr_worker.py")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            errors="replace", bufsize=1)
    return _ocr_engine._proc


_ocr_engine._proc = None


def _run_ocr(proc, png_path):
    try:
        proc.stdin.write(png_path + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
    except Exception:
        return None
    if not line:
        return None
    line = line.strip()
    if not line or line.startswith("!"):
        return None
    return line


def load_manifest(path):
    """读转写清单 → ([(page, y, x0, latex)], 已填数, 总数, {(page,y,x0): 跳过原因})。

    清单由 extract_formula_crops.py 生成, latex 字段由"看图转写"环节回填。
    这里的条目是**人工/模型确认过的**, 优先级高于任何自动识别, 也不再过
    置信度门控 —— 门控是为了拦不可信的自动输出, 对已确认的转写没有意义。

    键必须带 x: 同一行上并排的两个公式 y 完全相同(实测 p15 就有一对),
    只用 (page, y) 会让后一条覆盖前一条, 前一条就查不到转写内容了。

    被标 skip 的条目(正文里的孤立符号、误检进来的表格)单独回传: 它们不是
    "识别失败", 报告里必须能区分, 否则看报告的人会去查一个根本不存在的
    识别问题。
    """
    import json
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    table, skipped, filled = [], {}, 0
    for rec in data.get("items", []):
        tex = (rec.get("latex") or "").strip()
        key = (int(rec["page"]), round(float(rec["y"]), 1), round(float(rec["x0"]), 1))
        if tex:
            table.append((int(rec["page"]), float(rec["y"]),
                          float(rec["x0"]), float(rec["x1"]), tex))
            filled += 1
        elif rec.get("skip"):
            skipped[key] = rec["skip"]
    return table, filled, len(data.get("items", [])), skipped


def lookup_skip(skipped, page, rect, y):
    """这条公式在清单里是否被显式标记跳过(而非识别失败)。"""
    if not skipped or rect is None:
        return None
    for (sp, sy, sx0), why in skipped.items():
        if sp != int(page):
            continue
        if abs(sy - float(y)) <= 3.0 and abs(sx0 - float(rect[0])) <= 6.0:
            return why
    return None


def lookup_manifest(table, page, rect, y, used=None):
    """在清单里找这条公式的转写。

    匹配用**纵向邻近 + 横向区间重叠**, 不用 x0 邻近: 显示公式区的 x0 是按
    "相邻簇合并"后的范围算的, 而重分类成行内之后 bbox 来自原始路径簇, 两者
    x0 可以差到 38pt(实测 p17 的 `\\max Z = ...`, 清单 x0=118 而簇 x0=156),
    按 x0 卡 6pt 就整条漏配 —— 公式明明有转写, 却留成了图片。

    used 是"已认领的清单条目"集合: 一条公式可能被拆成多个簇, 各自都落在同
    一个区间里, 不防重就会把同一条公式写进文档两次。
    """
    if not table or rect is None:
        return None
    x0, x1 = float(rect[0]), float(rect[2])
    best = None                      # (排序键, 清单条目, latex)
    for mpage, my, mx0, mx1, tex in table:
        if mpage != int(page):
            continue
        dy = abs(my - float(y))
        if dy > 4.0:
            continue
        # 横向: 区间重叠, 或相距不超过 8pt
        if min(x1, mx1) - max(x0, mx0) < -8.0:
            continue
        entry = (mpage, my, mx0, mx1)
        if used is not None and entry in used:
            continue
        key = (dy, abs((x0 + x1) / 2 - (mx0 + mx1) / 2))
        if best is None or key < best[0]:
            best = (key, entry, tex)
    if best is None:
        return None
    if used is not None:
        used.add(best[1])
    return best[2]


def sanitize_p2t(latex):
    """pix2tex 输出净化: 修可修的, 拒不可修的。返回净化后 LaTeX 或 None。

    实测 pix2tex 0.1.4 的三类问题(考研数学 8 裁图评测):
    ①负空格链 \\!\\!(积分上下限对位用, Word OMML 不需要) → 清除
    ②\\sqrt[[object Object]](pix2tex 的 sqrt 缺陷, 内容不可恢复) → 拒绝
    ③CJK 幻觉(喂了带中文的裁图) → 拒绝(入口已过滤, 这里双保险)
    另: 花括号/方括号不平衡 → 拒绝。
    """
    if not latex:
        return None
    latex = re.sub(r"(\\!)+", "", latex)
    if "object Object" in latex:
        return None
    if re.search(r"[\u4e00-\u9fff]", latex):
        return None
    if latex.count("{") != latex.count("}"):
        return None
    if latex.count("[") != latex.count("]"):
        return None
    latex = latex.strip()
    return latex or None


def resolve(pdf, items, policy="off", min_conf=DEFAULT_MIN_CONF,
            min_margin=DEFAULT_MIN_MARGIN, media_dir=None, verbose=False,
            manifest=None, skips=None):
    """就地给 formula 条目填 it["latex"]。返回审计报告 dict。

    填上 latex 的条目在 build_docx 里发 OMML, 没填的照旧发裁图。
    policy:
      off    不做任何后处理(证据链 latex 已在 assemble 时挂上)
      native 同 off(证据链即时转换, 无慢引擎)
      p2t    证据链没填的复杂公式 → pix2tex 识别 → 净化 → 挂 latex(慢)
    """
    mtab = manifest or {}
    report = {"policy": policy, "min_conf": min_conf, "min_margin": min_margin,
              "manifest": bool(mtab), "manifest_rows": len(mtab),
              "manifest_skipped": len(skips or ()),
              "total": 0, "converted": 0, "p2t_native": 0, "rows": []}
    if policy in ("off", "native") and not mtab:
        for it in items:
            if it.get("type") == "formula":
                report["total"] += 1
                status = "omml" if it.get("latex") else "image"
                report["rows"].append({
                    "page": it.get("page"), "y": round(it.get("y", 0), 1),
                    "status": status, "reason": "策略 " + policy})
        return report

    gm = _glyph_engine() if policy in ("glyph", "both") else None
    proc = _ocr_engine() if policy in ("ocr", "p2t", "both") else None
    p2t_mode = policy == "p2t"
    if policy in ("ocr", "both") and proc is None:
        proc = False        # ocr venv 不在, 记一笔, 走回落

    # 行内公式: 藏在段落 runs 里的小图。查表命中就挂上 latex, build_docx
    # 会用 _omml_inline 就地写成 m:oMath, 没命中的保持小图。
    used = set()                    # 已认领的清单条目, 防同一条公式写两次
    if mtab:
        for it in items:
            for run in (it.get("runs") or []):
                if run[0] != "img" or not isinstance(run[1], dict):
                    continue
                bbox = run[1].get("bbox")
                if not bbox:
                    continue
                report["inline_total"] = report.get("inline_total", 0) + 1
                tex = lookup_manifest(mtab, it.get("page"), bbox, bbox[1],
                                      used=used)
                if not tex:
                    continue
                ok, why = _valid(tex, trusted=True)
                if not ok:
                    continue
                run[1]["latex"] = tex
                run[1]["latex_trusted"] = True
                report["inline_converted"] = report.get("inline_converted", 0) + 1

    for it in items:
        if it.get("type") != "formula":
            continue
        report["total"] += 1
        row = {"page": it.get("page"), "y": round(it.get("y", 0), 1)}
        got = None
        # ⓪ 证据链已在 assemble 时填了 latex 的条目: 直接采信, 不重跑引擎
        if it.get("latex"):
            row["engine"] = "evidence"
            row["status"] = "omml"
            report["rows"].append(row)
            continue

        # ① 转写清单优先: 已确认的内容不进门控
        if mtab:
            tex = lookup_manifest(mtab, it.get("page", -1), it.get("rect"),
                                  it.get("y", 0), used=used)
            if tex:
                ok, why = _valid(tex, trusted=True)
                if ok:
                    got = {"latex": tex, "confidence": 1.0, "margin": 1.0}
                    row["engine"] = "manifest"
                    row["conf"] = 1.0
                    row["latex"] = tex
                else:
                    row["manifest_reject"] = why

        # ② 自动识别兜底
        if got is None and gm is not None and it.get("rect") is not None:
            try:
                page = pdf[it["page"]]
                got = gm.recognize(page, tuple(it["rect"]))
            except Exception as exc:                      # 识别崩了就回落
                row["engine_error"] = repr(exc)[:120]
                got = None
            if got:
                row["engine"] = "glyph"
                row["conf"] = round(got["confidence"], 3)
                row["margin"] = round(got["margin"], 3)
                row["glyphs"] = got["n"]
                row["latex"] = got["latex"]

        if got is None and proc:
            try:
                png = it.get("img")
                if png and os.path.exists(png):
                    tex = _run_ocr(proc, png)
                    if tex and p2t_mode:
                        tex = sanitize_p2t(tex)
                        # 结构交叉验证: 区域里有 N 条分数线, 识别结果就该有
                        # 相应数量的 \frac —— 少于一半说明模型没看懂结构,
                        # 输出会是乱码公式(比图片更糟), 回落裁图。
                        # (考研数学实测: 7 条线的分数堆叠被识别成 0 个 \frac)
                        bars = it.get("bars") or 0
                        if tex and bars:
                            if tex.count("\\frac") * 2 < bars:
                                tex = None
                    if tex:
                        got = {"latex": tex, "confidence": 0.5, "margin": 0.0}
                        row["engine"] = "p2t" if p2t_mode else "ocr"
                        row["conf"] = 0.5
                        row["margin"] = 0.0
                        row["latex"] = tex
            except Exception as exc:
                row["ocr_error"] = repr(exc)[:120]

        if got is None:
            why = lookup_skip(skips, it.get("page", -1), it.get("rect"),
                              it.get("y", 0))
            if why:
                row.update(status="image", reason="清单标记跳过: " + why)
            else:
                row.update(status="image", reason="识别失败")
            report["rows"].append(row)
            continue

        trusted = row.get("engine") == "manifest"
        p2t_ok = p2t_mode and row.get("engine") == "p2t"
        ok, why = _valid(got["latex"], trusted=trusted or p2t_ok)
        if not ok:
            row.update(status="image", reason="LaTeX " + why)
        elif not trusted and not p2t_ok and got["confidence"] < min_conf:
            row.update(status="image",
                       reason="置信度 %.2f < %.2f" % (got["confidence"], min_conf))
        elif not trusted and not p2t_ok and got["margin"] < min_margin:
            row.update(status="image",
                       reason="区分度 %.2f < %.2f" % (got["margin"], min_margin))
        else:
            row["status"] = "omml"
            it["latex"] = got["latex"]
            it["math_trusted"] = trusted or p2t_ok
            report["converted"] += 1
            if p2t_ok:
                report["p2t_native"] += 1

        report["rows"].append(row)
        if verbose:
            print("[math] p%s y=%.0f %s %s" % (
                row.get("page"), row.get("y", 0), row.get("status"),
                row.get("latex", "")[:70]))

    return report


def write_report(report, path):
    import json
    with open(path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=1)
    return path
