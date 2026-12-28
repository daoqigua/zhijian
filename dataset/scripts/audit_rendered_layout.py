#!/usr/bin/env python3
"""Audit rendered PDFs for blank pages, overflow, and sparse final pages."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

import fitz


DEFAULT_MAX_FINAL_INK_RATIO = 0.10


def _block_ink(block, page_width, page_height):
    x0, y0, x1, y1 = map(float, block[:4])
    width = max(0.0, min(x1, page_width) - max(x0, 0.0))
    height = max(0.0, min(y1, page_height) - max(y0, 0.0))
    return width * height


def audit_pdf(path, max_final_ink_ratio=DEFAULT_MAX_FINAL_INK_RATIO):
    if not 0 <= max_final_ink_ratio <= 1:
        raise ValueError("max_final_ink_ratio must be between 0 and 1")
    path = Path(path)
    pages = []
    with fitz.open(path) as document:
        if document.page_count == 0:
            raise ValueError(f"{path}: PDF has no pages")
        for page_number, page in enumerate(document):
            blocks = [
                block for block in page.get_text("blocks")
                if str(block[4]).strip()
            ]
            page_area = page.rect.width * page.rect.height
            text = page.get_text().strip()
            overflow = []
            for block in blocks:
                x0, y0, x1, y1, value = (
                    float(block[0]),
                    float(block[1]),
                    float(block[2]),
                    float(block[3]),
                    str(block[4]).strip(),
                )
                if (
                    x0 < -0.5
                    or y0 < -0.5
                    or x1 > page.rect.width + 0.5
                    or y1 > page.rect.height + 0.5
                ):
                    overflow.append({
                        "bbox": [x0, y0, x1, y1],
                        "text": value[:120],
                    })
            ink_ratio = (
                sum(
                    _block_ink(block, page.rect.width, page.rect.height)
                    for block in blocks
                )
                / page_area
            )
            pages.append({
                "page": page_number,
                "page_number": page_number + 1,
                "blocks": len(blocks),
                "text_characters": len(text),
                "ink_ratio": ink_ratio,
                "blank": not blocks and not text,
                "overflow": overflow,
                "sparse_final_page": False,
            })
    if len(pages) > 1:
        pages[-1]["sparse_final_page"] = (
            pages[-1]["ink_ratio"] <= max_final_ink_ratio
        )
    return {
        "schema_version": 1,
        "pdf": str(path),
        "page_count": len(pages),
        "blank_pages": [
            page["page"] for page in pages if page["blank"]
        ],
        "overflow_pages": [
            page["page"] for page in pages if page["overflow"]
        ],
        "sparse_final_page": pages[-1]["sparse_final_page"],
        "max_final_ink_ratio": max_final_ink_ratio,
        "layout_visually_reviewed": False,
        "layout_correctness": "unresolved",
        "pages": pages,
    }


def audit_directory(root, max_final_ink_ratio=DEFAULT_MAX_FINAL_INK_RATIO):
    root = Path(root)
    pdfs = sorted(root.glob("*.pdf"))
    if not pdfs:
        raise ValueError(f"{root}: no rendered PDFs found")
    reports = [
        audit_pdf(path, max_final_ink_ratio=max_final_ink_ratio)
        for path in pdfs
    ]
    return {
        "schema_version": 1,
        "root": str(root),
        "documents": len(reports),
        "pages": sum(report["page_count"] for report in reports),
        "blank_page_count": sum(len(report["blank_pages"]) for report in reports),
        "overflow_page_count": sum(
            len(report["overflow_pages"]) for report in reports
        ),
        "sparse_final_page_count": sum(
            report["sparse_final_page"] for report in reports
        ),
        "layout_visually_reviewed": False,
        "layout_correctness": "unresolved",
        "documents_reports": reports,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--max-final-ink-ratio",
        type=float,
        default=DEFAULT_MAX_FINAL_INK_RATIO,
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        result = audit_directory(
            args.input_dir,
            max_final_ink_ratio=args.max_final_ink_ratio,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps({
            "documents": result["documents"],
            "pages": result["pages"],
            "blank_page_count": result["blank_page_count"],
            "overflow_page_count": result["overflow_page_count"],
            "sparse_final_page_count": result["sparse_final_page_count"],
            "layout_correctness": result["layout_correctness"],
        }, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
