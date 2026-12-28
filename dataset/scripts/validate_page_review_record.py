#!/usr/bin/env python3
"""Validate model-blind page sweep records without inventing human coverage.

One record represents one source page.  A completed record lists every formula
found on the page, plus every detection candidate that the reviewer classified.
The first pass may include only source-derived evidence; model LaTeX, candidate
status, and automatic match results are forbidden.
"""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
import json
import math
from pathlib import Path
import re


SHA256 = re.compile(r"[0-9a-f]{64}")
FORMULA_TYPES = frozenset({"inline", "display", "ambiguous", "unreadable"})
BOUNDARY_DECISIONS = frozenset({
    "complete",
    "partial",
    "multiple_formulas",
    "not_a_formula",
    "unresolved",
})
MODEL_FIELDS = frozenset({
    "model_latex",
    "model_status",
    "model_candidate_id",
    "model_bbox",
    "model_bbox_iou",
    "recognition_correct",
    "export_editable",
    "export_correct",
})


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _valid_bbox(value):
    return (
        isinstance(value, list)
        and len(value) == 4
        and all(
            isinstance(item, (int, float))
            and not isinstance(item, bool)
            and math.isfinite(item)
            for item in value
        )
        and value[2] > value[0]
        and value[3] > value[1]
    )


def _model_fields_present(value, location, errors):
    if isinstance(value, dict):
        present = sorted(MODEL_FIELDS.intersection(value))
        if present:
            errors.append(f"{location}: first pass contains model fields {present}")
        for key, child in value.items():
            _model_fields_present(child, f"{location}.{key}", errors)
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _model_fields_present(child, f"{location}[{index}]", errors)


def _validate_formula(formula, index, errors):
    prefix = f"formulas[{index}]"
    formula_id = formula.get("formula_id")
    if not isinstance(formula_id, str) or not formula_id:
        errors.append(f"{prefix}: formula_id is required")
    bbox = formula.get("bbox")
    if not _valid_bbox(bbox):
        errors.append(f"{prefix}: bbox must be [x0, y0, x1, y1]")
    if formula.get("formula_type") not in FORMULA_TYPES:
        errors.append(
            f"{prefix}: formula_type must be inline, display, ambiguous, "
            "or unreadable"
        )
    if formula.get("boundary_decision") not in BOUNDARY_DECISIONS:
        errors.append(f"{prefix}: invalid boundary_decision")
    if not isinstance(formula.get("source_latex"), str):
        errors.append(f"{prefix}: source_latex must be a string")
    if type(formula.get("unreadable")) is not bool:
        errors.append(f"{prefix}: unreadable must be boolean")
    if formula.get("unreadable") and formula.get("formula_type") != "unreadable":
        errors.append(
            f"{prefix}: unreadable=true requires formula_type=unreadable"
        )
    if formula.get("boundary_decision") == "not_a_formula" \
            and formula.get("formula_type") != "unreadable":
        errors.append(
            f"{prefix}: not_a_formula is only valid for an unreadable "
            "candidate"
        )
    if not str(formula.get("evidence") or "").strip():
        errors.append(f"{prefix}: evidence is required")


def validate_record(row):
    errors = []
    if not isinstance(row.get("review_id"), str) or not row["review_id"]:
        errors.append("review_id is required")
    if not isinstance(row.get("document_id"), str) or not row["document_id"]:
        errors.append("document_id is required")
    if not isinstance(row.get("source_sha256"), str) \
            or not SHA256.fullmatch(row["source_sha256"]):
        errors.append("source_sha256 must be lowercase hexadecimal SHA-256")
    page = row.get("page")
    if type(page) is not int or page < 0:
        errors.append("page must be a nonnegative integer")
    if not isinstance(row.get("page_image"), str) or not row["page_image"]:
        errors.append("page_image is required")
    if row.get("first_pass_blind") is not True:
        errors.append("first_pass_blind must be true")
    if row.get("model_information_shown") is not False:
        errors.append("model_information_shown must be false")

    formulas = row.get("formulas")
    if not isinstance(formulas, list):
        errors.append("formulas must be a list")
        formulas = []
    seen_formula_ids = set()
    for index, formula in enumerate(formulas):
        if not isinstance(formula, dict):
            errors.append(f"formulas[{index}] must be an object")
            continue
        _validate_formula(formula, index, errors)
        formula_id = formula.get("formula_id")
        if formula_id in seen_formula_ids:
            errors.append(f"formulas[{index}]: duplicate formula_id")
        seen_formula_ids.add(formula_id)

    false_detections = row.get("false_detections")
    if not isinstance(false_detections, list):
        errors.append("false_detections must be a list")
        false_detections = []
    for index, candidate in enumerate(false_detections):
        if not isinstance(candidate, dict):
            errors.append(f"false_detections[{index}] must be an object")
            continue
        if not isinstance(candidate.get("candidate_token"), str) \
                or not candidate["candidate_token"]:
            errors.append(
                f"false_detections[{index}]: candidate_token is required"
            )
        if not _valid_bbox(candidate.get("bbox")):
            errors.append(
                f"false_detections[{index}]: bbox must be "
                "[x0, y0, x1, y1]"
            )
        if not str(candidate.get("reason") or "").strip():
            errors.append(
                f"false_detections[{index}]: reason is required"
            )

    completed = row.get("completed")
    if type(completed) is not bool:
        errors.append("completed must be boolean")
    if row.get("reviewer") is not None \
            and not isinstance(row.get("reviewer"), str):
        errors.append("reviewer must be a string or null")
    if completed:
        if not isinstance(row.get("reviewer"), str) or not row["reviewer"]:
            errors.append("completed record requires reviewer")
        if not _timestamp(row.get("locked_at")):
            errors.append("completed record requires timezone-aware locked_at")
        if not str(row.get("review_basis") or "").strip():
            errors.append("completed record requires review_basis")
        if row.get("page_fully_swept") is not True:
            errors.append("completed record requires page_fully_swept=true")
    elif row.get("page_fully_swept") not in (False, None):
        errors.append("incomplete record cannot claim page_fully_swept")

    _model_fields_present(row, "record", errors)
    return errors


def validate_file(payload, expected_pages=None):
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("top-level schema_version must be 1")
    if payload.get("pass") != "blind_first":
        raise ValueError("top-level pass must be blind_first")
    rows = payload.get("records")
    if not isinstance(rows, list) or not rows:
        raise ValueError("records must be a nonempty list")
    errors = []
    page_keys = []
    for row in rows:
        review_id = row.get("review_id")
        errors.extend(f"{review_id}: {error}" for error in validate_record(row))
        page_keys.append((row.get("document_id"), row.get("page")))
    duplicate_pages = sorted({
        key for key, count in Counter(page_keys).items() if count > 1
    })
    if duplicate_pages:
        errors.append(f"duplicate document/page records: {duplicate_pages}")
    completed = [row for row in rows if row.get("completed") is True]
    fully_swept = [
        row for row in completed if row.get("page_fully_swept") is True
    ]
    formula_count = sum(
        len(row.get("formulas") or []) for row in completed
    )
    false_detection_count = sum(
        len(row.get("false_detections") or []) for row in completed
    )
    if expected_pages is not None:
        if type(expected_pages) is not int or expected_pages <= 0:
            raise ValueError("expected_pages must be a positive integer")
        missing = expected_pages - len(fully_swept)
        if missing > 0:
            errors.append(
                f"blind page sweep incomplete: {missing} pages lack a completed "
                "full-page record"
            )
    return {
        "schema_version": 1,
        "record_count": len(rows),
        "completed_count": len(completed),
        "fully_swept_count": len(fully_swept),
        "formula_count_on_completed_pages": formula_count,
        "false_detection_count_on_completed_pages": false_detection_count,
        "first_pass_model_information_included": False,
        "missed_formula_coverage_proven": (
            expected_pages is not None
            and len(fully_swept) == expected_pages
            and not errors
        ),
        "release_metric_ready": False,
        "errors": errors,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--expected-pages", type=int)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    payload = json.loads(args.input.read_text(encoding="utf-8-sig"))
    summary = validate_file(payload, args.expected_pages)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
