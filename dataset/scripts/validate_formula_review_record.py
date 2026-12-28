#!/usr/bin/env python3
"""Validate two-pass formula review records without filling missing verdicts."""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
import json
import math
from pathlib import Path
import re
import sys


VERDICTS = frozenset({"formula", "false_positive", "missed", "unreadable"})
SHA256 = re.compile(r"[0-9a-f]{64}")


def _is_timestamp(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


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
    bbox = row.get("bbox")
    if (
        not isinstance(bbox, list)
        or len(bbox) != 4
        or not all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            for value in bbox
        )
        or bbox[2] <= bbox[0]
        or bbox[3] <= bbox[1]
    ):
        errors.append("bbox must be [x0, y0, x1, y1]")
    if not isinstance(row.get("source_latex"), str):
        errors.append("source_latex must be a string")
    if type(row.get("inline")) is not bool:
        errors.append("inline must be boolean")
    if type(row.get("multi_line")) is not bool:
        errors.append("multi_line must be boolean")
    if row.get("verdict") not in VERDICTS:
        errors.append("verdict must be formula, false_positive, missed, or unreadable")
    reviewed = row.get("reviewed")
    if type(reviewed) is not bool:
        errors.append("reviewed must be boolean")
    if type(row.get("source_reading_complete")) is not bool:
        errors.append("source_reading_complete must be boolean")
    if type(row.get("second_pass_model_candidates_shown")) is not bool:
        errors.append("second_pass_model_candidates_shown must be boolean")
    model_verdicts = [
        row.get(field)
        for field in ("recognition_correct", "export_editable", "export_correct")
    ]
    for field, value in zip(
        ("recognition_correct", "export_editable", "export_correct"),
        model_verdicts,
    ):
        if value is not None and type(value) is not bool:
            errors.append(f"{field} must be null or boolean")
    if not reviewed and any(value is not None for value in model_verdicts):
        errors.append("reviewed=false cannot have model correctness verdicts")
    if reviewed:
        if not row.get("source_reading_complete"):
            errors.append("reviewed record requires source_reading_complete=true")
        if not str(row.get("review_basis") or "").strip():
            errors.append("reviewed record requires review_basis")
        if not _is_timestamp(row.get("first_pass_locked_at")):
            errors.append("reviewed record requires first_pass_locked_at")
        if any(value is not None for value in model_verdicts) \
                and row.get("second_pass_model_candidates_shown") is not True:
            errors.append(
                "model verdicts require second_pass_model_candidates_shown=true"
            )
    if row.get("verdict") in {"false_positive", "unreadable"} \
            and any(value is not None for value in model_verdicts):
        errors.append(
            "false_positive or unreadable must leave model verdicts null"
        )
    if row.get("export_correct") is True \
            and row.get("export_editable") is not True:
        errors.append("export_correct=true requires export_editable=true")
    return errors


def validate_file(payload):
    if not isinstance(payload, dict) or payload.get("schema_version") != 1:
        raise ValueError("top-level schema_version must be 1")
    rows = payload.get("records")
    if not isinstance(rows, list) or not rows:
        raise ValueError("records must be a nonempty list")
    seen = set()
    errors = []
    for row in rows:
        review_id = row.get("review_id")
        if review_id in seen:
            errors.append(f"{review_id}: duplicate review_id")
        seen.add(review_id)
        errors.extend(
            f"{review_id}: {error}" for error in validate_record(row)
        )
    reviewed = [row for row in rows if row.get("reviewed") is True]
    complete_model = [
        row for row in reviewed
        if row.get("verdict") == "formula"
        and row.get("recognition_correct") is not None
        and row.get("export_editable") is not None
        and row.get("export_correct") is not None
    ]
    return {
        "schema_version": 1,
        "record_count": len(rows),
        "reviewed_count": len(reviewed),
        "unreviewed_count": len(rows) - len(reviewed),
        "complete_model_verdict_count": len(complete_model),
        "verdict_counts": dict(sorted(Counter(
            row.get("verdict") for row in rows
        ).items())),
        "release_metric_ready": False,
        "errors": errors,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        payload = json.loads(args.input.read_text(encoding="utf-8-sig"))
        summary = validate_file(payload)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 1 if summary["errors"] else 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
