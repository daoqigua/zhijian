#!/usr/bin/env python3
"""Create one model-blind workbook row for every source PDF page.

The workbook is a review scaffold.  Every page starts incomplete and no
formula is prefilled from a detector.  Reviewers add source-read formulas,
false detections, and unreadable regions after inspecting the original page.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def create_workbook(registry, page_index):
    source_by_id = {
        source["document_id"]: source for source in registry.get("sources", [])
    }
    if not source_by_id:
        raise ValueError("source registry has no sources")
    indexed = {}
    for row in page_index:
        key = (row.get("document_id"), row.get("page"))
        if key in indexed:
            raise ValueError(f"duplicate blind page index key: {key}")
        indexed[key] = row

    records = []
    expected_keys = set()
    for source in source_by_id.values():
        if (
            source.get("external_annotation_file")
            or source.get("path", "").endswith(".json")
        ):
            continue
        source_rows = [
            (key, row) for key, row in indexed.items()
            if key[0] == source["document_id"]
        ]
        if not source_rows:
            raise ValueError(
                f"{source['document_id']}: no blind page images are indexed"
            )
        page_numbers = sorted(key[1] for key, _ in source_rows)
        if page_numbers != list(range(len(page_numbers))):
            raise ValueError(
                f"{source['document_id']}: blind pages are not contiguous "
                "from zero"
            )
        for page in range(len(page_numbers)):
            key = (source["document_id"], page)
            expected_keys.add(key)
            blind = indexed.get(key)
            if blind is None:
                raise ValueError(f"blind page index is missing {key}")
            records.append({
                "review_id": blind["token"],
                "document_id": source["document_id"],
                "source_sha256": source["sha256"],
                "page": page,
                "page_image": blind["image"],
                "first_pass_blind": True,
                "model_information_shown": False,
                "formulas": [],
                "false_detections": [],
                "completed": False,
                "reviewer": None,
                "page_fully_swept": False,
                "locked_at": None,
                "review_basis": "",
            })

    unknown_keys = sorted(set(indexed) - expected_keys)
    if unknown_keys:
        raise ValueError(f"blind page index contains unknown pages: {unknown_keys}")
    return {
        "schema_version": 1,
        "pass": "blind_first",
        "workbook_state": "scaffold_not_reviewed",
        "source_registry": "dataset/annotations/source_registry.json",
        "blind_page_index": "blind page-index.json",
        "record_count": len(records),
        "completed_count": 0,
        "first_pass_model_information_included": False,
        "release_metric_ready": False,
        "records": records,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--page-index", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    registry = json.loads(args.registry.read_text(encoding="utf-8-sig"))
    page_index = json.loads(args.page_index.read_text(encoding="utf-8-sig"))
    payload = create_workbook(registry, page_index)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "record_count": payload["record_count"],
        "completed_count": payload["completed_count"],
        "release_metric_ready": payload["release_metric_ready"],
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
