#!/usr/bin/env python3
"""Create an unlocked second-pass copy after every blind record is complete.

This tool enforces the two-pass review sequence mechanically.  It does not
decide whether a reviewer is independent and it never fills model verdicts.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import sys


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _first_pass_errors(row):
    errors = []
    if row.get("reviewed") is not True:
        errors.append("reviewed must be true")
    if not _nonempty(row.get("reviewer")):
        errors.append("reviewer is required")
    if not _timestamp(row.get("locked_at")):
        errors.append("locked_at requires an ISO timestamp with timezone")
    if not _nonempty(row.get("review_basis")):
        errors.append("review_basis is required")
    if not _nonempty(row.get("boundary_decision")):
        errors.append("boundary_decision is required")
    if "source_reading" in row and not _nonempty(row.get("source_reading")):
        errors.append("source_reading is required")
    if "source_latex" in row and not _nonempty(row.get("source_latex")):
        errors.append("source_latex is required")
    if "formula_type" in row and not _nonempty(row.get("formula_type")):
        errors.append("formula_type is required")
    return errors


class UnlockError(ValueError):
    def __init__(self, errors, *, blind_row_count, completed_count):
        self.errors = list(errors)
        self.blind_row_count = blind_row_count
        self.completed_count = completed_count
        super().__init__("; ".join(self.errors))


def _rows_by_id(payload, *, expected_pass, errors):
    if not isinstance(payload, dict):
        raise ValueError("review payload must be an object")
    if payload.get("pass") != expected_pass:
        errors.append(f"pass must be {expected_pass}")
    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("review payload requires nonempty rows")
    if payload.get("row_count") not in (None, len(rows)):
        errors.append("row_count differs from rows")
    indexed = {}
    for row in rows:
        if not isinstance(row, dict):
            errors.append("every review row must be an object")
            continue
        review_id = row.get("review_id")
        if not _nonempty(review_id):
            errors.append("every review row requires review_id")
            continue
        if review_id in indexed:
            errors.append(f"{review_id}: duplicate review_id")
        indexed[review_id] = row
    return rows, indexed


def _blind_payload_errors(payload):
    expected_flags = {
        "candidate_blind": True,
        "model_latex_included": False,
        "model_status_included": False,
        "prediction_candidates_used": False,
        "second_pass_locked_until_first_pass_recorded": True,
    }
    return [
        f"{name} must be {str(expected).lower()}"
        for name, expected in expected_flags.items()
        if payload.get(name) is not expected
    ]


def _second_pass_errors(row):
    errors = []
    if row.get("reviewed") is not False:
        errors.append("reviewed must remain false before unlock")
    if row.get("first_pass_locked") is not False:
        errors.append("first_pass_locked must be false before unlock")
    for name in (
        "recognition_correct",
        "export_editable",
        "export_correct",
    ):
        if name in row and row.get(name) is not None:
            errors.append(f"{name} must remain null before unlock")
    if _nonempty(row.get("reviewer")):
        errors.append("reviewer must remain empty before unlock")
    return errors


def unlock(
    first_pass,
    second_pass,
    *,
    source_first_pass,
    source_second_pass,
    unlocked_at,
):
    if not _timestamp(unlocked_at):
        raise ValueError(
            "unlocked_at requires an ISO timestamp with timezone"
        )
    errors = []
    first_rows, first_by_id = _rows_by_id(
        first_pass,
        expected_pass="blind_first",
        errors=errors,
    )
    errors.extend(_blind_payload_errors(first_pass))
    second_rows, second_by_id = _rows_by_id(
        second_pass,
        expected_pass="model_second",
        errors=errors,
    )
    if set(first_by_id) != set(second_by_id):
        errors.append(
            "first/second review IDs differ "
            f"(missing={sorted(set(first_by_id) - set(second_by_id))}, "
            f"extra={sorted(set(second_by_id) - set(first_by_id))})"
        )
    for review_id, row in second_by_id.items():
        for error in _second_pass_errors(row):
            errors.append(f"{review_id}: {error}")
    completed_count = 0
    for review_id, row in first_by_id.items():
        row_errors = _first_pass_errors(row)
        if not row_errors:
            completed_count += 1
        for error in row_errors:
            errors.append(f"{review_id}: {error}")
    if errors:
        raise UnlockError(
            errors,
            blind_row_count=len(first_rows),
            completed_count=completed_count,
        )

    rows = []
    for row in second_rows:
        unlocked = dict(row)
        unlocked["first_pass_locked"] = True
        unlocked["first_pass_unlocked_at"] = unlocked_at
        rows.append(unlocked)
    return {
        "schema_version": 1,
        "pass": "model_second_unlocked",
        "source_first_pass": source_first_pass,
        "source_second_pass": source_second_pass,
        "first_pass_locked": True,
        "first_pass_locked_at": unlocked_at,
        "first_pass_completed_count": len(first_rows),
        "row_count": len(rows),
        "rows": rows,
        "human_adjudicated": False,
        "release_metric_ready": False,
    }


def _write_json_atomic(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--first-pass", required=True, type=Path)
    parser.add_argument("--second-pass", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument(
        "--summary",
        type=Path,
        help="optional path for a path-free machine-readable audit summary",
    )
    parser.add_argument(
        "--unlocked-at",
        help="timezone-aware lock time; defaults to the current UTC time",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    unlocked_at = (
        args.unlocked_at
        or dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    )
    try:
        first_pass = json.loads(
            args.first_pass.read_text(encoding="utf-8-sig")
        )
        second_pass = json.loads(
            args.second_pass.read_text(encoding="utf-8-sig")
        )
        payload = unlock(
            first_pass,
            second_pass,
            source_first_pass=args.first_pass.name,
            source_second_pass=args.second_pass.name,
            unlocked_at=unlocked_at,
        )
        _write_json_atomic(args.output, payload)
        summary = {
            "schema_version": 1,
            "status": "unlocked",
            "blind_row_count": payload["first_pass_completed_count"],
            "completed_count": payload["first_pass_completed_count"],
            "remaining_count": 0,
            "error_count": 0,
            "output_written": True,
            "human_adjudicated": False,
            "release_metric_ready": False,
        }
        if args.summary:
            _write_json_atomic(args.summary, summary)
        print(json.dumps({
            "output": str(args.output),
            "row_count": payload["row_count"],
            "first_pass_locked_at": unlocked_at,
            "human_adjudicated": False,
            "release_metric_ready": False,
        }, ensure_ascii=False, indent=2))
        return 0
    except UnlockError as exc:
        summary = {
            "schema_version": 1,
            "status": "blocked",
            "blind_row_count": exc.blind_row_count,
            "completed_count": exc.completed_count,
            "remaining_count": (
                exc.blind_row_count - exc.completed_count
            ),
            "error_count": len(exc.errors),
            "first_errors": exc.errors[:10],
            "output_written": False,
            "human_adjudicated": False,
            "release_metric_ready": False,
        }
        if args.summary:
            _write_json_atomic(args.summary, summary)
        print(json.dumps({
            "error": "first pass is incomplete or invalid",
            "error_count": len(exc.errors),
            "first_errors": exc.errors[:10],
            "output_written": False,
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    except (
        OSError,
        ValueError,
        TypeError,
        json.JSONDecodeError,
    ) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
