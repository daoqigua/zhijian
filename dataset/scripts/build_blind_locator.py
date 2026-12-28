#!/usr/bin/env python3
"""Build a model-free source locator index for first-pass blind review.

Only review_id, document_id, page and the source box are retained.  Model
LaTeX, candidate IDs, IoU and verdict fields are deliberately dropped.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def _rows(path, label):
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    rows = payload.get("rows")
    if not isinstance(rows, list) or not rows:
        raise SystemExit("%s has no rows: %s" % (label, path))
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--first-pass",
        type=Path,
        default=ROOT
        / ".runtime"
        / "holdout-content-blind-pass-strict-300-20261103.json",
    )
    parser.add_argument(
        "--source-queue",
        type=Path,
        default=ROOT / ".runtime" / "holdout-content-review-queue-300-20261103.json",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT
        / ".runtime"
        / "holdout-content-queue-300-20261103.locator.json",
    )
    args = parser.parse_args(argv)

    blind = _rows(args.first_pass, "first pass")
    source = {
        row["review_id"]: row for row in _rows(args.source_queue, "source queue")
    }
    blind_ids = [row.get("review_id") for row in blind]
    if len(blind_ids) != len(set(blind_ids)):
        raise SystemExit("first-pass review_id values are not unique")
    if set(blind_ids) != set(source):
        raise SystemExit("first-pass and source queue review_id sets differ")

    rows = []
    for review_id in blind_ids:
        item = source[review_id]
        bbox = item.get("bbox")
        page = item.get("page")
        document_id = item.get("document_id")
        if (
            not isinstance(document_id, str)
            or not document_id
            or type(page) is not int
            or page < 0
            or not isinstance(bbox, list)
            or len(bbox) != 4
            or not all(isinstance(value, (int, float)) for value in bbox)
            or bbox[2] <= bbox[0]
            or bbox[3] <= bbox[1]
        ):
            raise SystemExit("%s has an invalid source locator" % review_id)
        rows.append(
            {
                "review_id": review_id,
                "document_id": document_id,
                "page": page,
                "source_bbox": bbox,
            }
        )

    payload = {
        "schema_version": 1,
        "purpose": "source-only crop locator; never contains model output",
        "model_latex_included": False,
        "model_status_included": False,
        "model_confidence_included": False,
        "row_count": len(rows),
        "rows": rows,
    }
    destination = args.output if args.output.is_absolute() else ROOT / args.output
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print("%s: %d source locators" % (destination, len(rows)))


if __name__ == "__main__":
    main()
