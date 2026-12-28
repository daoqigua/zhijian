#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""pdf2word 一键入口: 体检 → 场景识别 → 自动路线 → 转换 → 人话验收报告。

日常用法(不需要懂参数):
  python pdf2word.py 论文.pdf                 # 单文件, 自动选路线出 docx
  python pdf2word.py 某文件夹                 # 批量(非递归 *.pdf), 出汇总
  python pdf2word.py in.pdf --out 自定义.docx
  python pdf2word.py in.pdf --reference 模板.docx   # build 路线的样式来源
  python pdf2word.py in.pdf --route convert         # 手动指定保版式路线
  python pdf2word.py in.pdf --json                  # 机读结果(供智能体消费)

设计约定:
  - 体检前置: 加密/损坏/无文字层(扫描件)在这里人话拒绝, 不出半成品。
  - 路线: classify.py 量化信号定场景; 简历海报类走 convert(保版式),
    论文报告类(含双栏)走 build_docx(标准排版重建, v4.5 支持栏切分)。
  - 公式: 默认 --math off(裁图保留, 内容完整)。要"可编辑公式"需要
    智能体会话里的看图转写管线(SKILL.md「公式可编辑化 · 转写路线」),
    纯命令行做不到, 报告里会提示。
  - 验收: XML 硬指标(泄漏/锁定行高/浮动锚) + 内容词袋相似度, 一屏人话。
    图内文字/公式进了裁图会让完整率轻微低估, 属正常口径, 报告里有说明。
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout

try:
    import fitz  # noqa: E402
except ImportError:
    print("缺少 PyMuPDF。请先用装了依赖的解释器运行（见 README「环境依赖」）:\n"
          "  python -m pip install -r requirements.txt", file=sys.stderr)
    sys.exit(2)

import classify  # noqa: E402
import verify  # noqa: E402
import docx_polish  # noqa: E402
import update_toc  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")
sys.stderr.reconfigure(encoding="utf-8")

SCRIPTS = os.path.dirname(os.path.abspath(__file__))
TIMEOUT = 600          # 单文件转换上限, 与批测一致
THIN_CHARS = 300       # 低于此值提示"文字层偏薄"(测试集最低 683, 余量充足)
REFUSE_CHARS = 60      # 低于此值判无有效文字层, 拒转


def preflight(pdf_path):
    """转换前体检: 人话拒绝不能转的输入, 警告要抽查的。

    返回 {ok, refuse, warns, pages, chars_per_page}。拒转是硬决定:
    与其产出空壳 docx 让用户在 Word 里翻完才发现, 不如第一屏就说清。
    """
    out = {"ok": False, "refuse": None, "warns": [], "pages": 0,
           "chars_per_page": 0}
    try:
        doc = fitz.open(pdf_path)
    except Exception as e:
        out["refuse"] = f"文件打不开(损坏或不是 PDF): {e}"
        return out
    try:
        # needs_pass = 打开都要密码(硬加密)才拒; 只有 owner 密码的 PDF
        # 能正常读, 不该拒
        if doc.needs_pass:
            out["refuse"] = "PDF 已加密(打开需要密码)。请先解除密码保护再转换。"
            return out
        if doc.page_count == 0:
            out["refuse"] = "PDF 没有任何页面。"
            return out
        out["pages"] = doc.page_count
        sample = list(range(min(doc.page_count, 8)))
        chars = sum(len(doc[i].get_text().strip()) for i in sample)
        avg = chars // max(1, len(sample))
        out["chars_per_page"] = avg
        if avg < REFUSE_CHARS:
            # 扫描件不再一律拒绝: 有系统 OCR 就走 OCR 路线, 没有才拒绝并给安装指引。
            try:
                import ocr_scan
                has_ocr, why = ocr_scan.ocr_available()
            except Exception as e:
                has_ocr, why = False, f"OCR 模块不可用({type(e).__name__}: {e})"
            if has_ocr:
                out["scanned"] = True
                out["ok"] = True
                out["warns"].append(
                    "无文字层(均 %d 字/页), 判定为扫描件 → 走 OCR 路线。" % avg)
                return out
            out["refuse"] = (
                "没有有效文字层(扫描件/图片型 PDF, 均 %d 字/页), 需要 OCR, "
                "但本机 OCR 不可用。\n     %s" % (avg, why.replace("\n", "\n     ")))
            return out
        if avg < THIN_CHARS:
            out["warns"].append("文字层偏薄(均 %d 字/页), 可能图文混排或含"
                                "局部扫描, 转完请抽查。" % avg)
        type3 = sum(1 for i in sample
                    for f in doc[i].get_fonts() if f[2] == "Type3")
        if type3 >= max(2, len(sample) // 2):
            out["warns"].append("大量 Type3 图形化文字(文字以曲线存储), "
                                "转出的文字可能缺字, 建议转换后核对。")
        out["ok"] = True
        return out
    finally:
        doc.close()


def route_of(scenario):
    """场景 → 机器路线。简历海报保版式, 其余(含双栏)重建。"""
    return "convert" if scenario == "resume-poster" else "build"


# 版面优先(auto 路由)的实测门 —— 阈值在 12 份测试集 convert 产物上量出:
# 真好的(CNKI 0.999/页比1.0、实验报告 0.992/1.0、简历 1.0/1.0)与真丢内容
# 的(ResNet 0.615/0.67、IEEE 0.628/1.21、考研 0.985/0.64)被这两条完全分开。
LAYOUT_SIM_MIN = 0.90
LAYOUT_RATIO = (0.80, 1.35)
LAYOUT_SIM_MIN_NOPAGES = 0.93   # 拿不到 Word 页数时的替代下限(更严)
# 版面优先只试探这些场景: 文字+表格为主的文档。公式密集(text-math/
# path-math)不试 —— pdf2docx 会把路径字形公式整个丢掉。
LAYOUT_ELIGIBLE = {"two-column", "cnki-journal", "plain-report", "latex-paper", "text-math"}  # 2026-10-07: text-math 解禁——公式在文本层时
# pdf2docx 接得住(实测论文(1) sim 0.995/26表/19页), 试一把由实测门定去留;
# path-math(路径字形公式)仍然禁试, pdf2docx 对它们是真丢内容

# 扫描件 OCR 路线参数
OCR_DPI = 200          # 实测 200dpi 已是拐点: 再高对中文召回几乎无增益, 只增耗时
OCR_LANG = "zh-Hans-CN"

UPDATE_TOC = True      # 转完自动用 Word 刷新目录域; --no-update-toc 关闭


def _convert_scanned(pdf_path, out_path, res):
    """
    扫描件走 OCR 路线。

    默认 text 模式(可编辑的纯文字重建) —— 用户说「PDF 转 Word」时,
    期待的是能编辑的内容, 而不是一张图。若需要「版式与原扫描件完全一致、
    文字层仅用于检索」, 用 --ocr-mode overlay（即商业「可搜索 PDF」的做法）。
    """
    try:
        import ocr_scan
    except Exception as e:
        res["refuse"] = f"OCR 模块不可用: {type(e).__name__}: {e}"
        return res
    ok, why = ocr_scan.ocr_available()
    if not ok:
        res["refuse"] = "这是扫描件(无文字层), 需要 OCR。" + why
        return res

    t0 = time.time()
    try:
        r = ocr_scan.convert(pdf_path, out_path, mode=OCR_MODE,
                             dpi=OCR_DPI, lang=OCR_LANG)
    except Exception as e:
        res["refuse"] = f"OCR 失败: {type(e).__name__}: {e}"
        return res

    res["ok"] = True
    res["route"] = "ocr"
    res["scenario"] = "scanned"
    res["secs"] = round(time.time() - t0, 1)
    res["ocr"] = r
    try:
        res["polish"] = docx_polish.polish_check(out_path)
    except Exception as e:
        res["warns"].append(f"版面体检失败({e})。")
    res["hint"].append(
        "扫描件 OCR(%s / %ddpi / 引擎 %s): 识别 %d 页 / %d 行 / %d 字。"
        % (r["lang"], r["dpi"], r.get("engine", "?"), r["pages"], r["lines"],
           r["chars"]))
    if r.get("engine") == "windows-media-ocr":
        # 让用户知道「还有更准的一档」，而不是把回退当成了最优
        res["hint"].append(
            "当前用系统自带 OCR。装上 RapidOCR 可提升识别质量（实测内容召回 "
            "97.8%→99.8%，数字/字母更明显）：python -m pip install rapidocr onnxruntime")
    res["hint"].append(
        "⚠ OCR 结果不是原件, 印章与签名以图片形式保留, 不具法律效力; "
        "重要文件请以原扫描件为准。")
    if OCR_MODE == "text":
        res["hint"].append(
            "版面是重排的。若要「版式与原扫描件完全一致 + 文字可检索」, "
            "改用: ocr_scan.py --mode overlay")

    if CROSS_CHECK:
        try:
            import ocr_crosscheck
            cr = ocr_crosscheck.cross_check(pdf_path, dpi=OCR_DPI)
            if cr.get("ok"):
                res["crosscheck"] = {k: cr.get(k) for k in
                                     ("matched", "disagree", "only_one", "agreement")}
                res["hint"].append(
                    "双引擎交叉校验(rapidocr vs 系统OCR): 一致率 %.1f%%, "
                    "%d 处读法分歧、%d 处仅单边识别 —— **这些位置最可能认错, 建议重点核对**。"
                    % ((cr.get("agreement") or 0) * 100,
                       cr["disagree"], cr["only_one"]))
            else:
                res["warns"].append("交叉校验跳过: " + str(cr.get("reason")))
        except Exception as e:
            res["warns"].append(f"交叉校验失败({type(e).__name__}: {e}), 不影响产物")
    return res


OCR_MODE = "text"
CROSS_CHECK = False


def _docx_pages_word(docx_path):
    """用 Word COM 数页数(只读打开)。不可用/失败返回 None。"""
    tmpd = os.path.join(tempfile.gettempdir(), "pdf2docx_layout")
    os.makedirs(tmpd, exist_ok=True)
    # 每次用独立文件名: 残留 Word 进程锁住旧 gate.docx 时, 固定名会让
    # shutil.copy 当场 PermissionError, 全部文件静默拿不到页数(实测事故)
    stamp = datetime.now().strftime("%H%M%S%f")
    ap = os.path.join(tmpd, "gate_%s.docx" % stamp)
    try:
        shutil.copy(docx_path, ap)
        ps = os.path.join(tmpd, "open.ps1")
        with open(ps, "w") as f:
            f.write('''param([string]$p)
$ErrorActionPreference = "Stop"
$word = New-Object -ComObject Word.Application
$word.Visible = $false
$word.DisplayAlerts = 0
try {
    $d = $word.Documents.Open($p, $false, $true)
    Write-Output ("OK " + $d.ComputeStatistics(2))
    $d.Close($false)
} catch { Write-Output "FAIL" } finally { $word.Quit() }
''')
        r = subprocess.run(
            ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
             "-File", ps, "-p", ap],
            capture_output=True, timeout=180)
        for f in (ap, ps):
            try:
                os.remove(f)
            except OSError:
                pass
        out = (r.stdout or b"").decode("gbk", "ignore").strip()
        if out.startswith("OK"):
            return int(out.split()[1])
    except Exception:
        pass
    return None


def _unique_out(path):
    """输出不覆盖: 已存在则加时间戳后缀。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    return f"{stem}_{datetime.now().strftime('%H%M%S')}{ext}"


def _run(cmd):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    t0 = time.time()
    p = subprocess.run(cmd, capture_output=True, timeout=TIMEOUT, env=env,
                       cwd=SCRIPTS)
    out = p.stdout.decode("utf-8", "ignore") if isinstance(p.stdout, bytes) \
        else (p.stdout or "")
    err = p.stderr.decode("utf-8", "ignore") if isinstance(p.stderr, bytes) \
        else (p.stderr or "")
    return p.returncode, round(time.time() - t0, 1), out, err


def _convert_cmd(route, pdf_path, out_path, reference, math,
                 layout_trial=False):
    cmd = [sys.executable, os.path.join(
        SCRIPTS, "convert.py" if route == "convert" else "build_docx.py"),
        "--pdf", pdf_path, "--out", out_path]
    if route == "build":
        cmd += ["--math", math]
        if reference:
            cmd += ["--reference", reference]
    if route == "convert" and layout_trial:
        # 版面试探用救援模式: 不施加模板排版(行距重设会把 12 页撑到 17),
        # 不做标题提升(保版式以形为先)
        cmd += ["--no-headings", "--no-lists"]
    return cmd


def _layout_gate(pdf_path, trial_path, src_pages):
    """保版式试探的实测门。返回 (keep, 详情 dict)。"""
    info = {}
    try:
        sim = verify.text_similarity(verify._pdf_text(pdf_path),
                                     verify._docx_text(trial_path))
    except Exception as e:
        return False, {"error": f"相似度计算失败({e})"}
    info["sim"] = round(sim, 3)
    pages = _docx_pages_word(trial_path)
    info["pages"] = pages
    if pages is not None and src_pages:
        ratio = pages / src_pages
        info["ratio"] = round(ratio, 2)
        keep = sim >= LAYOUT_SIM_MIN and LAYOUT_RATIO[0] <= ratio <= LAYOUT_RATIO[1]
    else:
        keep = sim >= LAYOUT_SIM_MIN_NOPAGES   # 没页数就用更严的相似度
    info["keep"] = keep
    return keep, info


def convert_one(pdf_path, out_path, reference=None, math="native", route=None,
                verbose=False, layout="auto"):
    """转一个文件, 返回结果 dict(含人话报告行)。不抛异常, 一切进报告。"""
    res = {"pdf": pdf_path, "ok": False, "refuse": None, "warns": [],
           "route": None, "scenario": None, "secs": 0, "out": out_path,
           "similarity": None, "audit": None, "hint": []}
    pf = preflight(pdf_path)
    res["warns"] = list(pf["warns"])
    res["pages"] = pf["pages"]
    res["chars_per_page"] = pf["chars_per_page"]
    if not pf["ok"]:
        res["refuse"] = pf["refuse"]
        return res

    # 扫描件: 直接走 OCR, 不进 classify/双引擎(它们都要求有文本层)
    if pf.get("scanned"):
        return _convert_scanned(pdf_path, out_path, res)

    try:
        sig = classify.probe(pdf_path)
    except Exception as e:
        sig = {"scenario": "?", "route": f"classify 失败({e}), 默认 build"}
        sig.setdefault("scenario", "plain-report")
    scenario = sig["scenario"]
    route = route or route_of(scenario)
    res["scenario"] = scenario

    # 版面优先(auto): 文字+表格为主的文档先试保版式, 实测门(词袋相似+
    # 页数比)通过才保留, 不合格自动回落内容重建。用户手选 --route 时不做。
    layout_gate = None
    if layout == "auto" and route == "build" and scenario in LAYOUT_ELIGIBLE:
        trial = out_path.rsplit(".", 1)[0] + ".lay.docx"
        rc, secs, out, err = _run(_convert_cmd(
            "convert", pdf_path, trial, None, math, layout_trial=True))
        if rc == 0 and os.path.exists(trial):
            keep, layout_gate = _layout_gate(pdf_path, trial, pf["pages"])
            if layout_gate.get("pages") is None:
                res["warns"].append(
                    "Word 页数不可用(常见: 残留 Word 进程锁住临时文件), "
                    "版面门降级为纯相似度(>=%.2f), 页比闸未参与。"
                    % LAYOUT_SIM_MIN_NOPAGES)
            if keep:
                shutil.move(trial, out_path)
                route = "convert"
                res["route"] = "convert"
                res["secs"] = secs
                res["layout_gate"] = layout_gate
                res["hint"].append(
                    "版面优先保留: 相似 %.1f%%, 页数 %s/%s —— 版式贴近原文。"
                    % (layout_gate["sim"] * 100, layout_gate.get("pages"),
                       pf["pages"]))
                return _finish(res, pdf_path, out_path, scenario, sig,
                               route, secs)
            try:
                os.remove(trial)
            except OSError:
                pass
        res["layout_gate"] = layout_gate or {"error": err[-120:] if err else
                                             "convert 试探失败"}
        res["hint"].append(
            "版面优先试转不合格(%s), 已回落内容重建路线。"
            % (("相似 %.1f%%" % (layout_gate["sim"] * 100))
               if layout_gate and "sim" in layout_gate else "转换失败"))
    elif layout == "layout" and route != "convert":
        route = "convert"                # 手动强制保版式

    res["route"] = route
    cmd = _convert_cmd(route, pdf_path, out_path, reference, math)
    rc, secs, out, err = _run(cmd)
    res["secs"] = secs
    if rc != 0 or not os.path.exists(out_path):
        log = out_path.rsplit(".", 1)[0] + ".pdf2word.log"
        try:
            with open(log, "w", encoding="utf-8") as f:
                f.write("CMD: " + " ".join(cmd) + "\n\nSTDOUT:\n" + out
                        + "\n\nSTDERR:\n" + err)
        except OSError:
            log = None
        res["refuse"] = ("转换失败(rc=%d, %.1fs)。%s" % (rc, secs,
                         "日志: " + log if log else ""))
        return res
    return _finish(res, pdf_path, out_path, scenario, sig, route, secs)


def _finish(res, pdf_path, out_path, scenario, sig, route, secs):
    """产物验收 + 人话提示(convert_one 与版面试探保留分支共用)。"""
    out_path = res["out"]
    try:
        res["audit"] = verify.audit_docx(out_path)
        sim = verify.text_similarity(verify._pdf_text(pdf_path),
                                     verify._docx_text(out_path))
        res["similarity"] = sim
    except Exception as e:
        res["warns"].append(f"验收审计失败({e}), 文档已生成但未体检。")
    try:
        res["polish"] = docx_polish.polish_check(out_path)
    except Exception as e:
        res["warns"].append(f"版面体检失败({e})。")
    if UPDATE_TOC:
        try:
            res["toc"] = update_toc.update_toc(out_path)
        except Exception as e:  # 兜底: 目录更新绝不打断转换主流程
            res["toc"] = {"ok": False, "error": str(e)[:80]}

    # 场景相关的人话提示
    if route == "build":
        if scenario in ("text-math", "path-math"):
            res["hint"].append("公式当前为高清裁图(内容完整不可编辑); 要可编辑"
                               "公式需智能体会话里的看图转写管线。")
        if "CNKI" in (sig.get("route") or "") and res["route"] == "build":
            res["hint"].append("CNKI 期刊: 标题层级自动识别偏弱, 转完请检查。")
        toc = res.get("toc") or {}
        if toc.get("ok") and not toc.get("skipped"):
            res["hint"].append("目录页码已自动更新(Word 域刷新), 打开即是准的。")
        elif toc and not toc.get("ok"):
            res["hint"].append("目录自动更新未成功(%s), 打开后按 F9 刷新页码。"
                               % (toc.get("error") or "原因不明")[:50])
        else:
            res["hint"].append("若文档含目录, 打开后按 F9 刷新页码。")
    else:
        res["hint"].append("保版式转换: 请目检版式还原度; 文本内容完整率见上。")
    res["ok"] = True
    return res


def _fmt_report(r, idx=None):
    """一个文件的人话报告(多行)。"""
    name = os.path.basename(r["pdf"])
    head = f"[{idx}] " if idx else ""
    lines = []
    if r.get("refuse"):
        lines.append(f"{head}✘ {name}: {r['refuse']}")
        return "\n".join(lines)
    lines.append(f"{head}✔ {name} -> {r['out']}  "
                 f"({r['route']} 路线 / {r['scenario']} / {r['secs']}s)")
    for w in r["warns"]:
        lines.append(f"   ⚠ {w}")
    a = r.get("audit")
    if a:
        lines.append("   内容完整率 ≈ %s%%   段落 %d · 标题 %d · 表格 %d · "
                     "图 %d · 公式对象 %d"
                     % (round((r["similarity"] or 0) * 100, 1) if r.get("similarity")
                        else "?", a["paras"], a["headings"], a["tables"],
                        a["images"], a["omath"]))
        hard = [f"LaTeX泄漏 {a['latex_leaks']}", f"锁定行高 {a['trH_exact']}",
                f"浮动锚 {a['anchors']}"]
        lines.append("   硬指标: " + " · ".join(hard)
                     + (" —— Word 打开稳定" if a["latex_leaks"] == 0
                        and a["trH_exact"] == 0 and a["anchors"] == 0 else " —— 有隐患!"))
        sim = r.get("similarity")
        if sim is not None and sim < 0.9 and a["images"] >= 30:
            lines.append("   ⚠ 完整率偏低主要是公式/图内文字进了高清裁图"
                         "(计数为缺但视觉保留), 抽查几页确认即可。")
    p = r.get("polish")          # OCR 路线没有 audit, 版面体检独立成行
    if p:
        if p["errors"]:
            lines.append("   版面体检: ✘ " + "; ".join(p["errors"][:3])
                         + " —— 建议人工过目")
        elif p["warns"]:
            lines.append("   版面体检: ⚠ " + "; ".join(p["warns"][:3]))
        else:
            s = p["stats"]
            lines.append("   版面体检: 干净(空段连排 %d / 图 %d 张无变形)"
                         % (s["max_empty_run"], s["images"]))
    for h in r["hint"]:
        lines.append(f"   提示: {h}")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(
        description="PDF 转 Word 一键入口(体检→自动路线→转换→人话验收)")
    ap.add_argument("input", help="PDF 文件或文件夹(批量)")
    ap.add_argument("--out", help="输出 docx 路径(默认与 PDF 同目录同名; "
                                  "已存在自动加时间戳, 不覆盖)")
    ap.add_argument("--reference", help="build 路线的参考模板 docx")
    ap.add_argument("--math", default="native",
                    choices=["off", "native", "p2t"],
                    help="公式策略: native=证据链即时转原生公式(默认); "
                         "p2t=native+pix2tex 识别复杂公式(AI, 慢, 建议核对); "
                         "off=全部裁图")
    ap.add_argument("--route", choices=["build", "convert"],
                    help="手动指定路线, 跳过自动识别")
    ap.add_argument("--cross-check", action="store_true",
                    help="扫描件转完后跑双引擎交叉校验：两个引擎读法不一致的位置"
                         "最可能认错，会列出来供重点核对（耗时约翻倍）")
    ap.add_argument("--ocr-mode", default="text", choices=["text", "overlay"],
                    help="扫描件 OCR 的输出形态: text=可编辑纯文字重建(默认) / "
                         "overlay=整页原图衬底+隐形文字层, 版式与原件完全一致且可检索")
    ap.add_argument("--layout", default="auto", choices=["auto", "layout", "content"],
                    help="auto=版面优先试探(默认): 文字型文档先试保版式, "
                         "实测门(相似度+页数比)通过才保留, 否则回落内容重建; "
                         "layout=强制保版式; content=强制内容重建")
    ap.add_argument("--no-update-toc", action="store_true",
                    help="转完不用 Word 自动刷新目录域(默认开; 无 Word 环境"
                         "或想省时可关)")
    ap.add_argument("--json", action="store_true", help="机读 JSON 输出")
    args = ap.parse_args()

    global OCR_MODE, CROSS_CHECK, UPDATE_TOC
    OCR_MODE = args.ocr_mode
    CROSS_CHECK = args.cross_check
    UPDATE_TOC = not args.no_update_toc

    if os.path.isdir(args.input):
        pdfs = sorted(os.path.join(args.input, f) for f in os.listdir(args.input)
                      if f.lower().endswith(".pdf"))
        if not pdfs:
            print(f"✘ {args.input} 里没有 PDF", file=sys.stderr)
            sys.exit(2)
    elif os.path.isfile(args.input):
        pdfs = [args.input]
    else:
        print(f"✘ 找不到 {args.input}", file=sys.stderr)
        sys.exit(2)
    # 子进程以 scripts/ 为 cwd 跑, 相对路径会断——入口一律转绝对路径
    pdfs = [os.path.abspath(p) for p in pdfs]

    results = []
    out_dir = os.path.abspath(args.out) if args.out else None
    for i, pdf in enumerate(pdfs, 1):
        out = out_dir or os.path.splitext(pdf)[0] + ".docx"
        if out_dir and len(pdfs) > 1:
            out = os.path.join(out_dir, os.path.splitext(
                os.path.basename(pdf))[0] + ".docx")
            os.makedirs(out_dir, exist_ok=True)
        out = _unique_out(out)
        if len(pdfs) > 1 and not args.json:
            print(f"[{i}/{len(pdfs)}] {os.path.basename(pdf)} ...", flush=True)
        r = convert_one(pdf, out, reference=args.reference, math=args.math,
                        route=args.route, layout=args.layout)
        results.append(r)
        if not args.json:
            print(_fmt_report(r, idx=f"{i}/{len(pdfs)}" if len(pdfs) > 1 else None))
        elif len(pdfs) > 1:
            print(f"  {'✔' if r['ok'] else '✘'} {os.path.basename(pdf)}", flush=True)

    ok = sum(1 for r in results if r["ok"])
    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=1))
    if len(pdfs) > 1:
        print(f"\n── 汇总: 成功 {ok}/{len(pdfs)}, "
              f"拒绝/失败 {len(pdfs) - ok} ──")
    sys.exit(0 if ok == len(pdfs) else 1)


if __name__ == "__main__":
    main()
