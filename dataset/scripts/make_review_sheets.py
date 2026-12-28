# -*- coding: utf-8 -*-
import argparse
import json
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]
parser = argparse.ArgumentParser(description='Build visual review sheets for holdout formulas.')
parser.add_argument('--truth', type=Path,
                    default=ROOT / 'dataset/annotations/ground_truth.json')
parser.add_argument('--work-dir', type=Path,
                    default=ROOT / '.runtime/holdout-work')
parser.add_argument('--judge-report', type=Path)
parser.add_argument('--output-dir', type=Path)
parser.add_argument('--ir', action='append', default=[],
                    help='Formula IR as SOURCE_GROUP=PATH; repeat for multiple documents')
parser.add_argument('--include-match', action='store_true',
                    help='Include text-layer matches instead of only reviewing residual formulas')
args = parser.parse_args()
work = args.work_dir
outdir = args.output_dir or (work / 'review-sheets')
judge_report = args.judge_report or (work / 'judge-report.json')
outdir.mkdir(parents=True, exist_ok=True)
with args.truth.open(encoding='utf-8') as handle:
    gt = json.load(handle)
with judge_report.open(encoding='utf-8') as handle:
    rep = json.load(handle)
irs = {}
ir_paths = {}
for value in args.ir:
    if '=' not in value:
        parser.error('--ir must use SOURCE_GROUP=PATH')
    group, path = value.split('=', 1)
    ir_paths[group] = Path(path)
if args.ir:
    for sg, path in ir_paths.items():
        with path.open(encoding='utf-8') as handle:
            d = json.load(handle)
        irs[sg] = d['formulas']
else:
    for sg in ('1412.6980v7', '1502.03167v2'):
        with (work / f'{sg}.semantic.json').open(encoding='utf-8') as handle:
            d = json.load(handle)
        irs[sg] = d['formulas']

# order-aligned mapping gt -> ir per source group
order = {}
for sg in irs:
    rows = sorted([r for r in gt['formulas'] if r['source_group'] == sg], key=lambda r: r['formula_id'])
    order[sg] = dict(zip([r['formula_id'] for r in rows], irs[sg]))

skip = set()
if not args.ir:
    skip = set(f'1412.6980v7-P{i:04d}' for i in range(18, 31))  # algorithm-1 rows verified earlier
    skip |= {'1412.6980v7-P0000', '1412.6980v7-P0001', '1412.6980v7-P0002'}
    skip |= set(f'1502.03167v2-P{i:04d}' for i in range(188, 223))  # table asterisk FPs, checked separately

items = []
for sg, rows in rep.items():
    for r in rows:
        if (r['status'] == 'match' and not args.include_match) or r['formula_id'] in skip:
            continue
        ir = order[sg].get(r['formula_id'])
        if not ir:
            continue
        items.append((r, ir))

try:
    font = ImageFont.truetype('C:/Windows/Fonts/arial.ttf', 20)
    fontb = ImageFont.truetype('C:/Windows/Fonts/arialbd.ttf', 22)
except OSError:
    font = fontb = ImageFont.load_default()

TW, TH, LAT = 640, 250, 88
COLS, ROWS = 2, 3
index = []
per = COLS * ROWS
for n in range(0, len(items), per):
    chunk = items[n:n + per]
    sheet = Image.new('RGB', (TW * COLS, (TH + LAT) * ROWS), 'white')
    draw = ImageDraw.Draw(sheet)
    meta = []
    for i, (r, ir) in enumerate(chunk):
        cx, cy = (i % COLS) * TW, (i // COLS) * (TH + LAT)
        draw.rectangle([cx, cy, cx + TW - 2, cy + TH + LAT - 2], outline='#999999')
        try:
            im = Image.open(ir['crop']).convert('RGB')
        except Exception:
            im = Image.new('RGB', (10, 10), '#eee')
        scale = min((TW - 12) / im.width, (TH - 26) / im.height)
        nw, nh = max(1, int(im.width * scale)), max(1, int(im.height * scale))
        im = im.resize((nw, nh), Image.LANCZOS)
        sheet.paste(im, (cx + (TW - nw) // 2, cy + 24 + (TH - 26 - nh) // 2))
        head = f"{r['formula_id']} p{r['page']} {'INL' if r['inline'] else 'DIS'} {r['status']}"
        draw.text((cx + 6, cy + 3), head, fill='#003366', font=fontb)
        lines = [r['latex'][j:j + 92] for j in range(0, min(len(r['latex']), 276), 92)] or ['']
        for k, line in enumerate(lines[:3]):
            draw.text((cx + 6, cy + TH + 2 + k * 27), line, fill='#111111', font=font)
        meta.append(r['formula_id'])
    path = outdir / f'sheet-{n // per + 1:02d}.png'
    sheet.save(path)
    index.append({'sheet': path.name, 'ids': meta})

with (outdir / 'index.json').open('w', encoding='utf-8') as handle:
    json.dump(index, handle, ensure_ascii=False, indent=1)
print('records:', len(items), 'sheets:', len(index))
