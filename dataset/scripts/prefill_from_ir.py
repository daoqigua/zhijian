#!/usr/bin/env python3
"""Pre-fill ground-truth candidates from a converted semantic IR.

This is an annotation aid only: it never sets adjudication booleans and never
marks rows as reviewed. A human must confirm every row against the source crop
before `recognition_correct` / `export_editable` / `export_correct` get values.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from semantic.benchmark import match_formulas
from semantic.pipeline import atomic_json


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ir", required=True, type=Path, help="converted *.semantic.json")
    ap.add_argument("--truth", required=True, type=Path, help="existing ground_truth.json (may be empty)")
    ap.add_argument("--split", required=True, choices=("development", "validation", "holdout"))
    ap.add_argument("--source-group", required=True, help="document id, e.g. ARXIV2101_00131")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    document = json.loads(args.ir.resolve().read_text(encoding="utf-8-sig"))
    digest = document.get("source", {}).get("sha256")
    if not digest:
        raise ValueError("IR is missing source sha256")
    truth = json.loads(args.truth.resolve().read_text(encoding="utf-8-sig"))
    existing = {row.get("formula_id"): row for row in truth.get("formulas", [])}
    predictions = document.get("formulas", [])
    candidates = [{"formula_id": f"PRE-{args.source_group}-{i:04d}",
                   "page": f.get("page", 0), "bbox": list(f.get("bbox") or []),
                   "inline": bool(f.get("inline")), "latex": f.get("latex", "")}
                  for i, f in enumerate(predictions)]
    matches = match_formulas(candidates, [row for row in truth.get("formulas", [])], threshold=0.5) if existing else []
    matched_refs = {id(m["reference"]) for m in matches if m["prediction"] is not None}
    added, updated = 0, 0
    for i, pred in enumerate(predictions):
        fid = f"{args.source_group}-P{i:04d}"
        row = existing.get(fid)
        if row is None:
            row = {"formula_id": fid, "document_id": args.source_group,
                   "source_group": args.source_group, "split": args.split,
                   "source_sha256": digest, "page": pred.get("page", 0),
                   "bbox": list(pred.get("bbox") or []), "inline": bool(pred.get("inline")),
                   "latex": pred.get("latex", ""), "equation_number": pred.get("equation_number"),
                   "multi_line": None, "complexity": None,
                   "recognition_correct": None, "export_editable": None, "export_correct": None,
                   "reviewed": False, "detection_reviewed": False,
                   "bbox_provenance": "model_candidate_prefill",
                   "notes": "candidate from model IR; requires human confirmation"}
            truth.setdefault("formulas", []).append(row)
            added += 1
        else:
            for key in ("bbox", "latex"):
                row[key] = row.get(key) or pred.get(key)
            updated += 1
    truth.setdefault("source_groups", {}).setdefault(args.source_group, {
        "source_sha256": digest, "split": args.split,
        "prefill": {"tool": "dataset/scripts/prefill_from_ir.py", "added": added, "updated": updated}})
    summary = {"source_group": args.source_group, "added": added, "updated": updated,
               "matched_to_existing": len(matched_refs),
               "warning": "model candidates are NOT ground truth; human adjudication required"}
    if not args.dry_run:
        atomic_json(args.truth.resolve(), truth)
    print(json.dumps(summary, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
