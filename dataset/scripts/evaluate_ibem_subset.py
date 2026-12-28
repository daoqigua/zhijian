#!/usr/bin/env python3
"""Evaluate saved converter IR against the prediction-blind IBEM subset.

This command only reads a completed benchmark report and the IBEM manifest.
It does not run the model or derive truth from model output.
"""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import fitz


def iou(a, b):
    left, top = max(a[0], b[0]), max(a[1], b[1])
    right, bottom = min(a[2], b[2]), min(a[3], b[3])
    intersection = max(0.0, right - left) * max(0.0, bottom - top)
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return intersection / (area_a + area_b - intersection)


def containment(reference, prediction):
    """Fraction of official formula span inside a prediction rectangle."""
    left, top = max(reference[0], prediction[0]), max(reference[1], prediction[1])
    right = min(reference[2], prediction[2])
    bottom = min(reference[3], prediction[3])
    intersection = max(0.0, right - left) * max(0.0, bottom - top)
    area = (reference[2] - reference[0]) * (reference[3] - reference[1])
    return intersection / area


def ratio(numerator, denominator):
    return numerator / denominator if denominator else None


def f1(precision, recall):
    if precision is None or recall is None:
        return None
    return 2 * precision * recall / (precision + recall) if precision + recall else 0.0


def normalized_latex(value):
    return "".join((value or "").split())


def strict_matches(rows, predictions):
    """One-to-one maximum-IoU match per page at the official 0.5 threshold.

    All predictions for the page participate in the assignment. Using only
    each reference's best-IoU candidate can repeat one prediction across
    multiple references and inflate strict recall.
    """
    from scipy.optimize import linear_sum_assignment

    result, matched_predictions = [], set()
    for page in sorted({row["page"] for row in rows}):
        refs = [row for row in rows if row["page"] == page]
        page_predictions = [
            prediction
            for prediction in predictions
            if prediction["page"] == page
        ]
        if not refs or not page_predictions:
            result.extend((row, None) for row in refs)
            continue
        weights = [
            [iou(row["bbox"], prediction["bbox"]) for prediction in page_predictions]
            for row in refs
        ]
        refs_index, predictions_index = linear_sum_assignment(weights, maximize=True)
        assignment = {}
        for reference_index, prediction_index in zip(refs_index, predictions_index):
            score = weights[reference_index][prediction_index]
            if score >= 0.5:
                assignment[reference_index] = (
                    page_predictions[prediction_index],
                    score,
                )
        for index, row in enumerate(refs):
            matched = assignment.get(index)
            if matched:
                matched_predictions.add(matched[0]["id"])
            result.append((row, matched))
    return result, matched_predictions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--run-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    formulas = manifest["formulas"]
    page_ids = {page["page_id"]: page["page"] for page in manifest["pages"]}
    reports, missing = {}, []
    all_predictions = []
    for page in manifest["pages"]:
        page_id = page["page_id"]
        candidates = (
            f"ibem-run-paddle-v3-{page_id.replace('_', '-')}",
            f"ibem-run-paddle-v2-{page_id.replace('_', '-')}",
            f"ibem-run-paddle-{page_id.replace('_', '-')}",
        )
        report_path = next(
            (
                args.run_root / run_directory / "benchmark_report.json"
                for run_directory in candidates
                if (args.run_root / run_directory / "benchmark_report.json").is_file()
            ),
            None,
        )
        if report_path is None:
            missing.append(page_id)
            continue
        report = json.loads(report_path.read_text(encoding="utf-8"))
        reports[page_id] = report
        ir_path = Path(report["ir"])
        document = json.loads(ir_path.read_text(encoding="utf-8-sig"))
        for prediction in document.get("formulas", []):
            all_predictions.append(
                {
                    "id": prediction["id"],
                    "page": page["page"],
                    "page_id": page_id,
                    "bbox": prediction["bbox"],
                    "inline": bool(prediction.get("inline")),
                    "latex": prediction.get("latex"),
                    "status": prediction.get("status"),
                    "crop_scope": prediction.get("crop_scope"),
                    "source_region_method": (
                        (prediction.get("checks") or {}).get("source_region_method")
                    ),
                }
            )
    if missing:
        raise RuntimeError(f"missing benchmark reports for {missing}")

    # Greedy diagnostics only annotate each truth row. Strict one-to-one metrics
    # below use the project's maximum-weight bipartite assignment.
    rows = []
    for formula in formulas:
        predictions = [
            prediction
            for prediction in all_predictions
            if prediction["page"] == formula["page"]
        ]
        best_iou = max(predictions, key=lambda p: iou(formula["bbox"], p["bbox"]), default=None)
        best_contain = max(
            predictions,
            key=lambda p: containment(formula["bbox"], p["bbox"]),
            default=None,
        )
        rows.append(
            {
                **formula,
                "page": page_ids[formula["page_id"]],
                "prediction": best_iou,
                "best_iou": iou(formula["bbox"], best_iou["bbox"]) if best_iou else 0.0,
                "containment_iou_candidate": best_contain,
                "containment": (
                    containment(formula["bbox"], best_contain["bbox"])
                    if best_contain
                    else 0.0
                ),
            }
        )

    matches, matched_predictions = strict_matches(rows, all_predictions)
    true_positive = sum(matched is not None for _, matched in matches)
    predictions_count = len(all_predictions)
    references_count = len(formulas)
    precision = ratio(true_positive, predictions_count)
    recall = ratio(true_positive, references_count)

    by_kind = {}
    for kind, expected in (("inline", True), ("display", False)):
        subset = [row for row in rows if bool(row["inline"]) == expected]
        subset_matches = [
            (row, matched)
            for row, matched in matches
            if bool(row["inline"]) == expected
        ]
        hits = sum(matched is not None for _, matched in subset_matches)
        # Class metrics must retain the full denominator for each class.
        # A prediction matched to the other class is still a false positive
        # for this class, just like a globally unmatched prediction.
        spurious = sum(
            bool(prediction["inline"]) == expected
            and not any(
                matched_prediction[0]["id"] == prediction["id"]
                for _, matched_prediction in subset_matches
                if matched_prediction is not None
            )
            for prediction in all_predictions
        )
        p, r = ratio(hits, hits + spurious), ratio(hits, len(subset))
        exact = sum(
            matched is not None
            and matched[0].get("latex") == row.get("latex")
            for row, matched in subset_matches
        )
        normalized = sum(
            matched is not None
            and normalized_latex(matched[0].get("latex"))
            == normalized_latex(row.get("latex"))
            for row, matched in subset_matches
        )
        by_kind[kind] = {
            "references": len(subset),
            "matched": hits,
            "missing": len(subset) - hits,
            "spurious": spurious,
            "precision": p,
            "recall": r,
            "f1": f1(p, r),
            "latex_exact": exact,
            "latex_normalized": normalized,
            "latex_exact_coverage": ratio(exact, len(subset)),
            "latex_normalized_coverage": ratio(normalized, len(subset)),
        }

    contained = sum(row["containment"] >= 0.95 for row in rows)
    contained_inline = sum(
        row["containment"] >= 0.95 and row["inline"] for row in rows
    )
    contained_display = sum(
        row["containment"] >= 0.95 and not row["inline"] for row in rows
    )
    parent_block = sum(
        bool(prediction.get("inline"))
        and (
            prediction.get("crop_scope") == "parent_block"
            or prediction.get("source_region_method") == "parent_block"
        )
        for prediction in all_predictions
    )
    native = sum(
        (report.get("export") or {}).get("actual_native_equations") or 0
        for report in reports.values()
    )
    exact = sum(
        matched is not None and matched[0].get("latex") == row.get("latex")
        for row, matched in matches
    )
    normalized = sum(
        matched is not None
        and normalized_latex(matched[0].get("latex"))
        == normalized_latex(row.get("latex"))
        for row, matched in matches
    )

    result = {
        "schema_version": 1,
        "dataset": "IBEM official test subset",
        "source_record": manifest["source_record"],
        "doi": manifest["doi"],
        "license": manifest["license"],
        "archive_md5": manifest["archive_md5"],
        "archive_sha256": manifest["archive_sha256"],
        "prediction_blind_subset": True,
        "model_candidate_used_as_truth": False,
        "documents": len(manifest["pages"]),
        "pages": len(manifest["pages"]),
        "references": references_count,
        "inline_references": sum(row["inline"] for row in formulas),
        "display_references": sum(not row["inline"] for row in formulas),
        "predictions": predictions_count,
        "prediction_inline": sum(row["inline"] for row in all_predictions),
        "prediction_display": sum(not row["inline"] for row in all_predictions),
        "parent_block_inline_predictions": parent_block,
        "strict_span_iou_0_5": {
            "matched": true_positive,
            "missing": references_count - true_positive,
            "spurious": predictions_count - true_positive,
            "precision": precision,
            "recall": recall,
            "f1": f1(precision, recall),
        },
        "official_formula_contained_0_95": {
            "diagnostic": (
                "Fraction of each official formula bbox inside one prediction "
                "bbox; not a substitute for strict span matching."
            ),
            "matched": contained,
            "missing": references_count - contained,
            "inline": contained_inline,
            "display": contained_display,
        },
        "latex_string_agreement_on_strict_matches": {
            "exact": exact,
            "normalized": normalized,
            "exact_coverage": ratio(exact, references_count),
            "normalized_coverage": ratio(normalized, references_count),
            "note": "Diagnostic string agreement; not semantic or human correctness.",
        },
        "by_kind": by_kind,
        "native_omml_objects": native,
        "native_omml_to_predictions": ratio(native, predictions_count),
        "scientific_correctness": "unresolved",
        "word_export_correctness": "unresolved",
        "automatic_accept_precision": "undefined (all predictions remain review)",
        "release_qualified": False,
        "reason": (
            "IBEM supplies human detection/transcript truth, but the current "
            "converter output still lacks per-formula independent adjudication "
            "of recognition and Word export correctness."
        ),
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
