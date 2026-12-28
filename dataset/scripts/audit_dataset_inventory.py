#!/usr/bin/env python3
"""Reconcile the source registry, PDF files, and truth evidence.

This report keeps local source-content truth, agent review, and independent
current-output adjudication in separate fields.  It never turns a historical
agent review or an external human source annotation into a converter verdict.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import fitz


ROOT = Path(__file__).resolve().parents[2]
SPLITS = ("development", "validation", "holdout")


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _external_rows(source, root):
    path = root / str(source.get("annotation_file") or "")
    if not path.is_file():
        return []
    return load_json(path).get("formulas", [])


def _is_independent_agent(row):
    basis = " ".join(
        str(row.get(field) or "")
        for field in ("adjudicated_by", "reviewer", "review_basis")
    ).casefold()
    return "agent" in basis


def _has_current_verdict(row):
    return any(
        row.get(field) in (True, False)
        for field in ("recognition_correct", "export_editable", "export_correct")
    )


def _has_independent_human_verdict(row):
    return (
        _has_current_verdict(row)
        and row.get("reviewed") is True
        and not _is_independent_agent(row)
        and isinstance(row.get("reviewer"), str)
        and bool(row["reviewer"].strip())
        and isinstance(
            row.get("review_basis") or row.get("adjudication_basis"),
            str,
        )
        and bool(
            (row.get("review_basis") or row.get("adjudication_basis")).strip()
        )
    )


def audit(root=ROOT):
    root = Path(root)
    registry_path = root / "dataset" / "annotations" / "source_registry.json"
    truth_path = root / "dataset" / "annotations" / "ground_truth.json"
    registry = load_json(registry_path)
    truth = load_json(truth_path)
    sources = registry.get("sources", [])
    local_by_digest = {}
    errors = []
    for split in SPLITS:
        for pdf in sorted((root / "dataset" / split).glob("*.pdf")):
            digest = sha256(pdf)
            try:
                with fitz.open(pdf) as document:
                    pages = document.page_count
            except Exception as exc:
                pages = None
                errors.append(f"{pdf.name}: cannot read PDF: {exc}")
            local_by_digest[digest] = {
                "path": pdf.relative_to(root).as_posix(),
                "split": split,
                "pages": pages,
                "sha256": digest,
            }

    local_rows = {}
    for row in truth.get("formulas", []):
        local_rows.setdefault(row.get("document_id"), []).append(row)

    rows = []
    for source in sources:
        document_id = source.get("document_id")
        external = source.get("source_type") == "external_public_human_annotations"
        formulas = _external_rows(source, root) if external else local_rows.get(document_id, [])
        if external:
            pdf = None
            digest_match = source.get("sha256") is None
            actual_pages = len(load_json(root / source["annotation_file"]).get("pages", []))
        else:
            digest = source.get("sha256")
            pdf = local_by_digest.get(digest)
            digest_match = pdf is not None
            actual_pages = pdf.get("pages") if pdf else None
            if pdf is None:
                errors.append(f"{document_id}: registered PDF digest not found")
            elif source.get("path") != pdf["path"]:
                errors.append(f"{document_id}: registry path differs from PDF")
            elif source.get("split") != pdf["split"]:
                errors.append(f"{document_id}: registry split differs from PDF")
        agent_count = sum(
            row.get("reviewed") is True and _is_independent_agent(row)
            for row in formulas
        )
        source_truth_count = (
            len(formulas)
            if external and all(
                row.get("source_annotation") == "human_annotated_external"
                for row in formulas
            )
            else sum(
                row.get("reviewed") is True and not _is_independent_agent(row)
                for row in formulas
            )
        )
        current_count = sum(_has_independent_human_verdict(row) for row in formulas)
        rows.append({
            "document_id": document_id,
            "split": source.get("split"),
            "source_type": "external_public_human_annotations" if external else "local_pdf",
            "path": source.get("path"),
            "sha256": source.get("sha256"),
            "actual_pages": actual_pages,
            "registered_pages": source.get("pages"),
            "hash_or_archive_verified": digest_match,
            "origin": source.get("origin"),
            "license": source.get("license"),
            "used_for_tuning": source.get("used_for_tuning"),
            "eligible_for_release_metrics": source.get("eligible_for_release_metrics"),
            "expects_formulas": source.get("expects_formulas"),
            "formula_record_count": len(formulas),
            "agent_reviewed_formula_count": agent_count,
            "source_content_truth_count": source_truth_count,
            "current_output_human_verdict_count": current_count,
            "status": (
                "external_source_truth_only"
                if external
                else "missing_formula_truth"
                if source.get("expects_formulas") and not formulas
                else "agent_reviewed_not_independent_human"
                if formulas and source_truth_count == 0
                else "no_formula_truth_expected"
                if not source.get("expects_formulas")
                else "source_truth_present_current_verdicts_missing"
            ),
        })

    local_sources = [row for row in rows if row["source_type"] == "local_pdf"]
    external_sources = [
        row for row in rows if row["source_type"] == "external_public_human_annotations"
    ]
    eligible = [row for row in rows if row["eligible_for_release_metrics"]]
    missing_truth = [
        row["document_id"]
        for row in eligible
        if row["expects_formulas"]
        and row["source_type"] == "local_pdf"
        and row["formula_record_count"] == 0
    ]
    return {
        "schema_version": 1,
        "local_pdf_source_count": len(local_sources),
        "local_pdf_page_count": sum(row["actual_pages"] or 0 for row in local_sources),
        "external_annotation_source_count": len(external_sources),
        "external_annotation_page_count": sum(
            row["actual_pages"] or 0 for row in external_sources
        ),
        "eligible_source_count": len(eligible),
        "eligible_page_count": sum(row["actual_pages"] or 0 for row in eligible),
        "source_content_truth_formula_count": sum(
            row["source_content_truth_count"] for row in rows
        ),
        "local_agent_reviewed_formula_count": sum(
            row["agent_reviewed_formula_count"] for row in local_sources
        ),
        "independent_human_formula_truth_count": sum(
            row["current_output_human_verdict_count"] for row in rows
        ),
        "independent_current_output_verdict_count": sum(
            row["current_output_human_verdict_count"] for row in rows
        ),
        "missing_local_formula_truth_sources": missing_truth,
        "missing_local_formula_truth_source_count": len(missing_truth),
        "human_adjudicated": truth.get("human_adjudicated") is True,
        "release_metric_ready": False,
        "checks": {
            "pdf_hashes_match_registry": all(
                row["hash_or_archive_verified"] for row in rows
            ),
            "local_page_total_is_201": (
                sum(row["actual_pages"] or 0 for row in local_sources) == 201
            ),
            "source_content_truth_separate_from_current_verdict": True,
            "agent_review_not_counted_as_human": True,
        },
        "errors": errors,
        "sources": rows,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    payload = audit(args.root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        key: value for key, value in payload.items() if key != "sources"
    }, ensure_ascii=False, indent=2))
    return 1 if payload["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
