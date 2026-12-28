#!/usr/bin/env python3
"""Locate display-equation regions from source TeX and rendered PDF evidence.

This is a page/bbox locator, not ground truth.  It maps explicitly supplied
source environments to equation numbers visible in the PDF text layer, expands
each region to the surrounding ink, and preserves source TeX plus page crops.
Every result remains unreviewed until a human checks the original page.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path
import re

import fitz
from PIL import Image, ImageDraw


NUMBER = re.compile(
    r"^(.*?)\("
    r"([0-9]+(?:\.[0-9]+)?[a-zA-Z]?)"
    r"\)[^\w()]*$"
)


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _text_lines(page):
    lines = []
    for block in page.get_text("dict")["blocks"]:
        for line in block.get("lines", []):
            text = "".join(
                span.get("text", "") for span in line.get("spans", [])
            ).strip()
            if not text:
                continue
            lines.append({
                "bbox": [round(value, 4) for value in line["bbox"]],
                "text": text,
            })
    return lines


def _ink_bbox(page, candidate, page_width, page_height):
    """Return conservative ink bounds around a line's row and equation number."""
    x0, y0, x1, y1 = candidate
    top = max(0.0, y0 - 28.0)
    bottom = min(page_height, y1 + 28.0)
    left = max(0.0, min(x0, 100.0))
    right = min(page_width, max(x1, page_width - 100.0))
    row = fitz.Rect(left, top, right, bottom)
    drawings = page.get_drawings()
    ink_rects = []
    for drawing in drawings:
        rect = drawing.get("rect")
        if rect is not None and (rect & row).get_area() > 0:
            ink_rects.append(rect)
    if ink_rects:
        union = fitz.Rect(ink_rects[0])
        for rect in ink_rects[1:]:
            union |= rect
        left = min(left, union.x0)
        right = max(right, union.x1)
        top = min(top, union.y0)
        bottom = max(bottom, union.y1)
    return [
        round(max(0.0, left), 4),
        round(max(0.0, top), 4),
        round(min(page_width, right), 4),
        round(min(page_height, bottom), 4),
    ]


def _render_crop(page, bbox, destination, pad=28):
    width, height = page.rect.width, page.rect.height
    clip = fitz.Rect(
        max(0.0, bbox[0] - pad),
        max(0.0, bbox[1] - pad),
        min(width, bbox[2] + pad),
        min(height, bbox[3] + pad),
    )
    pix = page.get_pixmap(matrix=fitz.Matrix(2.5, 2.5), clip=clip, alpha=False)
    image = Image.frombytes("RGB", [pix.width, pix.height], pix.samples)
    draw = ImageDraw.Draw(image)
    scale = 2.5
    draw.rectangle(
        (
            int((bbox[0] - clip.x0) * scale),
            int((bbox[1] - clip.y0) * scale),
            int((bbox[2] - clip.x0) * scale),
            int((bbox[3] - clip.y0) * scale),
        ),
        outline="#b00020",
        width=3,
    )
    image.save(destination)
    return str(destination)


def locate(source_rows, source_path, pdf_path, crop_dir):
    source_path = Path(source_path)
    pdf_path = Path(pdf_path)
    crop_dir = Path(crop_dir)
    crop_dir.mkdir(parents=True, exist_ok=True)
    text = source_path.read_text(encoding="utf-8-sig")
    source_lines = text.splitlines()
    number_rows = {}
    for row in source_rows:
        start = row["source_line"]
        end = row["end_line"]
        body = "\n".join(source_lines[start - 1:end])
        explicit = re.findall(r"\\tag\*?\s*\{([^{}]+)\}", body)
        has_label = bool(re.search(r"\\label\s*\{", body))
        if explicit:
            explicit = list(explicit)
        source_text = " ".join(
            re.sub(r"\\label\s*\{[^{}]+\}", " ", part)
            for part in re.split(
                r"\\begin\{(?:equation|eqnarray|align|gather|multline)\*?\}"
                r"|\\end\{(?:equation|eqnarray|align|gather|multline)\*?\}",
                body,
            )
        )
        source_text = re.sub(r"\\[A-Za-z@]+", " ", source_text)
        source_text = re.sub(r"[^0-9]+", " ", source_text)
        implicit = source_text.split()
        if explicit:
            source_number = explicit
            source_number_kind = "explicit_tag"
        elif len(implicit) == 1 and not has_label:
            source_number = implicit
            source_number_kind = "sole_numeric_token"
        else:
            source_number = []
            source_number_kind = "requires_visual_numbering_review"
        number_rows[row["source_line"]] = {
            "numbers": source_number,
            "kind": source_number_kind,
            "raw_numeric_tokens": implicit,
        }

    output_rows = []
    number_observations = Counter()
    with fitz.open(pdf_path) as document:
        page_lines = {
            page_no: _text_lines(page)
            for page_no, page in enumerate(document)
        }
        for row in source_rows:
            number_evidence = number_rows[row["source_line"]]
            source_number = number_evidence["numbers"]
            matches = []
            for page_no, lines in page_lines.items():
                for line_no, line in enumerate(lines):
                    match = NUMBER.fullmatch(line["text"])
                    if not match:
                        continue
                    number = match.group(2)
                    number_observations[number] += 1
                    if not source_number:
                        continue
                    if number in source_number:
                        matches.append((page_no, line_no, number, line))
            pages = sorted({page_no + 1 for page_no, _, _, _ in matches})
            if matches:
                page_no, line_no, number, number_line = matches[0]
                lines = page_lines[page_no]
                same_row = [
                    line for line in lines
                    if abs((line["bbox"][1] + line["bbox"][3]) / 2
                           - (number_line["bbox"][1] + number_line["bbox"][3]) / 2)
                    <= 24
                    and line["bbox"][0] < number_line["bbox"][0]
                ]
                x0 = min(line["bbox"][0] for line in same_row) if same_row else 0.0
                y0 = min(line["bbox"][1] for line in same_row + [number_line])
                x1 = number_line["bbox"][2]
                y1 = max(line["bbox"][3] for line in same_row + [number_line])
                bbox = _ink_bbox(
                    document[page_no],
                    [x0, y0, x1, y1],
                    document[page_no].rect.width,
                    document[page_no].rect.height,
                )
                crop_name = (
                    f"source-line-{row['source_line']:03d}"
                    f"-pdf-page-{page_no + 1:03d}.png"
                )
                crop = _render_crop(
                    document[page_no],
                    bbox,
                    crop_dir / crop_name,
                )
            else:
                page_no = None
                number = None
                bbox = None
                crop = None
            output_rows.append({
                "locator_id": f"LN-SRC-{row['source_line']:03d}",
                "source_path": source_path.as_posix(),
                "source_line": row["source_line"],
                "end_line": row["end_line"],
                "environment": row["environment"],
                "row_count": row["row_count"],
                "labels": row.get("labels") or [],
                "tags": row.get("tags") or [],
                "source_equation_numbers": source_number,
                "source_number_evidence": number_evidence["kind"],
                "source_numeric_tokens": number_evidence["raw_numeric_tokens"],
                "source_latex": row["latex"],
                "pdf_page_candidates": pages,
                "pdf_page": page_no + 1 if page_no is not None else None,
                "pdf_page_index": page_no,
                "equation_number_evidence": number,
                "bbox": bbox,
                "crop": crop,
                "source_reading_complete": False,
                "boundary_decision": None,
                "human_reviewed": False,
                "formal_ground_truth": False,
                "status": "source_and_page_located_requires_human_review",
            })
        for row in output_rows:
            if row["pdf_page"] is not None:
                continue
            row["status"] = (
                "locator_unresolved_requires_visual_source_and_page_review"
            )
    return {
        "schema_version": 1,
        "document_id": "1607.06450",
        "source_path": source_path.as_posix(),
        "source_sha256": sha256(source_path),
        "pdf_path": pdf_path.as_posix(),
        "pdf_sha256": sha256(pdf_path),
        "locator_method": "explicit_source_tags_plus_pdf_equation_number",
        "model_candidates_used": False,
        "formal_ground_truth": False,
        "page_mapping_complete": False,
        "human_reviewed_count": 0,
        "source_environment_count": len(output_rows),
        "source_row_count": sum(row["row_count"] for row in output_rows),
        "located_environment_count": sum(
            row["pdf_page"] is not None for row in output_rows
        ),
        "located_row_count": sum(
            row["row_count"] for row in output_rows if row["pdf_page"] is not None
        ),
        "pdf_equation_number_observation_counts": dict(
            sorted(
                number_observations.items(),
                key=lambda item: (
                    float(re.match(r"[0-9]+(?:\.[0-9]+)?", item[0]).group(0)),
                    item[0],
                ),
            )
        ),
        "inferred_from_source_order_count": 0,
        "release_metric_ready": False,
        "rows": output_rows,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--pdf", type=Path, required=True)
    parser.add_argument("--crop-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    inventory = json.loads(args.inventory.read_text(encoding="utf-8-sig"))
    source_rows = [
        row for row in inventory["formulas"]
        if Path(row["source_path"]).name == args.source.name
    ]
    if not source_rows:
        raise ValueError("inventory contains no rows for the supplied source")
    payload = locate(
        source_rows,
        args.source,
        args.pdf,
        args.crop_dir,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "source_environment_count": payload["source_environment_count"],
        "source_row_count": payload["source_row_count"],
        "located_environment_count": payload["located_environment_count"],
        "located_row_count": payload["located_row_count"],
        "human_reviewed_count": payload["human_reviewed_count"],
        "release_metric_ready": payload["release_metric_ready"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
