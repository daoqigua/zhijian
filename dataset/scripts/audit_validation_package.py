#!/usr/bin/env python3
"""Audit the independent-review package without upgrading it to human truth.

This check verifies that blind page images and residual-candidate review
sheets are deterministic and complete relative to the material that exists.
It deliberately cannot prove that a user reviewed every formula on a page or
that the converter found every formula.
"""
from __future__ import annotations

import argparse
from collections import Counter
import datetime as dt
import hashlib
import json
from pathlib import Path
import struct


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MODEL_FIELD_NAMES = {
    "bbox",
    "confidence",
    "formula_id",
    "iou",
    "latex",
    "model_confidence",
    "model_latex",
    "model_status",
    "prediction",
    "prediction_id",
    "recognition_status",
    "status",
}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def png_dimensions(path):
    path = Path(path)
    if not path.is_file():
        raise ValueError(f"missing PNG: {path}")
    with path.open("rb") as stream:
        if stream.read(8) != PNG_SIGNATURE:
            raise ValueError(f"not a PNG: {path}")
        length = stream.read(4)
        if len(length) != 4:
            raise ValueError(f"truncated PNG: {path}")
        chunk_length = struct.unpack(">I", length)[0]
        if stream.read(4) != b"IHDR" or chunk_length != 13:
            raise ValueError(f"PNG IHDR is missing: {path}")
        payload = stream.read(13)
        if len(payload) != 13:
            raise ValueError(f"truncated PNG IHDR: {path}")
        width, height = struct.unpack(">II", payload[:8])
    if width <= 0 or height <= 0:
        raise ValueError(f"invalid PNG dimensions: {path}")
    return width, height


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _review_state(row, complete_field):
    if row.get(complete_field) is not True:
        return False
    reviewer = row.get("reviewer")
    basis = row.get("review_basis") or row.get("adjudication_basis")
    return (
        isinstance(reviewer, str)
        and bool(reviewer.strip())
        and _timestamp(row.get("locked_at"))
        and isinstance(basis, str)
        and bool(basis.strip())
    )


def _is_sha256(value):
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _forbidden_keys(value, forbidden=MODEL_FIELD_NAMES):
    found = set()
    if isinstance(value, dict):
        for key, child in value.items():
            normalized = str(key).lower()
            if normalized in forbidden:
                found.add(normalized)
            found.update(_forbidden_keys(child, forbidden))
    elif isinstance(value, list):
        for child in value:
            found.update(_forbidden_keys(child, forbidden))
    return found


def _residual_ids(judge_payload):
    ids = []
    for source, rows in judge_payload.items():
        if not isinstance(rows, list):
            raise ValueError(f"{source}: judge rows must be a list")
        for row in rows:
            formula_id = row.get("formula_id")
            if not formula_id:
                raise ValueError(f"{source}: candidate formula_id is missing")
            if row.get("status") != "match":
                ids.append(formula_id)
    return ids


def audit_page_package(blind_root, workbook_path):
    errors = []
    blind_root = Path(blind_root)
    page_index_path = blind_root / "page-index.json"
    page_index = load_json(page_index_path)
    workbook = load_json(workbook_path)
    if not isinstance(page_index, list):
        return {
            "page_count": 0,
            "errors": ["page-index.json must be a list"],
        }

    referenced_images = []
    page_keys = []
    for position, row in enumerate(page_index, start=1):
        document_id = row.get("document_id")
        page = row.get("page")
        page_keys.append((document_id, page))
        image_value = row.get("image")
        if not image_value:
            errors.append(f"page index row {position}: image is missing")
            continue
        image_path = blind_root / image_value
        referenced_images.append(image_path.resolve())
        try:
            png_dimensions(image_path)
        except ValueError as exc:
            errors.append(str(exc))
        forbidden = _forbidden_keys(row)
        if forbidden:
            errors.append(
                f"{document_id} page {page}: first pass exposes model fields "
                f"{sorted(forbidden)}"
            )
        if row.get("reviewed") is not False:
            errors.append(f"{document_id} page {page}: unreviewed page marked reviewed")

    if len(page_index) != 201:
        errors.append(f"blind page index has {len(page_index)} rows; expected 201")
    if len(set(page_keys)) != len(page_keys):
        errors.append("blind page index has duplicate document/page keys")
    if len(set(referenced_images)) != len(referenced_images):
        errors.append("blind page index references a page image more than once")

    actual_images = {
        path.resolve() for path in (blind_root / "pages").rglob("*.png")
        if path.is_file()
    }
    missing_images = sorted(str(path) for path in set(referenced_images) - actual_images)
    unreferenced_images = sorted(str(path) for path in actual_images - set(referenced_images))
    if missing_images:
        errors.append(f"referenced page images are missing: {missing_images}")
    if unreferenced_images:
        errors.append(f"unreferenced page images exist: {unreferenced_images}")
    if len(actual_images) != 201:
        errors.append(f"blind page directory has {len(actual_images)} PNGs; expected 201")

    records = workbook.get("records", [])
    if workbook.get("record_count") != len(records):
        errors.append("page workbook record_count differs from records")
    if len(records) != 201:
        errors.append(f"page workbook has {len(records)} records; expected 201")
    if workbook.get("first_pass_model_information_included") is not False:
        errors.append("page workbook does not declare first_pass_model_information_included=false")
    workbook_keys = Counter((row.get("document_id"), row.get("page")) for row in records)
    if set(workbook_keys) != set(page_keys) or any(count != 1 for count in workbook_keys.values()):
        errors.append("page workbook keys do not map one-to-one to page-index.json")
    for record in records:
        review_id = record.get("review_id")
        if record.get("first_pass_blind") is not True:
            errors.append(f"{review_id}: first_pass_blind must be true")
        if record.get("model_information_shown") is not False:
            errors.append(f"{review_id}: model_information_shown must be false")
        forbidden = _forbidden_keys(record)
        if forbidden:
            errors.append(
                f"{review_id}: first pass workbook exposes model fields "
                f"{sorted(forbidden)}"
            )
        if record.get("completed") is True and not _review_state(record, "completed"):
            errors.append(
                f"{review_id}: completed page lacks reviewer, timezone-aware "
                "lock timestamp, or review basis"
            )
    completed = sum(
        _review_state(record, "completed")
        and record.get("page_fully_swept") is True
        for record in records
    )
    return {
        "page_index_count": len(page_index),
        "unique_page_key_count": len(set(page_keys)),
        "page_image_count": len(actual_images),
        "workbook_record_count": len(records),
        "completed_page_sweep_count": completed,
        "all_pages_have_unique_image": not missing_images and not unreferenced_images,
        "first_pass_model_fields_absent": not any(
            _forbidden_keys(row) for row in [*page_index, *records]
        ),
        "errors": errors,
    }


def _audit_first_pass_queue(name, path, forbidden, required_flags):
    errors = []
    payload = load_json(path)
    rows = payload.get("rows", [])
    material_field = (
        "blind_crop" if name == "local_holdout_strict" else "source_crop"
    )
    if payload.get("row_count") != len(rows):
        errors.append(f"{name}: row_count differs from rows")
    for field, expected in required_flags.items():
        if payload.get(field) is not expected:
            errors.append(f"{name}: {field} must be {str(expected).lower()}")
    exposed = set()
    material_hashes = []
    readable_materials = 0
    valid_source_hashes = 0
    for row in rows:
        review_id = row.get("review_id")
        exposed.update(_forbidden_keys(row, forbidden))
        if _is_sha256(row.get("source_sha256")):
            valid_source_hashes += 1
        else:
            errors.append(
                f"{name} {review_id}: source_sha256 is missing or invalid"
            )
        if not isinstance(row.get("reviewed"), bool):
            errors.append(f"{name}: reviewed must be boolean")
        if row.get("reviewed") is True and not _review_state(row, "reviewed"):
            errors.append(
                f"{name}: reviewed row lacks reviewer, timezone-aware lock "
                "timestamp, or review basis"
            )
        material_value = row.get(material_field)
        material_path = Path(material_value) if material_value else None
        if material_path is None or not material_path.is_file():
            errors.append(
                f"{name} {review_id}: {material_field} file is missing"
            )
            continue
        try:
            png_dimensions(material_path)
        except ValueError:
            errors.append(
                f"{name} {review_id}: {material_field} is not a readable PNG"
            )
            continue
        readable_materials += 1
        material_hashes.append(hashlib.sha256(
            material_path.read_bytes()
        ).hexdigest())
    if exposed:
        errors.append(f"{name}: first pass exposes model fields {sorted(exposed)}")
    duplicate_material_hashes = sum(
        count - 1
        for count in Counter(material_hashes).values()
        if count > 1
    )
    if duplicate_material_hashes:
        errors.append(
            f"{name}: {duplicate_material_hashes} duplicate review crop(s)"
        )
    return {
        "queue": name,
        "row_count": len(rows),
        "reviewed_count": sum(_review_state(row, "reviewed") for row in rows),
        "model_fields_absent": not exposed,
        "crop_reference_count": sum(
            bool(row.get(material_field)) for row in rows
        ),
        "crop_file_count": readable_materials,
        "unique_crop_sha256_count": len(set(material_hashes)),
        "valid_source_sha256_count": valid_source_hashes,
        "crops_present": (
            readable_materials == len(rows)
            and duplicate_material_hashes == 0
        ),
        "errors": errors,
    }


def audit_residual_sheets(partition, judge_path, sheet_index_path, sheet_root):
    errors = []
    residual = _residual_ids(load_json(judge_path))
    index = load_json(sheet_index_path)
    if not isinstance(index, list):
        return {
            "partition": partition,
            "residual_count": len(residual),
            "indexed_count": 0,
            "sheet_count": 0,
            "errors": [f"{partition}: sheet index must be a list"],
        }
    indexed = []
    referenced_sheets = []
    for entry in index:
        sheet = entry.get("sheet")
        ids = entry.get("ids", [])
        if not sheet:
            errors.append(f"{partition}: sheet name is missing")
            continue
        referenced_sheets.append((Path(sheet_root) / sheet).resolve())
        if not Path(sheet_root, sheet).is_file():
            errors.append(f"{partition}: missing review sheet {sheet}")
        if not isinstance(ids, list) or not ids:
            errors.append(f"{partition} {sheet}: ids must be nonempty")
            continue
        indexed.extend(ids)
    residual_set, indexed_set = set(residual), set(indexed)
    if len(residual_set) != len(residual):
        errors.append(f"{partition}: duplicate residual candidate IDs")
    if len(indexed_set) != len(indexed):
        errors.append(f"{partition}: duplicate indexed candidate IDs")
    if residual_set != indexed_set:
        errors.append(
            f"{partition}: residual/indexed sets differ "
            f"(missing={sorted(residual_set - indexed_set)}, "
            f"extra={sorted(indexed_set - residual_set)})"
        )
    actual_sheets = {
        path.resolve() for path in Path(sheet_root).glob("*.png") if path.is_file()
    }
    if set(referenced_sheets) != actual_sheets:
        errors.append(f"{partition}: review sheet PNG set differs from its index")
    return {
        "partition": partition,
        "sheet_count": len(index),
        "sheet_png_count": len(actual_sheets),
        "residual_count": len(residual),
        "indexed_count": len(indexed),
        "ids_map_one_to_one": residual_set == indexed_set and len(indexed) == len(indexed_set),
        "errors": errors,
    }


def build_report(args):
    page_audit = audit_page_package(args.blind_root, args.page_workbook)
    strict_holdout = _audit_first_pass_queue(
        "local_holdout_strict",
        args.holdout_first,
        {
            "bbox",
            "confidence",
            "formula_id",
            "inline",
            "iou",
            "latex",
            "model_confidence",
            "model_latex",
            "model_status",
            "prediction",
            "prediction_id",
            "recognition_status",
            "status",
        },
        {
            "candidate_blind": True,
            "model_latex_included": False,
            "model_status_included": False,
            "prediction_candidates_used": False,
            "source_text_included": False,
        },
    )
    ibem_first = _audit_first_pass_queue(
        "ibem_current_output",
        args.ibem_first,
        {
            "confidence",
            "iou",
            "model_confidence",
            "model_latex",
            "model_status",
            "prediction",
            "prediction_id",
            "recognition_status",
            "status",
        },
        {
            "candidate_blind": True,
            "model_latex_included": False,
            "model_status_included": False,
            "prediction_candidates_used": False,
            "source_text_included": True,
        },
    )
    residual = [
        audit_residual_sheets(
            "validation",
            args.validation_judge,
            args.validation_sheet_index,
            args.validation_sheet_root,
        ),
        audit_residual_sheets(
            "holdout",
            args.holdout_judge,
            args.holdout_sheet_index,
            args.holdout_sheet_root,
        ),
    ]
    errors = list(page_audit["errors"])
    errors.extend(strict_holdout["errors"])
    errors.extend(ibem_first["errors"])
    for row in residual:
        errors.extend(row["errors"])
    return {
        "schema_version": 1,
        "page_package": page_audit,
        "first_pass_packages": [strict_holdout, ibem_first],
        "residual_sheet_packages": residual,
        "residual_sheet_count": sum(row["sheet_count"] for row in residual),
        "residual_candidate_count": sum(row["residual_count"] for row in residual),
        "material_integrity_ready": not errors,
        "human_adjudicated": False,
        "missed_formula_coverage_proven": False,
        "release_metric_ready": False,
        "limitation": (
            "Residual sheets cover only model-detected candidates left after "
            "text-layer judging. They cannot establish recall for formulas the "
            "model never detected and do not replace a completed page sweep."
        ),
        "errors": errors,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blind-root", type=Path, required=True)
    parser.add_argument("--page-workbook", type=Path, required=True)
    parser.add_argument("--holdout-first", type=Path, required=True)
    parser.add_argument("--ibem-first", type=Path, required=True)
    parser.add_argument("--validation-judge", type=Path, required=True)
    parser.add_argument("--holdout-judge", type=Path, required=True)
    parser.add_argument("--validation-sheet-index", type=Path, required=True)
    parser.add_argument("--holdout-sheet-index", type=Path, required=True)
    parser.add_argument("--validation-sheet-root", type=Path, required=True)
    parser.add_argument("--holdout-sheet-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    report = build_report(args)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
