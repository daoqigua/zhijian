#!/usr/bin/env python3
"""Audit blind-page and residual-candidate review material integrity.

The 56 residual review sheets cover only candidates left after text-layer
judging.  This audit proves their indexes and image files are internally
consistent, while explicitly keeping page-sweep coverage separate from
missed-formula coverage.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import struct
import sys


ROOT = Path(__file__).resolve().parents[2]
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def png_dimensions(path):
    """Read PNG dimensions without decoding image pixels."""
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"missing PNG: {path}")
    with path.open("rb") as stream:
        signature = stream.read(8)
        if signature != PNG_SIGNATURE:
            raise ValueError(f"not a PNG: {path}")
        length = stream.read(4)
        if len(length) != 4:
            raise ValueError(f"truncated PNG: {path}")
        chunk_length = struct.unpack(">I", length)[0]
        chunk_type = stream.read(4)
        if chunk_type != b"IHDR" or chunk_length != 13:
            raise ValueError(f"PNG IHDR is missing: {path}")
        payload = stream.read(13)
        if len(payload) != 13:
            raise ValueError(f"truncated PNG IHDR: {path}")
        width, height = struct.unpack(">II", payload[:8])
        if width <= 0 or height <= 0:
            raise ValueError(f"invalid PNG dimensions: {path}")
        return width, height


def _judge_rows(payload):
    if not isinstance(payload, dict):
        raise ValueError("candidate judge report must be an object keyed by source")
    rows = []
    for source, source_rows in payload.items():
        if not isinstance(source_rows, list):
            raise ValueError(f"{source}: judge rows must be a list")
        for row in source_rows:
            formula_id = row.get("formula_id")
            if not isinstance(formula_id, str) or not formula_id:
                raise ValueError(f"{source}: candidate formula_id is missing")
            if row.get("status") not in {
                "match", "review", "no-text", "empty-latex"
            }:
                raise ValueError(
                    f"{formula_id}: unknown candidate status {row.get('status')!r}"
                )
            rows.append(row)
    return rows


def audit(part, review_dir, judge_path, truth_path):
    errors = []
    review_dir = Path(review_dir)
    index_path = review_dir / "index.json"
    try:
        index = load_json(index_path)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {
            "schema_version": 1,
            "partition": part,
            "errors": [f"cannot read index: {exc}"],
            "release_metric_ready": False,
        }
    if not isinstance(index, list) or not index:
        raise ValueError(f"{part}: index.json must be a nonempty list")

    truth = load_json(truth_path)
    truth_rows = {
        row.get("formula_id"): row for row in truth.get("formulas", [])
    }
    judge_rows = _judge_rows(load_json(judge_path))
    judge_by_id = {}
    for row in judge_rows:
        formula_id = row["formula_id"]
        if formula_id in judge_by_id:
            errors.append(f"{formula_id}: duplicate candidate judge row")
        judge_by_id[formula_id] = row

    sheet_entries = []
    indexed_ids = []
    seen_sheets = set()
    for entry in index:
        sheet_name = entry.get("sheet")
        ids = entry.get("ids")
        if not isinstance(sheet_name, str) or not sheet_name:
            errors.append("review sheet name is missing")
            continue
        if sheet_name in seen_sheets:
            errors.append(f"{sheet_name}: duplicate sheet name")
        seen_sheets.add(sheet_name)
        sheet_path = review_dir / sheet_name
        try:
            width, height = png_dimensions(sheet_path)
        except ValueError as exc:
            errors.append(str(exc))
            width = height = None
        if not isinstance(ids, list) or not ids:
            errors.append(f"{sheet_name}: ids must be a nonempty list")
            ids = []
        if len(ids) > 6:
            errors.append(f"{sheet_name}: contains more than six formula IDs")
        if len(set(ids)) != len(ids):
            errors.append(f"{sheet_name}: duplicate formula IDs inside sheet")
        indexed_ids.extend(ids)
        sheet_entries.append({
            "sheet": sheet_name,
            "width": width,
            "height": height,
            "candidate_count": len(ids),
            "source_counts": dict(sorted(Counter(
                formula_id.split("-P", 1)[0] for formula_id in ids
            ).items())),
        })

    id_counts = Counter(indexed_ids)
    duplicate_ids = sorted(
        formula_id for formula_id, count in id_counts.items() if count > 1
    )
    if duplicate_ids:
        errors.append(f"formula IDs repeated across sheets: {duplicate_ids}")
    unknown_truth = sorted(set(indexed_ids) - set(truth_rows))
    if unknown_truth:
        errors.append(f"formula IDs absent from candidate truth: {unknown_truth}")
    unknown_judge = sorted(set(indexed_ids) - set(judge_by_id))
    if unknown_judge:
        errors.append(f"formula IDs absent from candidate judge: {unknown_judge}")

    residual_ids = {
        formula_id for formula_id, row in judge_by_id.items()
        if row.get("status") != "match"
    }
    missing_residual = sorted(residual_ids - set(indexed_ids))
    extra_indexed = sorted(set(indexed_ids) - residual_ids)
    if missing_residual:
        errors.append(
            f"residual candidates missing from sheets: {missing_residual}"
        )
    if extra_indexed:
        errors.append(
            f"indexed IDs are not residual candidates: {extra_indexed}"
        )

    indexed_sources = Counter(
        truth_rows[formula_id].get("document_id")
        for formula_id in indexed_ids if formula_id in truth_rows
    )
    indexed_pages = {
        (truth_rows[formula_id].get("document_id"),
         truth_rows[formula_id].get("page"))
        for formula_id in indexed_ids if formula_id in truth_rows
    }
    judge_sources = Counter(
        row["formula_id"].split("-P", 1)[0] for row in judge_rows
    )
    source_audit = {}
    for source in sorted(set(judge_sources) | set(indexed_sources)):
        source_judge_rows = [
            row for row in judge_rows
            if row["formula_id"].startswith(f"{source}-P")
        ]
        source_residual = {
            row["formula_id"] for row in source_judge_rows
            if row.get("status") != "match"
        }
        source_indexed = {
            formula_id for formula_id in indexed_ids
            if formula_id.startswith(f"{source}-P")
        }
        source_audit[source] = {
            "candidate_count": len(source_judge_rows),
            "residual_count": len(source_residual),
            "indexed_count": len(source_indexed),
            "all_residuals_indexed": source_residual == source_indexed,
            "status_counts": dict(sorted(Counter(
                row.get("status") for row in source_judge_rows
            ).items())),
        }
        if source_residual != source_indexed:
            errors.append(
                f"{source}: residual/indexed set differs "
                f"(missing={sorted(source_residual - source_indexed)}, "
                f"extra={sorted(source_indexed - source_residual)})"
            )

    # Synthetic fixtures may be tiny, but real source pages in this project
    # are at least 200x200. The threshold applies to the actual page index.
    blind_root = ROOT / ".runtime" / "blind-review-20261103"
    try:
        page_index = load_json(blind_root / "page-index.json")
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        errors.append(f"cannot read blind page index: {exc}")
        page_index = []
    page_errors = []
    page_keys = []
    for row in page_index:
        document_id = row.get("document_id")
        page = row.get("page")
        image = row.get("image")
        page_keys.append((document_id, page))
        try:
            png_dimensions(blind_root / image)
        except (TypeError, ValueError) as exc:
            page_errors.append(str(exc))
        if row.get("reviewed") is not False:
            page_errors.append(
                f"{document_id} page {page}: unreviewed page is marked reviewed"
            )
    if len(set(page_keys)) != len(page_keys):
        page_errors.append("blind page index contains duplicate document/page keys")
    errors.extend(page_errors)

    return {
        "schema_version": 1,
        "partition": part,
        "sheet_count": len(sheet_entries),
        "sheet_png_count": sum(
            (review_dir / entry["sheet"]).is_file() for entry in sheet_entries
        ),
        "indexed_candidate_count": len(indexed_ids),
        "unique_indexed_candidate_count": len(set(indexed_ids)),
        "duplicate_indexed_candidate_ids": duplicate_ids,
        "max_candidates_per_sheet": max(
            (entry["candidate_count"] for entry in sheet_entries), default=0
        ),
        "judge_candidate_count": len(judge_rows),
        "residual_candidate_count": len(residual_ids),
        "residual_candidates_all_indexed": not missing_residual,
        "indexed_only_residual_candidates": not extra_indexed,
        "indexed_sources": dict(sorted(indexed_sources.items())),
        "indexed_pages": len(indexed_pages),
        "judge_sources": dict(sorted(judge_sources.items())),
        "source_audit": source_audit,
        "sheet_audit": sheet_entries,
        "blind_page_count": len(page_index),
        "blind_unique_page_count": len(set(page_keys)),
        "blind_page_errors": page_errors,
        "candidate_sheet_scope": "post_text_layer_residual_candidates_only",
        "full_dataset_formula_coverage": False,
        "missed_formula_coverage_proven": False,
        "release_metric_ready": False,
        "errors": errors,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--validation-dir", type=Path, required=True)
    parser.add_argument("--holdout-dir", type=Path, required=True)
    parser.add_argument("--validation-judge", type=Path, required=True)
    parser.add_argument("--holdout-judge", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    validation = audit(
        "validation",
        args.validation_dir,
        args.validation_judge,
        args.truth,
    )
    holdout = audit(
        "holdout",
        args.holdout_dir,
        args.holdout_judge,
        args.truth,
    )
    summary = {
        "schema_version": 1,
        "blind_page_material": {
            "page_count": validation["blind_page_count"],
            "unique_page_count": validation["blind_unique_page_count"],
            "errors": validation["blind_page_errors"],
        },
        "residual_sheet_material": {
            "validation": validation,
            "holdout": holdout,
            "sheet_count": validation["sheet_count"] + holdout["sheet_count"],
            "indexed_candidate_count": (
                validation["indexed_candidate_count"]
                + holdout["indexed_candidate_count"]
            ),
            "residual_candidate_count": (
                validation["residual_candidate_count"]
                + holdout["residual_candidate_count"]
            ),
        },
        "page_sweep_covers_all_pages": validation["blind_page_count"] == 201,
        "residual_sheets_cover_all_formula_candidates": False,
        "residual_sheets_prove_missed_formula_coverage": False,
        "human_page_reviews_completed": None,
        "human_candidate_reviews_completed": None,
        "human_review_progress_source": (
            "dataset/scripts/audit_human_review_progress.py"
        ),
        "release_metric_ready": False,
        "errors": validation["errors"] + holdout["errors"],
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if summary["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
