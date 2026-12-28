#!/usr/bin/env python3
"""Audit IBEM source truth bboxes without treating them as model verdicts.

Official split formulas can occur in several places on one page.  Their
group-level bbox is the union of fragments and therefore is not a tight box.
This audit preserves every official formula and reports geometry separately
from current-converter correctness.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_box(box):
    return (
        isinstance(box, list)
        and len(box) == 4
        and all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            for value in box
        )
        and box[2] > box[0]
        and box[3] > box[1]
    )


def _union(boxes):
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _max_gap(boxes):
    maximum = 0.0
    for index, first in enumerate(boxes):
        for second in boxes[index + 1:]:
            gap_x = max(
                0.0,
                max(first[0], second[0]) - min(first[2], second[2]),
            )
            gap_y = max(
                0.0,
                max(first[1], second[1]) - min(first[3], second[3]),
            )
            maximum = max(maximum, gap_x, gap_y)
    return maximum


def audit(manifest, image_root=None):
    errors = []
    pages = manifest.get("pages")
    formulas = manifest.get("formulas")
    if not isinstance(pages, list) or not pages:
        raise ValueError("IBEM manifest requires nonempty pages")
    if not isinstance(formulas, list) or not formulas:
        raise ValueError("IBEM manifest requires nonempty formulas")
    page_by_id = {}
    for page in pages:
        page_id = page.get("page_id")
        if not isinstance(page_id, str) or not page_id:
            errors.append("page_id is missing")
            continue
        if page_id in page_by_id:
            errors.append(f"{page_id}: duplicate page_id")
        page_by_id[page_id] = page
        width, height = page.get("width"), page.get("height")
        if type(width) is not int or type(height) is not int \
                or width <= 0 or height <= 0:
            errors.append(f"{page_id}: invalid page dimensions")

    seen = set()
    rows = []
    page_counts = Counter()
    for formula in formulas:
        formula_id = formula.get("formula_id")
        if not isinstance(formula_id, str) or not formula_id:
            errors.append("formula_id is missing")
            continue
        if formula_id in seen:
            errors.append(f"{formula_id}: duplicate formula_id")
        seen.add(formula_id)
        page_id = formula.get("page_id")
        page = page_by_id.get(page_id)
        if page is None:
            errors.append(f"{formula_id}: unknown page_id {page_id!r}")
            continue
        page_counts[page_id] += 1
        width, height = page.get("width"), page.get("height")
        boxes = formula.get("fragment_bboxes") or []
        if not isinstance(boxes, list) or not boxes \
                or not all(_valid_box(box) for box in boxes):
            errors.append(f"{formula_id}: invalid fragment_bboxes")
            boxes = []
        if not _valid_box(formula.get("bbox")):
            errors.append(f"{formula_id}: invalid union bbox")
        if boxes and formula.get("bbox") != _union(boxes):
            errors.append(f"{formula_id}: union bbox differs from fragment union")
        if boxes and isinstance(width, int) and isinstance(height, int):
            if any(
                box[0] < 0 or box[1] < 0
                or box[2] > width or box[3] > height
                for box in boxes
            ):
                errors.append(f"{formula_id}: fragment outside page image")
        if not isinstance(formula.get("latex"), str) \
                or not formula["latex"].strip():
            errors.append(f"{formula_id}: source_latex is empty")
        if formula.get("reviewed") is not False:
            errors.append(f"{formula_id}: source annotation unexpectedly marked reviewed")
        for field in ("recognition_correct", "export_editable", "export_correct"):
            if formula.get(field) is not None:
                errors.append(f"{formula_id}: {field} must remain null")
        rows.append({
            "formula_id": formula_id,
            "page_id": page_id,
            "inline": formula.get("inline"),
            "official_split": formula.get("official_split"),
            "fragment_count": len(boxes),
            "max_fragment_gap": round(_max_gap(boxes), 4) if boxes else None,
            "geometry_class": (
                "tight_or_locally_split"
                if len(boxes) <= 1 or _max_gap(boxes) <= 150
                else "pagewide_aggregate_group_box"
            ),
            "visual_boundary_decision": None,
            "visual_review_basis": "",
        })

    image_errors = []
    image_hashes = []
    if image_root is not None:
        image_root = Path(image_root)
        for page_id, page in page_by_id.items():
            path = image_root / f"{page_id}.jpg"
            if not path.is_file():
                image_errors.append(f"{page_id}: source page image is missing")
                continue
            digest = sha256(path)
            image_hashes.append(digest)
            if page.get("image_sha256") and digest != page["image_sha256"]:
                image_errors.append(f"{page_id}: source page image SHA differs")
        errors.extend(image_errors)

    geometry = Counter(row["geometry_class"] for row in rows)
    split_rows = [row for row in rows if row["official_split"] != "single"]
    return {
        "schema_version": 1,
        "dataset": manifest.get("dataset"),
        "source_record": manifest.get("source_record"),
        "doi": manifest.get("doi"),
        "license": manifest.get("license"),
        "human_annotation": manifest.get("human_annotation"),
        "model_candidate_used_as_truth": manifest.get(
            "model_candidate_used_as_truth"
        ),
        "external_source_truth_only": manifest.get(
            "external_source_truth_only"
        ),
        "page_count": len(pages),
        "formula_count": len(rows),
        "inline_count": sum(row["inline"] is True for row in rows),
        "display_count": sum(row["inline"] is False for row in rows),
        "split_formula_count": len(split_rows),
        "multi_fragment_formula_count": sum(
            row["fragment_count"] > 1 for row in rows
        ),
        "geometry_class_counts": dict(sorted(geometry.items())),
        "page_formula_counts": dict(sorted(page_counts.items())),
        "source_page_images_verified": len(image_hashes),
        "source_page_image_errors": image_errors,
        "official_source_content_truth_present": True,
        "official_bbox_geometry_checked": True,
        "official_bbox_visual_audit": False,
        "official_bbox_visual_reviewed": 0,
        "aggregate_group_boxes_are_not_tight_bboxes": True,
        "current_output_verdicts_unresolved": True,
        "release_metric_ready": False,
        "errors": errors,
        "rows": rows,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--image-root", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    payload = audit(manifest, args.image_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    summary = {
        key: payload[key]
        for key in (
            "page_count",
            "formula_count",
            "inline_count",
            "display_count",
            "split_formula_count",
            "multi_fragment_formula_count",
            "geometry_class_counts",
            "source_page_images_verified",
            "official_bbox_visual_audit",
            "official_bbox_visual_reviewed",
            "release_metric_ready",
            "errors",
        )
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if payload["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
