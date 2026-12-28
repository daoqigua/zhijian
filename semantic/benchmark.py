"""Original, reproducible formula fixtures and conservative one-to-one matching."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

from .pipeline import atomic_json


def reference_formulas():
    rows = []
    patterns = [
        r'x_{N}^{2}+y_{N}^{2}=z_{N}^{2}',
        r'\frac{x+N}{1+x^{2}}',
        r'\sqrt{N+x^{2}}',
        r'\int_{0}^{N}x^{2}\,dx=\frac{N^{3}}{3}',
        r'\sum_{k=1}^{N}k=\frac{N(N+1)}{2}',
        r'\lim_{x\to 0}\frac{\sin(Nx)}{x}=N',
        r'\begin{pmatrix}N&1\\0&N+1\end{pmatrix}',
        r'f_{N}(x)=\begin{cases}x^{2},&x\geq 0\\-x,&x<0\end{cases}',
        r'\frac{d}{dx}\left(e^{Nx}\right)=Ne^{Nx}',
        r'\frac{1}{N+\frac{1}{x+1}}',
    ]
    for page in range(30):
        group = page // 3
        for index in range(10):
            number = page * 10 + index + 1
            rows.append({'formula_id': f'F{number:04d}', 'page': page,
                         'latex': patterns[(index + page) % len(patterns)].replace('N', str(page + 1)),
                         'inline': index < 5, 'source_group': f'original-{group}',
                         'split': 'holdout' if group >= 6 else 'calibration'})
    return rows


def _iou(a, b):
    x0,y0,x1,y1 = max(a[0],b[0]),max(a[1],b[1]),min(a[2],b[2]),min(a[3],b[3])
    inter = max(0,x1-x0)*max(0,y1-y0)
    union = max(0,a[2]-a[0])*max(0,a[3]-a[1])+max(0,b[2]-b[0])*max(0,b[3]-b[1])-inter
    return inter / union if union else 0


def match_formulas(predictions, annotations, threshold=0.5):
    """Maximum-overlap one-to-one matching; every reference retains a row.

    Matches are computed per page with maximum-weight bipartite assignment and
    discarded below the IoU threshold, so a nearby but non-overlapping formula
    can no longer absorb a miss.
    """
    remaining = {}
    for pi, p in enumerate(predictions):
        for gi, g in enumerate(annotations):
            if p.get('page') == g.get('page') and p.get('bbox') and g.get('bbox'):
                score = _iou(p['bbox'], g['bbox'])
                if score >= threshold:
                    remaining.setdefault(p.get('page'), []).append((score, pi, gi))
    from scipy.optimize import linear_sum_assignment
    assigned = {}
    for page in sorted(remaining, key=lambda value: (value is None, value)):
        groups = remaining[page]
        if not groups:
            continue
        pred_ids = sorted({pi for _, pi, _ in groups})
        ref_ids = sorted({gi for _, _, gi in groups})
        pred_pos = {value: index for index, value in enumerate(pred_ids)}
        ref_pos = {value: index for index, value in enumerate(ref_ids)}
        weights = [[0.0] * len(pred_ids) for _ in ref_ids]
        for score, pi, gi in groups:
            weights[ref_pos[gi]][pred_pos[pi]] = score
        rows, columns = linear_sum_assignment(weights, maximize=True)
        for row, column in zip(rows, columns):
            score = weights[row][column]
            if score >= threshold and score > 0:
                assigned[ref_ids[row]] = (predictions[pred_ids[column]], score)
    return [{'reference': g, 'prediction': assigned.get(i, (None, 0))[0],
             'overlap': assigned.get(i, (None, 0))[1]} for i, g in enumerate(annotations)]


def generate_fixture(directory, tex_engine='xelatex'):
    """Compile original TeX with source-position ground truth, never model pseudo-labels."""
    directory = Path(directory).resolve();directory.mkdir(parents=True,exist_ok=True)
    formulas = reference_formulas()
    header = r'''\documentclass[12pt,a4paper]{article}
\usepackage[margin=2.5cm]{geometry}
\usepackage{amsmath,amssymb,fontspec,xeCJK,zref-savepos}
\setmainfont{Times New Roman}\setCJKmainfont{SimSun}
\setlength{\parindent}{0pt}\setlength{\parskip}{7pt}
\newsavebox{\formbox}
\newwrite\dimfile\immediate\openout\dimfile=dimensions.tsv
\newcommand{\fm}[2]{\sbox{\formbox}{$\displaystyle #2$}\immediate\write\dimfile{#1|\the\wd\formbox|\the\ht\formbox|\the\dp\formbox}\leavevmode\zsavepos{#1-start}\usebox{\formbox}\zsavepos{#1-end}}
\begin{document}
'''
    body = []
    for page in range(30):
        body.append(r'\section*{数学结构重建测试 '+str(page+1)+'}')
        body.append(r'本页包含行内公式、独立公式与不同的数学结构。以下公式来自可复现的源代码。\par')
        for f in formulas[page*10:(page+1)*10]:
            math = r'\fm{'+f['formula_id']+'}{'+f['latex']+'}'
            if f['inline']:
                body.append(f['formula_id']+r'：在正文中计算 '+math+r'，保持前后文字的正确顺序。\par')
            else:
                body.append(f['formula_id']+r'：\par\begin{center}'+math+r'\end{center}')
        if page < 29:body.append(r'\newpage')
    tex = directory/'original_formulas.tex'
    tex.write_text(header+'\n'.join(body)+'\n\\end{document}\n',encoding='utf-8')
    cmd = [tex_engine,'--disable-installer','-interaction=nonstopmode','-halt-on-error',str(tex)]
    for _ in range(2):
        p = subprocess.run(cmd,cwd=directory,capture_output=True,timeout=180)
        (directory/'compile.log').write_bytes(p.stdout+p.stderr)
        if p.returncode:raise RuntimeError('Benchmark TeX compilation failed; see '+str(directory/'compile.log'))
    import fitz
    pdf_path=directory/'original_formulas.pdf';pdf=fitz.open(pdf_path)
    if len(pdf)!=30:raise ValueError(f'Expected 30 fixture pages, obtained {len(pdf)}; fix layout before evaluation')
    aux=(directory/'original_formulas.aux').read_text(encoding='utf-8')
    locations={m[0]:(int(m[1]),int(m[2])) for m in re.findall(
        r'\\zref@newlabel\{([^}]+)\}\{\\posx\{(\d+)\}\\posy\{(\d+)\}',aux)}
    dimensions = {}
    for line in (directory/'dimensions.tsv').read_text().splitlines():
        key, width, height, depth = line.split('|')
        dimensions[key] = tuple(float(v.removesuffix('pt'))*72/72.27
                                for v in (width,height,depth))
    digest=hashlib.sha256(pdf_path.read_bytes()).hexdigest()
    scale=72/(72.27*65536)
    for f in formulas:
        start=locations.get(f['formula_id']+'-start');end=locations.get(f['formula_id']+'-end')
        if not start or not end:raise ValueError('Missing TeX source position for '+f['formula_id'])
        baseline=pdf[f['page']].rect.height-start[1]*scale
        left,right=start[0]*scale,end[0]*scale
        # Exact TeX box dimensions avoid accidentally labelling neighboring lines.
        _, height, depth = dimensions[f['formula_id']]
        f['bbox']=[left-1,max(0,baseline-height-1),right+1,
                   min(pdf[f['page']].rect.height,baseline+depth+1)]
        f['source_sha256']=digest
    pdf.close()
    atomic_json(directory/'ground_truth.json',{'origin':'original TeX source with zref positions',
                'source_pdf':str(pdf_path),'source_sha256':digest,'formulas':formulas,
                'human_adjudicated':False})
    return pdf_path


if __name__=='__main__':
    import argparse
    ap=argparse.ArgumentParser();ap.add_argument('directory');args=ap.parse_args()
    print(generate_fixture(args.directory))
