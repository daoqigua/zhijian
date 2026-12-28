#!/usr/bin/env python3
"""Build a current-output review queue for the sealed IBEM subset.

The official IBEM annotations provide independent source content truth. This
tool keeps them separate from verdicts for the converter: it pins each saved
prediction to its DOCX formula object, creates model-blind source crops for a
first review pass, and leaves all recognition and export verdicts unset.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import importlib.util
import json
from pathlib import Path
import zipfile

from lxml import etree
from PIL import Image, ImageDraw


NS = {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
}
SOURCE_FIELDS = (
    "review_id",
    "formula_id",
    "document_id",
    "source_group",
    "source_sha256",
    "page_id",
    "page",
    "bbox",
    "fragment_bboxes",
    "inline",
    "multi_line",
    "source_latex",
    "source_crop",
)
MODEL_FIELDS = (
    "review_id",
    "formula_id",
    "strict_prediction",
    "best_iou_prediction",
    "best_containment_prediction",
    "docx",
)


def _load_evaluator():
    path = Path(__file__).with_name("evaluate_ibem_subset.py")
    spec = importlib.util.spec_from_file_location("ibem_evaluator", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_sha256(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _page_payload(page):
    page_id = page.get("page_id")
    page_number = page.get("page")
    if not isinstance(page_id, str) or not page_id:
        raise ValueError("every IBEM page requires page_id")
    if type(page_number) is not int or page_number < 0:
        raise ValueError(f"{page_id}: page must be a nonnegative integer")
    return {
        "page_id": page_id,
        "page": page_number,
        "image_path": page.get("image_path"),
        "width": page.get("width"),
        "height": page.get("height"),
        "image_sha256": page.get("image_sha256"),
    }


def _merge_source_provenance(formulas, source_manifest):
    if source_manifest is None:
        return list(formulas)
    source_pages = {
        page.get("page_id"): page
        for page in source_manifest.get("pages", [])
        if page.get("page_id")
    }
    source_formulas = source_manifest.get("formulas")
    if not isinstance(source_formulas, list) or not source_formulas:
        raise ValueError("source manifest requires nonempty formulas")
    source_by_id = {}
    for source in source_formulas:
        formula_id = source.get("formula_id")
        if formula_id in source_by_id:
            raise ValueError(f"duplicate source formula_id: {formula_id}")
        if not _is_sha256(source.get("source_sha256")):
            raise ValueError(
                f"{formula_id}: source manifest SHA-256 is missing or invalid"
            )
        page = source_pages.get(source.get("page_id"))
        if page is None:
            raise ValueError(
                f"{formula_id}: source manifest page is missing"
            )
        page_sha256 = page.get("pdf_sha256")
        if not _is_sha256(page_sha256):
            raise ValueError(
                f"{formula_id}: source page PDF SHA-256 is missing or invalid"
            )
        if source.get("source_sha256") != page_sha256:
            raise ValueError(
                f"{formula_id}: source SHA-256 differs from its page PDF hash"
            )
        source_by_id[formula_id] = source
    formula_ids = {formula.get("formula_id") for formula in formulas}
    if set(source_by_id) != formula_ids:
        raise ValueError(
            "source manifest formula IDs differ from converter manifest "
            f"(missing={sorted(formula_ids - set(source_by_id))}, "
            f"extra={sorted(set(source_by_id) - formula_ids)})"
        )
    merged = []
    compared_fields = (
        "document_id",
        "source_group",
        "page_id",
        "page",
        "bbox",
        "inline",
        "latex",
    )
    for formula in formulas:
        source = source_by_id[formula["formula_id"]]
        for field in compared_fields:
            if formula.get(field) != source.get(field):
                raise ValueError(
                    f"{formula['formula_id']}: source manifest {field} differs"
                )
        row = dict(formula)
        for field in (
            "source_sha256",
            "official_split",
            "license",
            "annotation_source",
            "review_basis",
            "source_annotation",
            "official_partition",
        ):
            if field in source:
                row[field] = source[field]
        merged.append(row)
    return merged


def _load_run(page, run_root):
    page_id = page["page_id"]
    for prefix in (
        "ibem-run-paddle-v3",
        "ibem-run-paddle-v2",
        "ibem-run-paddle",
    ):
        directory = run_root / f"{prefix}-{page_id.replace('_', '-')}"
        report_path = directory / "benchmark_report.json"
        if report_path.is_file():
            break
    else:
        raise ValueError(f"{page_id}: benchmark_report.json is missing")
    report = json.loads(report_path.read_text(encoding="utf-8-sig"))
    ir_path = Path(report["ir"])
    document = json.loads(ir_path.read_text(encoding="utf-8-sig"))
    predictions = []
    for prediction in document.get("formulas", []):
        predictions.append({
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
            "crop": prediction.get("crop"),
        })
    return {
        "page_id": page_id,
        "report_path": str(report_path),
        "report": report,
        "ir_path": str(ir_path),
        "predictions": predictions,
    }


def _audit_docx(run):
    report = run["report"]
    export = report.get("export") or {}
    reported = export.get("reported_export_counts") or {}
    docx_path = Path(export.get("docx") or reported.get("out") or "")
    errors = []
    if not docx_path.is_file():
        return {
            "page_id": run["page_id"],
            "docx": str(docx_path),
            "ok": False,
            "errors": ["DOCX file is missing"],
            "manifest_entries": {},
        }
    actual_sha256 = sha256(docx_path)
    declared_sha256 = (
        export.get("docx_sha256")
        or reported.get("docx_sha256")
    )
    if actual_sha256 != declared_sha256:
        errors.append("DOCX SHA-256 differs from benchmark export")
    expected_ids = {prediction["id"] for prediction in run["predictions"]}
    manifest = reported.get("formula_manifest")
    if not isinstance(manifest, list):
        manifest = []
        errors.append("formula manifest is missing")
    entries = {}
    paths = set()
    for entry in manifest:
        formula_id = entry.get("formula_id")
        if formula_id in entries:
            errors.append(f"duplicate manifest formula_id: {formula_id}")
            continue
        entries[formula_id] = {
            "kind": entry.get("kind"),
            "paths": list(entry.get("paths") or []),
        }
        if entry.get("kind") != "native":
            errors.append(f"{formula_id}: manifest kind is not native")
        for node_path in entry.get("paths") or []:
            if node_path in paths:
                errors.append(f"duplicate OMML path: {node_path}")
            paths.add(node_path)
    if set(entries) != expected_ids:
        errors.append(
            "formula manifest IDs do not equal saved prediction IDs "
            f"(missing={sorted(expected_ids - set(entries))}, "
            f"unknown={sorted(set(entries) - expected_ids)})"
        )
    try:
        with zipfile.ZipFile(docx_path) as archive:
            root = etree.fromstring(archive.read("word/document.xml"))
        omath_nodes = root.xpath("//m:oMath", namespaces=NS)
        for formula_id, entry in entries.items():
            for node_path in entry["paths"]:
                found = root.xpath(node_path, namespaces=NS)
                if (
                    len(found) != 1
                    or found[0].tag
                    != f"{{{NS['m']}}}oMath"
                ):
                    errors.append(
                        f"{formula_id}: OMML path does not resolve uniquely: "
                        f"{node_path}"
                    )
        if len(paths) != len(omath_nodes):
            errors.append(
                "manifest path count differs from actual m:oMath object count"
            )
        for entry in entries.values():
            for node_path in entry["paths"]:
                found = root.xpath(node_path, namespaces=NS)
                if len(found) == 1:
                    entry["text"] = "".join(
                        found[0].xpath(".//m:t/text()", namespaces=NS)
                    )
    except (OSError, KeyError, zipfile.BadZipFile, etree.Error) as exc:
        errors.append(f"cannot inspect DOCX XML: {exc}")
        omath_nodes = []
    return {
        "page_id": run["page_id"],
        "docx": str(docx_path),
        "declared_sha256": declared_sha256,
        "actual_sha256": actual_sha256,
        "manifest_entries": entries,
        "manifest_entries_count": len(entries),
        "manifest_paths_count": len(paths),
        "actual_omath_count": len(omath_nodes),
        "ok": not errors,
        "errors": errors,
    }


def _source_crop(page, formula, crop_dir):
    image_path = Path(page.get("image_path") or "")
    if not image_path.is_file():
        return None
    bbox = formula["bbox"]
    with Image.open(image_path) as image:
        image = image.convert("RGB")
        pad = 55
        clip = (
            max(0, int(bbox[0]) - pad),
            max(0, int(bbox[1]) - pad),
            min(image.width, int(bbox[2]) + pad),
            min(image.height, int(bbox[3]) + pad),
        )
        crop = image.crop(clip)
        draw = ImageDraw.Draw(crop)
        left = max(0, int(bbox[0]) - clip[0])
        top = max(0, int(bbox[1]) - clip[1])
        right = min(crop.width - 1, int(bbox[2]) - clip[0])
        bottom = min(crop.height - 1, int(bbox[3]) - clip[1])
        draw.rectangle((left, top, right, bottom), outline="#777777", width=1)
        destination = crop_dir / f"{formula['formula_id']}-source.png"
        crop.save(destination)
        return str(destination)


def _prediction_payload(prediction, iou, containment, docx_evidence):
    if prediction is None:
        return None
    manifest = docx_evidence["manifest_entries"].get(prediction["id"]) or {}
    return {
        **prediction,
        "iou": iou,
        "containment": containment,
        "docx_formula_id": prediction["id"],
        "docx_manifest_kind": manifest.get("kind"),
        "docx_paths": manifest.get("paths") or [],
        "docx_text": manifest.get("text"),
    }


def conservative_latex_diagnostics(source_latex, prediction_latex):
    """Expose structural omissions without claiming mathematical correctness."""
    source = str(source_latex or "")
    predicted = str(prediction_latex or "")
    signals = []
    for name, token in (
        ("mathbb", r"\mathbb"),
        ("mathbf", r"\mathbf"),
        ("mathcal", r"\mathcal"),
        ("mathrm", r"\mathrm"),
        ("operatorname", r"\operatorname"),
        ("frac", r"\frac"),
        ("sum", r"\sum"),
        ("prod", r"\prod"),
        ("int", r"\int"),
        ("hat", r"\hat"),
        ("widetilde", r"\widetilde"),
        ("overline", r"\overline"),
        ("overset", r"\overset"),
        ("substack", r"\substack"),
        ("begin", r"\begin"),
    ):
        if token in source and token not in predicted:
            signals.append(f"source_uses_{name}_prediction_omits_it")
    if "\\to" in predicted and "\\to" not in source:
        signals.append("prediction_uses_to_source_does_not")
    if "\\rightarrow" in predicted and "\\rightarrow" not in source:
        signals.append("prediction_uses_rightarrow_source_does_not")
    if (
        "\\begin{equation}" in source
        and "\\label" in source
        and "\\label" not in predicted
    ):
        signals.append("source_equation_numbering_not_retained_in_prediction")
    return signals


def audit(manifest, run_root, crop_dir=None, source_manifest=None):
    evaluator = _load_evaluator()
    pages = [_page_payload(page) for page in manifest.get("pages", [])]
    formulas = _merge_source_provenance(
        manifest.get("formulas", []),
        source_manifest,
    )
    if not pages or not formulas:
        raise ValueError("IBEM manifest requires nonempty pages and formulas")
    page_by_id = {page["page_id"]: page for page in pages}
    if len(page_by_id) != len(pages):
        raise ValueError("duplicate IBEM page_id")
    formula_ids = [formula.get("formula_id") for formula in formulas]
    if any(not value for value in formula_ids):
        raise ValueError("every IBEM formula requires formula_id")
    if len(set(formula_ids)) != len(formula_ids):
        raise ValueError("duplicate IBEM formula_id")
    for formula in formulas:
        if formula.get("page_id") not in page_by_id:
            raise ValueError(
                f"{formula['formula_id']}: unknown page_id "
                f"{formula.get('page_id')!r}"
            )
        if not _is_sha256(formula.get("source_sha256")):
            raise ValueError(
                f"{formula['formula_id']}: source SHA-256 is missing or invalid"
            )

    run_root = Path(run_root)
    runs = {page["page_id"]: _load_run(page, run_root) for page in pages}
    docx_evidence = {
        page_id: _audit_docx(run) for page_id, run in runs.items()
    }
    all_predictions = [
        prediction
        for run in runs.values()
        for prediction in run["predictions"]
    ]
    prediction_ids = [prediction["id"] for prediction in all_predictions]
    if len(set(prediction_ids)) != len(prediction_ids):
        raise ValueError("duplicate saved prediction ID across IBEM pages")

    rows = []
    for formula in formulas:
        page = page_by_id[formula["page_id"]]
        page_predictions = [
            prediction
            for prediction in all_predictions
            if prediction["page_id"] == formula["page_id"]
        ]
        best_iou = max(
            page_predictions,
            key=lambda prediction: evaluator.iou(
                formula["bbox"], prediction["bbox"]
            ),
            default=None,
        )
        best_iou_score = (
            evaluator.iou(formula["bbox"], best_iou["bbox"])
            if best_iou else 0.0
        )
        best_contain = max(
            page_predictions,
            key=lambda prediction: evaluator.containment(
                formula["bbox"], prediction["bbox"]
            ),
            default=None,
        )
        best_contain_score = (
            evaluator.containment(formula["bbox"], best_contain["bbox"])
            if best_contain else 0.0
        )
        rows.append({
            "formula_id": formula["formula_id"],
            "page_id": formula["page_id"],
            "page": page["page"],
            "bbox": formula["bbox"],
            "prediction": best_iou,
            "best_iou": best_iou_score,
            "best_containment_prediction": best_contain,
            "containment": best_contain_score,
        })
    matches, matched_prediction_ids = evaluator.strict_matches(
        rows, all_predictions
    )
    strict_by_formula = {
        row["formula_id"]: matched for row, matched in matches
    }

    if crop_dir is not None:
        crop_dir = Path(crop_dir)
        crop_dir.mkdir(parents=True, exist_ok=True)
    review_rows = []
    first_pass_rows = []
    second_pass_rows = []
    for index, formula in enumerate(formulas, 1):
        page = page_by_id[formula["page_id"]]
        docx = docx_evidence[formula["page_id"]]
        source_crop = (
            _source_crop(page, formula, crop_dir)
            if crop_dir is not None else None
        )
        strict_match = strict_by_formula[formula["formula_id"]]
        best_iou = next(
            row["prediction"] for row in rows
            if row["formula_id"] == formula["formula_id"]
        )
        best_iou_score = next(
            row["best_iou"] for row in rows
            if row["formula_id"] == formula["formula_id"]
        )
        best_contain = next(
            row["best_containment_prediction"] for row in rows
            if row["formula_id"] == formula["formula_id"]
        )
        best_contain_score = next(
            row["containment"] for row in rows
            if row["formula_id"] == formula["formula_id"]
        )
        strict_payload = _prediction_payload(
            strict_match[0] if strict_match else None,
            strict_match[1] if strict_match else None,
            0.0,
            docx,
        )
        if strict_payload is not None:
            strict_payload["containment"] = evaluator.containment(
                formula["bbox"], strict_payload["bbox"]
            )
            strict_payload["conservative_latex_diagnostics"] = (
                conservative_latex_diagnostics(
                    formula.get("latex"),
                    strict_match[0].get("latex"),
                )
            )
        best_iou_payload = _prediction_payload(
            best_iou, best_iou_score, 0.0, docx
        )
        if best_iou_payload is not None:
            best_iou_payload["conservative_latex_diagnostics"] = (
                conservative_latex_diagnostics(
                    formula.get("latex"),
                    best_iou.get("latex"),
                )
            )
        row = {
            "review_id": f"IBEM-OUTPUT-REVIEW-{index:04d}",
            "formula_id": formula["formula_id"],
            "document_id": formula.get("document_id"),
            "source_group": formula.get("source_group"),
            "source_sha256": formula.get("source_sha256"),
            "page_id": formula["page_id"],
            "page": page["page"],
            "bbox": formula["bbox"],
            "fragment_bboxes": formula.get("fragment_bboxes") or [],
            "inline": bool(formula.get("inline")),
            "multi_line": (
                formula.get("official_split") not in (None, "single")
                or len(formula.get("fragment_bboxes") or []) > 1
            ),
            "source_latex": formula.get("latex"),
            "source_crop": source_crop,
            "strict_prediction": strict_payload,
            "best_iou_prediction": best_iou_payload,
            "best_containment_prediction": _prediction_payload(
                best_contain,
                evaluator.iou(formula["bbox"], best_contain["bbox"])
                if best_contain else 0.0,
                best_contain_score,
                docx,
            ),
            "docx": {
                "path": docx.get("docx"),
                "sha256": docx.get("actual_sha256"),
                "ok": docx.get("ok"),
                "errors": docx.get("errors") or [],
            },
            "official_bbox_visual_audit": False,
            "verdict": "formula",
            "recognition_correct": None,
            "export_editable": None,
            "export_correct": None,
            "reviewed": False,
            "review_basis": "",
            "first_pass_locked_at": None,
            "source_reading_complete": False,
            "second_pass_model_candidates_shown": False,
        }
        review_rows.append(row)
        first = {field: row.get(field) for field in SOURCE_FIELDS}
        first.update({
            "boundary_decision": None,
            "reviewer": None,
            "locked_at": None,
            "review_basis": "",
            "reviewed": False,
        })
        second = {field: row.get(field) for field in MODEL_FIELDS}
        second.update({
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
        first_pass_rows.append(first)
        second_pass_rows.append(second)

    strict_count = sum(
        row["strict_prediction"] is not None for row in review_rows
    )
    by_kind = {}
    for kind, inline in (("inline", True), ("display", False)):
        subset = [row for row in review_rows if row["inline"] == inline]
        hits = sum(row["strict_prediction"] is not None for row in subset)
        by_kind[kind] = {
            "references": len(subset),
            "strict_matched": hits,
            "missing": len(subset) - hits,
        }
    docx_errors = [
        f"{page_id}: {error}"
        for page_id, evidence in docx_evidence.items()
        for error in evidence["errors"]
    ]
    payload = {
        "schema_version": 1,
        "dataset": "IBEM official test subset",
        "source_record": manifest.get("source_record"),
        "doi": manifest.get("doi"),
        "license": manifest.get("license"),
        "prediction_blind_subset": True,
        "model_candidate_used_as_truth": False,
        "external_source_truth_only": True,
        "pages": len(pages),
        "references": len(formulas),
        "predictions": len(all_predictions),
        "strict_matched": strict_count,
        "strict_matched_prediction_count": len(matched_prediction_ids),
        "by_kind": by_kind,
        "docx_pages": len(docx_evidence),
        "docx_ok_pages": sum(
            evidence["ok"] for evidence in docx_evidence.values()
        ),
        "native_omml_objects": sum(
            evidence["actual_omath_count"]
            for evidence in docx_evidence.values()
        ),
        "manifest_paths": sum(
            evidence["manifest_paths_count"]
            for evidence in docx_evidence.values()
        ),
        "docx_errors": docx_errors,
        "conservative_latex_signal_rows": sum(
            bool(
                (row["strict_prediction"] or {}).get(
                    "conservative_latex_diagnostics"
                )
                or (row["best_iou_prediction"] or {}).get(
                    "conservative_latex_diagnostics"
                )
            )
            for row in review_rows
        ),
        "conservative_latex_signal_counts": dict(sorted(Counter(
            signal
            for row in review_rows
            for payload in (
                row["strict_prediction"],
                row["best_iou_prediction"],
            )
            if payload is not None
            for signal in payload.get("conservative_latex_diagnostics", [])
        ).items())),
        "official_bbox_visual_audit": False,
        "current_output_human_reviewed": 0,
        "current_output_machine_hints_only": True,
        "recognition_correct": None,
        "export_editable": None,
        "export_correct": None,
        "release_metric_ready": False,
        "release_qualified": False,
        "reason": (
            "The official IBEM truth and saved converter outputs are pinned, "
            "but no current-output recognition or Word export verdicts have "
            "been independently adjudicated."
        ),
        "rows": review_rows,
    }
    first_pass = {
        "schema_version": 1,
        "pass": "blind_first",
        "candidate_blind": True,
        "prediction_candidates_used": False,
        "model_latex_included": False,
        "model_status_included": False,
        "source_text_included": True,
        "source_text_kind": "official_human_annotation",
        "second_pass_locked_until_first_pass_recorded": True,
        "row_count": len(first_pass_rows),
        "rows": first_pass_rows,
    }
    second_pass = {
        "schema_version": 1,
        "pass": "model_second",
        "first_pass_locked": False,
        "row_count": len(second_pass_rows),
        "rows": second_pass_rows,
    }
    return payload, first_pass, second_pass, docx_evidence


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--run-root", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--first-pass", required=True, type=Path)
    parser.add_argument("--second-pass", required=True, type=Path)
    parser.add_argument("--summary", required=True, type=Path)
    parser.add_argument("--crop-dir", type=Path)
    parser.add_argument(
        "--source-manifest",
        type=Path,
        help=(
            "separate official annotation manifest used to validate and "
            "populate source SHA-256 provenance"
        ),
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    source_manifest = (
        json.loads(args.source_manifest.read_text(encoding="utf-8-sig"))
        if args.source_manifest else None
    )
    payload, first_pass, second_pass, docx = audit(
        manifest,
        args.run_root,
        args.crop_dir,
        source_manifest=source_manifest,
    )
    for path, value in (
        (args.output, payload),
        (args.first_pass, first_pass),
        (args.second_pass, second_pass),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    summary = {
        key: payload[key]
        for key in (
            "pages",
            "references",
            "predictions",
            "strict_matched",
            "strict_matched_prediction_count",
            "by_kind",
            "docx_pages",
            "docx_ok_pages",
            "native_omml_objects",
            "manifest_paths",
            "docx_errors",
            "conservative_latex_signal_rows",
            "conservative_latex_signal_counts",
            "official_bbox_visual_audit",
            "current_output_human_reviewed",
            "release_metric_ready",
            "release_qualified",
        )
    }
    summary["docx"] = {
        page_id: {
            "docx": evidence["docx"],
            "actual_sha256": evidence.get("actual_sha256"),
            "manifest_entries": evidence["manifest_entries_count"],
            "manifest_paths": evidence["manifest_paths_count"],
            "actual_omath_count": evidence["actual_omath_count"],
            "ok": evidence["ok"],
            "errors": evidence["errors"],
        }
        for page_id, evidence in docx.items()
    }
    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
