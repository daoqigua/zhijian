#!/usr/bin/env python3
"""Audit fragment granularity in a candidate-blind detection truth file.

The source detection file records independent text-layer candidates. Those
boxes are useful review evidence, but short scripts, symbols, operators, and
stacked fraction pieces can be counted as separate "formulas". This audit
keeps the original boxes and additionally reports conservative geometry-based
merge candidates. It never promotes a group to complete-formula truth.
"""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
from pathlib import Path
import re


NARROW_WIDTH = 20.0
SHORT_NORMALIZED_TEXT = 2


def _bbox(row):
    value = row.get("bbox")
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError(f'{row.get("formula_id")!r}: bbox must have four values')
    box = [float(item) for item in value]
    if (
        not all(math.isfinite(item) for item in box)
        or box[2] <= box[0]
        or box[3] <= box[1]
    ):
        raise ValueError(f'{row.get("formula_id")!r}: invalid bbox')
    return box


def _normalized_source_text(row):
    return "".join(
        character.casefold()
        for character in str(row.get("source_text") or "")
        if character.isalnum()
    )


def _overlap(a, b):
    return max(0.0, min(a[2], b[2]) - max(a[0], b[0]))


def _vertical_overlap(a, b):
    return max(0.0, min(a[3], b[3]) - max(a[1], b[1]))


def _horizontal_gap(a, b):
    return max(0.0, max(a[0], b[0]) - min(a[2], b[2]))


def _vertical_gap(a, b):
    return max(0.0, max(a[1], b[1]) - min(a[3], b[3]))


def _merge_signals(left, right, merge_gap, overlap_ratio):
    a, b = _bbox(left), _bbox(right)
    signals = []
    min_height = min(a[3] - a[1], b[3] - b[1])
    min_width = min(a[2] - a[0], b[2] - b[0])
    horizontal_overlap = _overlap(a, b)
    vertical_overlap = _vertical_overlap(a, b)
    if (
        horizontal_overlap >= min_width * overlap_ratio
        and _vertical_gap(a, b) <= merge_gap
        and not left.get("inline", True)
        and not right.get("inline", True)
    ):
        signals.append("vertical_fragment_geometry")
    if (
        vertical_overlap >= min_height * overlap_ratio
        and _horizontal_gap(a, b) <= merge_gap
    ):
        signals.append("same_line_fragment_geometry")
    return signals


def _union(rows):
    boxes = [_bbox(row) for row in rows]
    return [
        min(box[0] for box in boxes),
        min(box[1] for box in boxes),
        max(box[2] for box in boxes),
        max(box[3] for box in boxes),
    ]


def _components(rows, merge_gap, overlap_ratio):
    parent = list(range(len(rows)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def merge(left, right):
        left, right = find(left), find(right)
        if left != right:
            parent[right] = left

    for left_index, left in enumerate(rows):
        for right_index in range(left_index + 1, len(rows)):
            right = rows[right_index]
            if left["page"] != right["page"]:
                continue
            signals = _merge_signals(left, right, merge_gap, overlap_ratio)
            if not signals:
                continue
            merge(left_index, right_index)

    groups = {}
    for index, row in enumerate(rows):
        root = find(index)
        groups.setdefault(root, []).append(row)
    result = []
    for members in groups.values():
        # Recompute the component signal union from every pair inside the
        # final component after all union operations have completed.
        signals = set()
        for left_index in range(len(members)):
            for right_index in range(left_index + 1, len(members)):
                signals.update(_merge_signals(
                    members[left_index],
                    members[right_index],
                    merge_gap,
                    overlap_ratio,
                ))
        result.append((members, signals))
    return result


def _counter_dict(values):
    return dict(sorted(Counter(values).items()))


def audit(rows, merge_gap=4.0, overlap_ratio=0.5):
    if not isinstance(rows, list) or not rows:
        raise ValueError("formulas must be a nonempty list")
    if merge_gap < 0 or not math.isfinite(merge_gap):
        raise ValueError("merge_gap must be a finite nonnegative number")
    if not 0 < overlap_ratio <= 1:
        raise ValueError("overlap_ratio must be in (0, 1]")
    seen = set()
    for row in rows:
        formula_id = row.get("formula_id")
        if not isinstance(formula_id, str) or not formula_id:
            raise ValueError("every candidate requires a formula_id")
        if formula_id in seen:
            raise ValueError(f"duplicate formula_id: {formula_id}")
        seen.add(formula_id)
        page = row.get("page")
        if type(page) is not int or page < 0:
            raise ValueError(f"{formula_id}: page must be a nonnegative integer")
        _bbox(row)

    grouped_rows = {}
    for row in rows:
        grouped_rows.setdefault(row.get("document_id"), []).append(row)

    groups = []
    for document_id, document_rows in sorted(grouped_rows.items()):
        for page in sorted({row["page"] for row in document_rows}):
            page_rows = sorted(
                (row for row in document_rows if row["page"] == page),
                key=lambda row: (
                    _bbox(row)[1],
                    _bbox(row)[0],
                    row["formula_id"],
                ),
            )
            components = _components(
                page_rows,
                merge_gap,
                overlap_ratio,
            )
            for component, signals in components:
                ids = sorted(row["formula_id"] for row in component)
                normalized = [
                    _normalized_source_text(row) for row in component
                ]
                groups.append({
                    "group_id": (
                        f"{document_id}-P{page + 1:03d}-"
                        f"{len(groups) + 1:05d}"
                    ),
                    "document_id": document_id,
                    "page": page,
                    "candidate_ids": ids,
                    "candidate_count": len(component),
                    "bbox": _union(component),
                    "source_text": " ".join(
                        str(row.get("source_text") or "")
                        for row in component
                    ),
                    "normalized_source_text": "".join(normalized),
                    "short_fragment_count": sum(
                        len(value) <= SHORT_NORMALIZED_TEXT
                        for value in normalized
                    ),
                    "merge_signals": sorted(signals),
                    "status": "candidate_requires_source_page_review",
                    "complete_formula_truth": False,
                })

    by_document = {}
    for document_id in sorted(grouped_rows):
        document_rows = grouped_rows[document_id]
        document_groups = [
            group for group in groups if group["document_id"] == document_id
        ]
        by_document[document_id] = {
            "candidate_boxes": len(document_rows),
            "candidate_pages": len({row["page"] for row in document_rows}),
            "short_text_boxes": sum(
                len(_normalized_source_text(row)) <= SHORT_NORMALIZED_TEXT
                for row in document_rows
            ),
            "narrow_boxes": sum(
                _bbox(row)[2] - _bbox(row)[0] <= NARROW_WIDTH
                for row in document_rows
            ),
            "single_candidate_groups": sum(
                group["candidate_count"] == 1 for group in document_groups
            ),
            "multi_candidate_groups": sum(
                group["candidate_count"] > 1 for group in document_groups
            ),
            "conservative_group_candidates": len(document_groups),
        }

    normalized_lengths = [
        len(_normalized_source_text(row)) for row in rows
    ]
    widths = [_bbox(row)[2] - _bbox(row)[0] for row in rows]
    return {
        "schema_version": 1,
        "audit_kind": "fragment_granularity",
        "formal_ground_truth": False,
        "formal_complete_formula_count": None,
        "metric_ready": False,
        "candidate_boxes": len(rows),
        "short_text_boxes": sum(
            length <= SHORT_NORMALIZED_TEXT for length in normalized_lengths
        ),
        "narrow_boxes": sum(width <= NARROW_WIDTH for width in widths),
        "conservative_group_candidates": len(groups),
        "single_candidate_groups": sum(
            group["candidate_count"] == 1 for group in groups
        ),
        "multi_candidate_groups": sum(
            group["candidate_count"] > 1 for group in groups
        ),
        "group_size_distribution": _counter_dict(
            group["candidate_count"] for group in groups
        ),
        "merge_signal_counts": _counter_dict(
            signal for group in groups for signal in group["merge_signals"]
        ),
        "by_document": by_document,
        "parameters": {
            "merge_gap_points": merge_gap,
            "overlap_ratio": overlap_ratio,
            "narrow_width_points": NARROW_WIDTH,
            "short_normalized_text_max": SHORT_NORMALIZED_TEXT,
        },
        "warning": (
            "Geometry-based groups are review candidates only. They cannot "
            "establish complete formula boundaries, Recall, Precision, or F1."
        ),
        "groups": groups,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--merge-gap", type=float, default=4.0)
    parser.add_argument("--overlap-ratio", type=float, default=0.5)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        payload = json.loads(args.input.read_text(encoding="utf-8-sig"))
        rows = payload.get("formulas") if isinstance(payload, dict) else None
        result = audit(
            rows,
            merge_gap=args.merge_gap,
            overlap_ratio=args.overlap_ratio,
        )
        result["input"] = str(args.input.resolve())
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(json.dumps({
            key: result[key]
            for key in (
                "candidate_boxes",
                "short_text_boxes",
                "narrow_boxes",
                "conservative_group_candidates",
                "multi_candidate_groups",
                "metric_ready",
            )
        }, ensure_ascii=False, indent=2))
        return 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(str(exc), file=__import__("sys").stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
