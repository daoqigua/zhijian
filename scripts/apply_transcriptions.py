"""把转写结果(显示公式 + 行内公式)合并进清单。

TSV 每行: id <TAB> latex <TAB> confidence
用 TSV 而不是 JSON 是为了躲开 LaTeX 反斜杠的转义地狱。

用法:
  python apply_transcriptions.py --manifest m.json --tsv a.tsv --tsv b.tsv
  PDF2DOCX_MANIFEST=... PDF2DOCX_TSV=... python apply_transcriptions.py

路径不再硬编码(原先写死了某台机器的绝对目录): 优先取命令行, 其次取环境变量。
"""
import argparse
import io
import json
import os
import sys

_ap = argparse.ArgumentParser()
_ap.add_argument("--manifest", default=os.environ.get("PDF2DOCX_MANIFEST"))
_ap.add_argument("--tsv", action="append", default=None,
                 help="转写 TSV, 可多次传入; 也可用环境变量 PDF2DOCX_TSV(分号分隔)")
_args = _ap.parse_args()

_env_tsv = os.environ.get("PDF2DOCX_TSV", "")
MANIFEST = _args.manifest
TSVS = _args.tsv or [p for p in _env_tsv.split(";") if p.strip()]

if not MANIFEST or not TSVS:
    sys.stderr.write(
        "[错误] 必须提供清单与转写 TSV。用法:\n"
        "  python apply_transcriptions.py --manifest m.json --tsv a.tsv --tsv b.tsv\n"
        "  或设置环境变量 PDF2DOCX_MANIFEST / PDF2DOCX_TSV\n")
    sys.exit(2)

# 这 7 条经逐张核对, 根本不是显示公式(正文行内的孤立符号或表格),
# 而是显示公式区检测误判进来的。不填 latex, 保持原图, 单独记一笔。
NOT_FORMULA = {
    "display_p007_0079_029": "正文行内孤立符号 K",
    "display_p012_0347_071": "正文行内孤立符号 θ",
    "display_p012_0487_076": "正文行内孤立符号 λ,",
    "display_p013_0081_094": "正文行内 u(ω)",
    "display_p016_0252_153": "正文行内 c_t^stor(右侧被裁)",
    "display_p017_0225_164": "正文行内孤立符号 v",
    "display_p018_0462_189": "实际是表 4(表格), 不是公式",
}
# 裁图边缘被切掉的条目: 转写内容可信, 但原文可能还有一小截没进画面
CLIPPED = {
    "display_p004_0627_003", "display_p008_0395_056",
    "display_p015_0487_134", "display_p016_0190_151",
    "display_p016_0252_153", "display_p016_0753_158",
    "display_p017_0300_166", "display_p017_0470_170",
}

trans = {}
for tsv in TSVS:
    try:
        f = io.open(tsv, encoding="utf-8")
    except FileNotFoundError:
        continue
    with f:
        for ln in f:
            ln = ln.rstrip("\n")
            if not ln.strip() or ln.lstrip().startswith("#"):
                continue
            parts = ln.split("\t")
            if len(parts) < 3:
                sys.exit("TSV 格式不对: " + repr(ln[:80]))
            trans[parts[0]] = (parts[1], parts[2])

m = json.load(io.open(MANIFEST, encoding="utf-8"))
n_fill = n_miss = n_bad = 0
seen = set()
by_kind = {}
for rec in m["items"]:
    rid = rec["id"]
    if rid in NOT_FORMULA:
        if not rec.get("latex"):
            rec["skip"] = NOT_FORMULA[rid]
            n_bad += 1
        continue
    if rid in trans:
        rec["latex"] = trans[rid][0]
        rec["trans_confidence"] = trans[rid][1]
        if rid in CLIPPED:
            rec["clipped"] = True
        seen.add(rid)
        n_fill += 1
        by_kind[rec["kind"]] = by_kind.get(rec["kind"], 0) + 1
    elif not rec.get("latex"):
        n_miss += 1

json.dump(m, io.open(MANIFEST, "w", encoding="utf-8"),
          ensure_ascii=False, indent=1)

extra = [k for k in trans if k not in seen]
print("本次填入:", n_fill, dict(by_kind))
print("误检跳过:", n_bad, " 尚未转写:", n_miss)
if extra:
    print("TSV 里有但清单中找不到 id:", extra[:10])
