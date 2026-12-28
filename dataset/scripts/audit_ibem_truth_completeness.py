#!/usr/bin/env python3
"""Check official IBEM source truth without upgrading it to model verdicts."""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import json
import math
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _valid_box(box, width, height):
    return (
        isinstance(box, list)
        and len(box) == 4
        and all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            for value in box
        )
        and 0 <= box[0] < box[2] <= width
        and 0 <= box[1] < box[3] <= height
    )


def audit(manifest, image_roots=()):
    errors = []
    pages = manifest.get("pages", [])
    formulas = manifest.get("formulas", [])
    if not pages:
        errors.append("IBEM pages are missing")
    if not formulas:
        errors.append("IBEM formulas are missing")
    page_by_id = {page.get("page_id"): page for page in pages}
    page_hashes = Counter()
    for page in pages:
        page_id = page.get("page_id")
        width, height = page.get("width"), page.get("height")
        if not isinstance(page_id, str) or not page_id:
            errors.append("page_id is missing")
        if type(width) is not int or type(height) is not int or width <= 0 or height <= 0:
            errors.append(f"{page_id}: invalid dimensions")
        digest = page.get("pdf_sha256")
        if not isinstance(digest, str) or len(digest) != 64:
            errors.append(f"{page_id}: source SHA-256 is missing")
        else:
            page_hashes[digest] += 1
    formula_ids = Counter()
    incomplete = []
    current = 0
    for formula in formulas:
        formula_id = formula.get("formula_id")
        formula_ids[formula_id] += 1
        page = page_by_id.get(formula.get("page_id"))
        required = (
            "document_id",
            "page_id",
            "bbox",
            "fragment_bboxes",
            "latex",
            "latex_norm",
            "latex_expand",
            "official_partition",
            "source_annotation",
            "review_basis",
            "source_sha256",
        )
        missing = [
            field for field in required
            if formula.get(field) in (None, "", [])
        ]
        if page is None:
            missing.append("page_binding")
        elif not _valid_box(
            formula.get("bbox"),
            page.get("width", 0),
            page.get("height", 0),
        ):
            missing.append("bbox_inside_page")
        if not all(
            isinstance(formula.get(field), str) and formula[field]
            for field in ("latex", "latex_norm", "latex_expand")
        ):
            missing.append("latex_forms")
        if formula.get("source_annotation") != "human_annotated_external":
            missing.append("official_human_basis")
        if formula.get("source_sha256") != (page or {}).get("pdf_sha256"):
            missing.append("source_hash_matches_page")
        if formula.get("reviewed") is not False:
            errors.append(f"{formula_id}: current output must remain unreviewed")
        if any(
            formula.get(field) is not None
            for field in ("recognition_correct", "export_editable", "export_correct")
        ):
            errors.append(f"{formula_id}: current output verdict is unexpectedly set")
        if formula.get("source_annotation") == "human_annotated_external" \
                and formula.get("review_basis"):
            current += 0
        if missing:
            incomplete.append({"formula_id": formula_id, "missing": missing})
    duplicates = sorted(key for key, count in formula_ids.items() if count > 1)
    if duplicates:
        errors.append(f"duplicate formula IDs: {duplicates}")
    image_errors = []
    image_count = 0
    if image_roots:
        image_roots = [Path(root) for root in image_roots]
        for page in pages:
            image_path = page.get("image_path")
            candidates = []
            if image_path:
                candidates.append(Path(image_path))
            for image_root in image_roots:
                candidates.extend([
                    image_root / f"{page.get('page_id')}.jpg",
                    image_root / f"{page.get('official_page_id')}.jpg",
                ])
            found = next((path for path in candidates if path.is_file()), None)
            if found is None:
                image_errors.append(f"{page.get('page_id')}: source image missing")
                continue
            image_count += 1
            expected = page.get("image_sha256")
            if expected and sha256(found) != expected:
                image_errors.append(f"{page.get('page_id')}: source image SHA differs")
    return {
        "schema_version": 1,
        "dataset": manifest.get("dataset"),
        "source_record": manifest.get("source_record"),
        "doi": manifest.get("doi"),
        "license": manifest.get("license"),
        "archive_md5": manifest.get("archive_md5"),
        "archive_sha256": manifest.get("archive_sha256"),
        "human_annotation": manifest.get("human_annotation") is True,
        "model_candidate_used_as_truth": manifest.get("model_candidate_used_as_truth"),
        "external_source_truth_only": manifest.get("external_source_truth_only") is True,
        "page_count": len(pages),
        "formula_count": len(formulas),
        "formula_id_count": len(formula_ids),
        "incomplete_formula_count": len(incomplete),
        "incomplete_formulas": incomplete,
        "inline_count": sum(row.get("inline") is True for row in formulas),
        "display_count": sum(row.get("inline") is False for row in formulas),
        "official_partition_counts": dict(sorted(Counter(
            row.get("official_partition") for row in formulas
        ).items())),
        "source_image_verified_count": image_count,
        "source_image_errors": image_errors,
        "source_content_truth_complete": not incomplete and not errors,
        "current_output_adjudicated_count": current,
        "release_metric_ready": False,
        "errors": errors,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, action="append", required=True)
    parser.add_argument("--image-root", type=Path, action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    rows = []
    for path in args.manifest:
        manifest = load_json(path)
        rows.append(audit(manifest, args.image_root))
    payload = {
        "schema_version": 1,
        "reports": rows,
        "formula_count": sum(row["formula_count"] for row in rows),
        "source_content_truth_complete": all(
            row["source_content_truth_complete"] for row in rows
        ),
        "current_output_adjudicated_count": sum(
            row["current_output_adjudicated_count"] for row in rows
        ),
        "current_output_verdicts_unresolved": True,
        "release_metric_ready": False,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 1 if any(row["errors"] or row["incomplete_formulas"] for row in rows) else 0


if __name__ == "__main__":
    raise SystemExit(main())
