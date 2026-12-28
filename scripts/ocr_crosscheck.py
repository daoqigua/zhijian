#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
ocr_crosscheck.py — 扫描件 OCR 的「双引擎交叉校验」

为什么不是 char_diff
--------------------
`char_diff` 比对的是「PDF 文本层 ↔ docx」。**扫描件没有文本层**，
所以它接不上——这是设计上的硬约束，不是参数问题。

扫描件没有标准答案，但有两个**独立的**引擎。于是：

    两个引擎都读成一样的地方  → 高可信
    两个引擎读法不一致的地方  → **最可能认错的地方**，交给人工核对

这是无参考答案时能拿到的、最有价值的信号。

对齐方式：共享聚类，而不是各自分带
----------------------------------
两个引擎的**分行粒度不同**（一个把长行拆成两行是常事），若按行一一配对会把
纯分行差异误报成识别分歧。但「各自按 y 分带再比」同样不行——两个引擎的行中心
差一点点就会落进**相邻的带**，于是同一行被算成「一边有一边没有」。

实测踩过这个坑：干净样本上一致率只有 70%、"仅单边识别" 31 条，看着像两个引擎
大面积不一致，其实全是对齐错位。

正解是**共享聚类**：把两个引擎的所有行中心放到一起，按容差聚类；
每个簇 = 一个比较单元，把两侧落在该簇内的行分别拼接后比较。
这样无论谁怎么分行、坐标差多少，都能对齐到同一比较单元。

用法
----
  python ocr_crosscheck.py --pdf 扫描件.pdf
  python ocr_crosscheck.py --pdf 扫描件.pdf --report check.json --top 20
"""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import tempfile
import unicodedata

import _mupdf_quiet  # noqa: F401

__all__ = ["cross_check", "compare_lines", "cluster_rows"]

_STRIP = re.compile(r"[\s\u200b\u200c\u200d\u00ad\ufeff]+")


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", _STRIP.sub("", s or ""))


def _center(l: dict) -> float:
    return (float(l.get("y0", 0)) + float(l.get("y1", 0))) / 2.0


def _lines_text(lines: list) -> str:
    return _norm("".join((l.get("text") or "")
                         for l in sorted(lines, key=lambda x: float(x.get("x0", 0)))))


def cluster_rows(centers: list, tol: float) -> list:
    """把 y 中心按容差聚成簇，返回 [(下界, 上界), ...]。"""
    cs = sorted(centers)
    clusters = []
    for c in cs:
        if clusters and c - clusters[-1][-1] <= tol:
            clusters[-1].append(c)
        else:
            clusters.append([c])
    return [(cl[0], cl[-1]) for cl in clusters]


def _auto_tol(lines_a: list, lines_b: list) -> float:
    """
    自适应容差：取两侧行高的中位数的 0.6 倍，钳制在 [6, 40] pt。

    为什么不能写死 6pt：**页面倾斜后长行的外接框会变高**——
    2.5° 倾斜能让一条长行在 y 方向跨 20+pt。此时若两个引擎对同一长行的
    **切分点不同**，半个行的中心就会偏出固定容差，整行被判成「只有一边识别到」。
    实测：倾斜样本上固定 6pt 只有 11/33 行能配对，干净样本则是 37/39。
    用行高推导容差后，倾斜会自动放大容差，而干净文档仍保持紧容差。
    """
    hs = [float(l["y1"]) - float(l["y0"])
          for l in list(lines_a or []) + list(lines_b or [])
          if float(l.get("y1", 0)) > float(l.get("y0", 0))]
    if not hs:
        return 6.0
    hs.sort()
    med = hs[len(hs) // 2]
    return max(6.0, min(40.0, med * 0.6))


def compare_lines(lines_a: list, lines_b: list, tol: float = None,
                  sim_min: float = 0.85, max_span: float = None) -> dict:
    """
    共享聚类后逐簇比较两侧文本。返回 {matched, disagree, only_one, items, tol}。

    tol       y 容差（pt）。None = 按行高自适应（推荐，见 _auto_tol）
    max_span  簇过宽则切开，避免把整页并成一个单元而失去定位能力
    """
    ca = [_center(l) for l in (lines_a or [])]
    cb = [_center(l) for l in (lines_b or [])]
    if not ca and not cb:
        return {"matched": 0, "disagree": 0, "only_one": 0, "items": [], "tol": 0}

    if tol is None:
        tol = _auto_tol(lines_a, lines_b)
    if max_span is None:
        max_span = max(24.0, tol * 3)

    clusters = cluster_rows(ca + cb, tol)
    # 过宽的簇切成若干子簇
    units = []
    for lo, hi in clusters:
        span = hi - lo
        if span <= max_span:
            units.append((lo, hi))
            continue
        n = int(span // max_span) + 1
        step = span / n
        for i in range(n):
            units.append((lo + i * step, lo + (i + 1) * step))

    matched = disagree = only_one = 0
    items = []
    half = tol / 2.0
    for lo, hi in units:
        ta = _lines_text([l for l, c in zip(lines_a or [], ca) if lo - half <= c <= hi + half])
        tb = _lines_text([l for l, c in zip(lines_b or [], cb) if lo - half <= c <= hi + half])
        if not ta and not tb:
            continue
        y = int(round((lo + hi) / 2.0))
        if not ta or not tb:
            only_one += 1
            items.append({"y": y, "kind": "only_one",
                          "side": "a" if ta else "b", "text": ta or tb})
            continue
        if ta == tb:
            matched += 1
            continue
        sim = difflib.SequenceMatcher(None, ta, tb, autojunk=False).ratio()
        if sim >= sim_min:
            matched += 1
        else:
            disagree += 1
            items.append({"y": y, "kind": "disagree", "sim": round(sim, 3),
                          "a": ta, "b": tb})
    return {"matched": matched, "disagree": disagree,
            "only_one": only_one, "items": items, "tol": round(tol, 1)}


def cross_check(pdf_path: str, dpi: int = 200, max_pages: int = 0,
                engines=("rapidocr", "winrt"), tol: float = None,
                sim_min: float = 0.85) -> dict:
    """跑两个引擎并逐页比对。返回可序列化的报告。"""
    import ocr_scan

    got = {}
    for name in engines:
        try:
            got[name] = ocr_scan.make_engine(name)
        except Exception as e:
            got[name] = e
    usable = [n for n, v in got.items() if not isinstance(v, Exception)]
    if len(usable) < 2:
        errs = {n: str(v) for n, v in got.items() if isinstance(v, Exception)}
        return {"ok": False, "reason": "可用引擎不足两个，无法交叉校验", "errors": errs}

    a_name, b_name = usable[0], usable[1]
    pages_report = []
    with tempfile.TemporaryDirectory(prefix="xcheck_") as wd:
        pages = ocr_scan.render_pages(pdf_path, dpi, wd, max_pages)
        tot = {"matched": 0, "disagree": 0, "only_one": 0}
        for i, p in enumerate(pages):
            la = got[a_name].recognize(p["png"])
            lb = got[b_name].recognize(p["png"])
            r = compare_lines(la, lb, tol, sim_min)
            r["page"] = i + 1
            pages_report.append(r)
            for k in tot:
                tot[k] += r[k]

    checked = tot["matched"] + tot["disagree"]
    return {
        "ok": True, "pdf": pdf_path, "dpi": dpi,
        "engine_a": a_name, "engine_b": b_name,
        "tol": tol, "sim_min": sim_min,
        "pages": len(pages_report),
        "matched": tot["matched"], "disagree": tot["disagree"],
        "only_one": tot["only_one"],
        "agreement": round(tot["matched"] / checked, 4) if checked else None,
        "pages_detail": pages_report,
    }


def _human(r: dict, top: int = 15) -> str:
    if not r.get("ok"):
        return f"[无法校验] {r['reason']}\n  " + \
               "\n  ".join(f"{k}: {v}" for k, v in (r.get("errors") or {}).items())
    lines = [
        f"{os.path.basename(r['pdf'])}  双引擎交叉校验",
        f"  引擎 A={r['engine_a']}   B={r['engine_b']}   {r['pages']} 页  {r['dpi']}dpi",
        f"  一致带 {r['matched']}   分歧带 {r['disagree']}   仅单边识别 {r['only_one']}",
        f"  一致率 {r['agreement']*100:.2f}%" if r.get("agreement") is not None else "",
    ]
    bad = []
    for pg in r["pages_detail"]:
        for it in pg["items"]:
            it = dict(it, page=pg["page"])
            bad.append(it)
    bad.sort(key=lambda x: (x["kind"] != "disagree", x.get("sim", 1.0)))
    if bad:
        lines.append(f"  ⚠ 需人工核对的位置（前 {min(top, len(bad))} 条，按风险排序）:")
        for it in bad[:top]:
            if it["kind"] == "disagree":
                lines.append(f"    第{it['page']}页 y≈{it['y']}pt  "
                             f"相似 {it['sim']*100:.0f}%")
                lines.append(f"        {r['engine_a']}: {it['a'][:70]}")
                lines.append(f"        {r['engine_b']}: {it['b'][:70]}")
            else:
                side = r["engine_a"] if it["side"] == "a" else r["engine_b"]
                lines.append(f"    第{it['page']}页 y≈{it['y']}pt  "
                             f"仅 {side} 识别到: {it['text'][:60]}")
    else:
        lines.append("  ✓ 两个引擎逐带完全一致")
    return "\n".join(x for x in lines if x)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="扫描件 OCR 双引擎交叉校验")
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--dpi", type=int, default=200)
    ap.add_argument("--max-pages", type=int, default=0)
    ap.add_argument("--tol", type=float, default=None,
                    help="y 方向对齐容差(pt)。默认按行高自适应——"
                         "页面倾斜会让长行外接框变高，写死容差会导致大量假性「单边识别」")
    ap.add_argument("--sim-min", type=float, default=0.85,
                    help="同一带内两侧文本相似度低于此值即判为分歧")
    ap.add_argument("--top", type=int, default=15, help="最多列出多少条待核对")
    ap.add_argument("--report", help="把完整报告写成 JSON")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    if not os.path.exists(args.pdf):
        print(f"[错误] 文件不存在: {args.pdf}", file=sys.stderr)
        return 2
    try:
        r = cross_check(args.pdf, args.dpi, args.max_pages,
                        tol=args.tol, sim_min=args.sim_min)
    except Exception as e:
        print(f"[错误] {type(e).__name__}: {e}", file=sys.stderr)
        return 2

    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            json.dump(r, f, ensure_ascii=False, indent=1)
    print(json.dumps(r, ensure_ascii=False, indent=2) if args.json else _human(r, args.top))
    return 0 if r.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
