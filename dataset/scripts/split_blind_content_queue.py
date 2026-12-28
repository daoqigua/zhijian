#!/usr/bin/env python3
"""Split a mixed candidate queue into first-pass blind and second-pass model data.

The first-pass file deliberately omits source text, model LaTeX, model IDs,
IoU, status, and all prefilled verdicts. Reviewers record a source reading in
that file before opening the separate second-pass mapping.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

FIRST_PASS_FIELDS = (
    "review_id",
    "document_id",
    "source_group",
    "split",
    "source_sha256",
    "page",
    "blind_crop",
)

SECOND_PASS_FIELDS = (
    "review_id",
    "formula_id",
    "document_id",
    "page",
    "bbox",
    "model_candidate_id",
    "model_bbox_iou",
    "model_latex",
)


def _select(row, fields):
    return {field: row.get(field) for field in fields}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, required=True)
    parser.add_argument("--first-pass", type=Path, required=True)
    parser.add_argument("--second-pass", type=Path, required=True)
    args = parser.parse_args(argv)

    queue_path = (ROOT / args.queue).resolve() if not args.queue.is_absolute() else args.queue
    queue = json.loads(queue_path.read_text(encoding="utf-8-sig"))
    rows = queue.get("rows")
    if not isinstance(rows, list) or not rows:
        parser.error("queue must contain a nonempty rows list")

    review_ids = []
    for row in rows:
        review_id = row.get("review_id")
        if not isinstance(review_id, str) or not review_id:
            parser.error("every queue row requires a nonempty review_id")
        review_ids.append(review_id)
    if len(set(review_ids)) != len(review_ids):
        parser.error("review_id values must be unique")

    first_rows = [_select(row, FIRST_PASS_FIELDS) for row in rows]
    for row in first_rows:
        row.update({
            "source_reading": None,
            "formula_type": None,
            "boundary_decision": None,
            "reviewer": None,
            "locked_at": None,
            "review_basis": "",
            "reviewed": False,
        })
    second_rows = [_select(row, SECOND_PASS_FIELDS) for row in rows]
    for row in second_rows:
        row.update({
            "first_pass_locked": False,
            "recognition_correct": None,
            "export_editable": None,
            "export_correct": None,
            "reviewed": False,
            "reviewer": None,
            "locked_at": None,
            "review_basis": "",
            "second_pass_notes": "",
        })

    first_pass = {
        "schema_version": 1,
        "pass": "blind_first",
        "source_queue": str(queue_path.relative_to(ROOT).as_posix())
        if queue_path.is_relative_to(ROOT) else str(queue_path),
        "candidate_blind": True,
        "prediction_candidates_used": False,
        "model_latex_included": False,
        "model_status_included": False,
        "source_text_included": False,
        "second_pass_locked_until_first_pass_recorded": True,
        "required_minimum": queue.get("required_minimum"),
        "row_count": len(first_rows),
        "rows": first_rows,
    }
    second_pass = {
        "schema_version": 1,
        "pass": "model_second",
        "source_queue": first_pass["source_queue"],
        "first_pass": str(args.first_pass.resolve()),
        "rows": second_rows,
    }

    for path, payload in ((args.first_pass, first_pass), (args.second_pass, second_pass)):
        destination = path if path.is_absolute() else ROOT / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"{path}: {len(rows)} rows")


if __name__ == "__main__":
    main()
