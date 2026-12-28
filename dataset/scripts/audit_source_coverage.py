#!/usr/bin/env python3
"""Report per-source page, candidate, sheet, and human-review coverage."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def audit(registry_path, page_index, judge_paths, sheet_index_paths, workbook_path):
    registry = load_json(registry_path).get("sources", [])
    pages = load_json(page_index)
    judges = {}
    for path in judge_paths:
        for source, rows in load_json(path).items():
            judges.setdefault(source, []).extend(rows)
    sheets = []
    for path in sheet_index_paths:
        path = Path(path)
        if path.is_file():
            sheets.extend(load_json(path))
    workbook = load_json(workbook_path).get("records", [])
    page_counts = Counter(row.get("document_id") for row in pages)
    reviewed_pages = Counter(
        row.get("document_id") for row in pages if row.get("reviewed") is True
    )
    workbook_counts = Counter(row.get("document_id") for row in workbook)
    swept_counts = Counter(
        row.get("document_id")
        for row in workbook
        if row.get("completed") is True and row.get("page_fully_swept") is True
    )
    residual_counts = Counter()
    sheet_counts = Counter()
    for sheet in sheets:
        for formula_id in sheet.get("ids", []):
            source = formula_id.split("-P", 1)[0]
            residual_counts[source] += 1
            sheet_counts[source] += 1
    rows = []
    for source in registry:
        document_id = source.get("document_id")
        judge_rows = judges.get(document_id, [])
        statuses = Counter(row.get("status") for row in judge_rows)
        rows.append({
            "document_id": document_id,
            "split": source.get("split"),
            "eligible_for_release_metrics": source.get("eligible_for_release_metrics"),
            "expects_formulas": source.get("expects_formulas"),
            "page_count": source.get("pages") or page_counts[document_id],
            "full_page_image_count": page_counts[document_id],
            "full_page_images_complete": page_counts[document_id] == (
                source.get("pages") or page_counts[document_id]
            ),
            "candidate_count": len(judge_rows),
            "text_layer_match_count": statuses.get("match", 0),
            "text_layer_match_is_truth": False,
            "residual_sheet_count": residual_counts[document_id],
            "sheet_image_references": sheet_counts[document_id],
            "human_page_sweep_completed_count": swept_counts[document_id],
            "human_page_sweep_record_count": workbook_counts[document_id],
            "human_candidate_verdict_count": 0,
            "missed_formula_coverage_proven": False,
        })
    return {
        "schema_version": 1,
        "sources": rows,
        "full_page_image_total": len(pages),
        "full_page_reviewed_total": sum(reviewed_pages.values()),
        "candidate_total": sum(row["candidate_count"] for row in rows),
        "text_layer_match_total": sum(
            row["text_layer_match_count"] for row in rows
        ),
        "residual_sheet_total": sum(row["residual_sheet_count"] for row in rows),
        "human_page_sweep_completed_total": sum(swept_counts.values()),
        "missed_formula_coverage_proven": False,
        "release_metric_ready": False,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--page-index", type=Path, required=True)
    parser.add_argument("--judge", type=Path, action="append", required=True)
    parser.add_argument("--sheet-index", type=Path, action="append", required=True)
    parser.add_argument("--workbook", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    payload = audit(
        args.registry,
        args.page_index,
        args.judge,
        args.sheet_index,
        args.workbook,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        key: value for key, value in payload.items() if key != "sources"
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
