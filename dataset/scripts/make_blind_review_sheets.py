#!/usr/bin/env python3
"""Create first-pass blind review material for formula annotations.

The blind material deliberately omits model LaTeX, model status, confidence,
and candidate bounding boxes. It contains a page-by-page source sweep plus
anonymous context crops for the existing candidate queue. The mapping from a
blind token to a candidate id is stored separately for the second pass.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import fitz
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parents[2]


def _font(size):
    try:
        return ImageFont.truetype("C:/Windows/Fonts/arial.ttf", size)
    except OSError:
        return ImageFont.load_default()


def _save_page_sweeps(registry, output, root=ROOT):
    page_index = []
    page_dir = output / "pages"
    page_dir.mkdir(parents=True, exist_ok=True)
    for source in registry["sources"]:
        if (
            source.get("source_type") == "external_public_human_annotations"
            or not str(source.get("path") or "").lower().endswith(".pdf")
        ):
            continue
        pdf_path = Path(root) / source["path"]
        source_dir = page_dir / source["document_id"]
        source_dir.mkdir(parents=True, exist_ok=True)
        with fitz.open(pdf_path) as doc:
            for page_no, page in enumerate(doc):
                pix = page.get_pixmap(matrix=fitz.Matrix(1.35, 1.35), alpha=False)
                path = source_dir / f"page-{page_no + 1:03d}.png"
                pix.save(path)
                page_index.append({
                    "token": f"PAGE-{len(page_index) + 1:04d}",
                    "document_id": source["document_id"],
                    "page": page_no,
                    "image": str(path.relative_to(output)),
                    "reviewed": False,
                    "notes": "independent page sweep; record missed formulas and false detections",
                })
    (output / "page-index.json").write_text(json.dumps(page_index, ensure_ascii=False, indent=2), encoding="utf-8")
    return page_index


def _save_candidate_crops(truth, output):
    crop_dir = output / "candidates"
    crop_dir.mkdir(parents=True, exist_ok=True)
    mapping = []
    font = _font(20)
    for row_no, row in enumerate(truth.get("formulas", []), 1):
        source = ROOT / "dataset" / ("holdout" if row["split"] == "holdout" else row["split"]) / f"{row['document_id']}.pdf"
        if not source.is_file():
            continue
        try:
            with fitz.open(source) as doc:
                page_no = int(row["page"])
                page = doc[page_no]
                x0, y0, x1, y1 = map(float, row["bbox"])
                rect = fitz.Rect(x0, y0, x1, y1)
                clip = rect + (-80, -45, 80, 45)
                clip = clip & page.rect
                pix = page.get_pixmap(matrix=fitz.Matrix(2, 2), clip=clip, alpha=False)
        except Exception:
            continue
        image = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
        draw = ImageDraw.Draw(image)
        scale = 2.0
        bx0 = max(0, int((rect.x0 - clip.x0) * scale))
        by0 = max(0, int((rect.y0 - clip.y0) * scale))
        bx1 = min(image.width - 1, int((rect.x1 - clip.x0) * scale))
        by1 = min(image.height - 1, int((rect.y1 - clip.y0) * scale))
        draw.rectangle((bx0, by0, bx1, by1), outline="#cc0000", width=3)
        token = f"BLIND-{row_no:05d}"
        draw.rectangle((4, 4, min(image.width - 4, 190), 34), fill="white")
        draw.text((8, 8), f"{token}  page {page_no + 1}", fill="#111111", font=font)
        path = crop_dir / f"{token}.png"
        image.save(path)
        mapping.append({
            "token": token,
            "formula_id": row["formula_id"],
            "document_id": row["document_id"],
            "page": page_no,
            "bbox": row["bbox"],
            "inline": bool(row.get("inline")),
            "image": str(path.relative_to(output)),
            "reviewed": False,
            "recognition_correct": None,
            "export_editable": None,
            "export_correct": None,
            "notes": "blind first pass; do not consult model LaTeX before recording source reading",
        })
    (output / "candidate-mapping.json").write_text(json.dumps(mapping, ensure_ascii=False, indent=2), encoding="utf-8")
    return mapping


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    registry = json.loads((ROOT / "dataset/annotations/source_registry.json").read_text(encoding="utf-8"))
    truth = json.loads(args.truth.read_text(encoding="utf-8"))
    args.output_dir.mkdir(parents=True, exist_ok=True)
    pages = _save_page_sweeps(registry, args.output_dir)
    candidates = _save_candidate_crops(truth, args.output_dir)
    summary = {
        "blind": True,
        "documents": len({row["document_id"] for row in pages}),
        "pages": len(pages),
        "candidate_crops": len(candidates),
        "model_latex_included": False,
        "model_status_included": False,
        "independent_page_sweep_required": True,
        "second_pass_mapping": "candidate-mapping.json",
    }
    (args.output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
