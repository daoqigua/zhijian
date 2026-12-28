"""把 PDF 里的显示公式 / 行内公式区域裁成 PNG,并生成待转写的清单。

为什么单独一个工具: 公式可编辑化现在走"人(或能看图的模型)看图转写 LaTeX,
写进 sidecar JSON, 管线查表"的路线。这个脚本负责把输入准备好——
裁图 + 稳定的命名 + 清单, 让转写环节可以按批次并行, 也让转写结果
能按 (页码, 纵坐标) 精确回挂到文档条目上。

用法:
  python extract_formula_crops.py --pdf in.pdf --outdir crops \\
      --manifest manifest.json [--zoom 4] [--inline]

清单里每条:
  {"id", "kind", "page", "y", "x0", "y0", "x1", "y1", "png", "latex"}
latex 初始为 null, 转写后回填即可。
"""
import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import fitz  # noqa: E402
import _mupdf_quiet  # noqa: F401  MuPDF 告警改走可主动取回的通道, 不再污染 stdout

import build_docx  # noqa: E402


def collect(pdf, include_inline, zoom):
    """跑一遍 assemble, 把公式区域连同裁图路径一起收上来。"""
    media = tempfile.mkdtemp(prefix="crop_media_")
    stats = {"formulas": 0, "inline_math": 0, "text_formulas": 0,
             "text_inline_math": 0, "tables": 0, "figures": 0,
             "code_blocks": 0, "headings": 0, "paras": 0}
    items = build_docx.assemble(pdf, media, stats)
    out = []

    for idx, it in enumerate(items):
        if it.get("type") == "formula" and it.get("rect"):
            x0, y0, x1, y1 = it["rect"]
            out.append({"kind": "display", "page": it["page"], "y": it["y"],
                        "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                        "src": it.get("img")})
        if not include_inline:
            continue
        for run in (it.get("runs") or []):
            kind, payload = run[0], run[1]
            if kind != "img" or not isinstance(payload, dict):
                continue
            bbox = payload.get("bbox")
            if not bbox:
                continue
            x0, y0, x1, y1 = bbox
            out.append({"kind": "inline", "page": it.get("page"),
                        "y": y0, "x0": x0, "y0": y0, "x1": x1, "y1": y1,
                        "src": payload.get("path")})

    # id 必须唯一: 同一行上并排的两个公式 y 相同、光用 y 会让文件名互相
    # 覆盖, 清单里两条记录就指向同一张图, 转写结果会张冠李戴。带上序号。
    for n, rec in enumerate(out):
        rec["id"] = "%s_p%03d_%04d_%03d" % (rec["kind"], rec["page"] + 1,
                                            int(rec["y"]), n)
    return out, stats


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pdf", required=True)
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--manifest", required=True)
    ap.add_argument("--zoom", type=float, default=4.0,
                    help="裁图缩放; 公式里上下标很小, 别低于 4")
    ap.add_argument("--inline", action="store_true",
                    help="连行内公式一起裁(数量大得多)")
    ap.add_argument("--margin", type=float, default=2.0)
    args = ap.parse_args()

    os.makedirs(args.outdir, exist_ok=True)
    pdf = fitz.open(args.pdf)
    recs, stats = collect(pdf, args.inline, args.zoom)
    mat = fitz.Matrix(args.zoom, args.zoom)
    m = args.margin

    n_disp = n_inl = 0
    for rec in recs:
        page = pdf[rec["page"]]
        rect = fitz.Rect(max(rec["x0"] - m, 0), max(rec["y0"] - m * 0.6, 0),
                         min(rec["x1"] + m, page.rect.width),
                         min(rec["y1"] + m * 0.6, page.rect.height))
        png = os.path.join(args.outdir, rec["id"] + ".png")
        page.get_pixmap(matrix=mat, clip=rect).save(png)
        rec["png"] = png
        rec["latex"] = None
        rec.pop("src", None)
        if rec["kind"] == "display":
            n_disp += 1
        else:
            n_inl += 1

    with open(args.manifest, "w", encoding="utf-8") as f:
        json.dump({"pdf": os.path.abspath(args.pdf),
                   "zoom": args.zoom, "total": len(recs),
                   "display": n_disp, "inline": n_inl,
                   "items": recs}, f, ensure_ascii=False, indent=1)

    print(json.dumps({"display": n_disp, "inline": n_inl,
                      "total": len(recs), "outdir": args.outdir,
                      "manifest": args.manifest,
                      "assemble_stats": stats},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
