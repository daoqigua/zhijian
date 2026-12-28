#!/usr/bin/env python3
"""Render candidate boxes onto every source PDF page for detection review.

The rendered pages are an annotation aid. They intentionally cover pages with
no candidates so a reviewer can find formulas the model missed. No candidate
is marked as ground truth by this script.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
import math
from pathlib import Path
import sys

import fitz
from PIL import Image, ImageDraw, ImageFont


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _font(size):
    candidates = (
        'C:/Windows/Fonts/arialbd.ttf',
        'C:/Windows/Fonts/arial.ttf',
    )
    for candidate in candidates:
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            pass
    return ImageFont.load_default()


def _parse_pdf_map(values):
    result = {}
    for value in values:
        if '=' not in value:
            raise ValueError('--pdf must use DOCUMENT_ID=PATH')
        document_id, path = value.split('=', 1)
        document_id, path = document_id.strip(), Path(path).expanduser().resolve()
        if not document_id or document_id in result:
            raise ValueError(f'invalid or duplicate --pdf document id: {document_id!r}')
        if not path.is_file() or path.suffix.lower() != '.pdf':
            raise ValueError(f'--pdf source does not exist or is not a PDF: {path}')
        result[document_id] = path
    return result


def _valid_bbox(value, page):
    if not isinstance(value, list) or len(value) != 4:
        return None
    if not all(
        isinstance(number, (int, float))
        and not isinstance(number, bool)
        and math.isfinite(number)
        for number in value
    ):
        return None
    rect = fitz.Rect(value) & page.rect
    return rect if not rect.is_empty and rect.width > 0 and rect.height > 0 else None


def render_document(
    document_id,
    pdf_path,
    rows,
    output_dir,
    *,
    scale=2.0,
    page_from=None,
    page_to=None,
):
    output_dir.mkdir(parents=True, exist_ok=True)
    by_page = defaultdict(list)
    for row in rows:
        by_page[int(row['page'])].append(row)
    font = _font(max(12, int(12 * scale)))
    page_candidates = {}
    with fitz.open(pdf_path) as pdf:
        first = 0 if page_from is None else max(0, page_from)
        last = pdf.page_count - 1 if page_to is None else min(pdf.page_count - 1, page_to)
        if first > last:
            raise ValueError(f'{document_id}: empty page range {first}..{last}')
        for page_index in range(first, last + 1):
            page = pdf[page_index]
            candidates = sorted(
                by_page.get(page_index, []),
                key=lambda row: (
                    float(row['bbox'][1]),
                    float(row['bbox'][0]),
                    str(row.get('formula_id') or ''),
                ),
            )
            matrix = fitz.Matrix(scale, scale)
            pixmap = page.get_pixmap(matrix=matrix, alpha=False)
            image = Image.frombytes('RGB', (pixmap.width, pixmap.height), pixmap.samples)
            draw = ImageDraw.Draw(image, 'RGBA')
            ids = []
            for number, row in enumerate(candidates, 1):
                rect = _valid_bbox(row.get('bbox'), page)
                if rect is None:
                    continue
                candidate_id = str(row.get('formula_id') or f'candidate-{number}')
                ids.append(candidate_id)
                box = [
                    round(rect.x0 * scale),
                    round(rect.y0 * scale),
                    round(rect.x1 * scale),
                    round(rect.y1 * scale),
                ]
                draw.rectangle(box, outline=(220, 30, 30, 230), width=max(2, round(scale)))
                label = f'{number} {candidate_id}'
                text_box = draw.textbbox((box[0] + 2, max(0, box[1] - font.size - 4)), label, font=font)
                draw.rectangle(
                    (text_box[0] - 2, text_box[1] - 1, text_box[2] + 2, text_box[3] + 1),
                    fill=(255, 255, 230, 220),
                )
                draw.text(
                    (box[0] + 2, max(0, box[1] - font.size - 4)),
                    label,
                    fill=(150, 0, 0, 255),
                    font=font,
                )
            path = output_dir / f'page-{page_index + 1:02d}.png'
            image.save(path, optimize=True)
            page_candidates[str(page_index)] = ids
    return {
        'document_id': document_id,
        'pdf': str(pdf_path),
        'source_sha256': sha256(pdf_path),
        'pages': last - first + 1,
        'page_range': [first, last],
        'candidates': sum(len(value) for value in by_page.values()
                          if first <= value[0]['page'] <= last),
        'page_candidates': page_candidates,
        'output_dir': str(output_dir),
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--truth', required=True, type=Path)
    parser.add_argument('--pdf', action='append', required=True,
                        help='DOCUMENT_ID=PATH; repeat for each source')
    parser.add_argument('--output-dir', required=True, type=Path)
    parser.add_argument('--scale', type=float, default=2.0)
    parser.add_argument('--document', action='append', default=[],
                        help='render only this document id; repeat as needed')
    parser.add_argument('--page-from', type=int)
    parser.add_argument('--page-to', type=int)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not math.isfinite(args.scale) or not 0.5 <= args.scale <= 5:
        parser.error('--scale must be a finite value from 0.5 to 5')
    if args.page_from is not None and args.page_from < 0:
        parser.error('--page-from must be nonnegative')
    if args.page_to is not None and args.page_from is not None and args.page_to < args.page_from:
        parser.error('--page-to must be greater than or equal to --page-from')
    try:
        pdfs = _parse_pdf_map(args.pdf)
        truth = json.loads(args.truth.resolve().read_text(encoding='utf-8-sig'))
        rows = truth.get('formulas', [])
        if not isinstance(rows, list):
            raise ValueError('truth formulas must be a list')
        selected = set(args.document)
        if selected and not selected <= set(pdfs):
            raise ValueError(f'unknown requested documents: {sorted(selected - set(pdfs))}')
        if not selected:
            selected = set(pdfs)
        output_root = args.output_dir.resolve()
        if output_root.exists() and any(output_root.iterdir()):
            raise ValueError('output directory must be new or empty')
        manifest = {
            'schema_version': 1,
            'truth': str(args.truth.resolve()),
            'truth_sha256': sha256(args.truth.resolve()),
            'warning': 'Rendered boxes are model candidates, not ground truth; inspect every page for missed formulas and false detections.',
            'documents': [],
        }
        for document_id in sorted(selected):
            document_rows = [
                row for row in rows
                if str(row.get('document_id') or row.get('source_group') or '') == document_id
            ]
            pdf_path = pdfs[document_id]
            digest = sha256(pdf_path)
            for row in document_rows:
                if row.get('source_sha256') != digest:
                    raise ValueError(
                        f'{row.get("formula_id")}: source_sha256 does not match {document_id}'
                    )
                page = row.get('page')
                if type(page) is not int or page < 0:
                    raise ValueError(f'{row.get("formula_id")}: invalid page')
            manifest['documents'].append(
                render_document(
                    document_id,
                    pdf_path,
                    document_rows,
                    output_root / document_id,
                    scale=args.scale,
                    page_from=args.page_from,
                    page_to=args.page_to,
                )
            )
        output_root.mkdir(parents=True, exist_ok=True)
        (output_root / 'manifest.json').write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        print(output_root / 'manifest.json')
        return 0
    except (OSError, ValueError, TypeError, KeyError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
