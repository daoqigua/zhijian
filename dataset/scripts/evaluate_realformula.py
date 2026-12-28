#!/usr/bin/env python3
"""Evaluate the current formula recognizer on MathNet realFormula.

The Zenodo record identifies these 121 expressions as manually annotated.
The archive contains formula crops and tokenized LaTeX, but no source PDF
page, page number, or bounding box.  This evaluator therefore covers formula
recognition only.  It cannot support detection Recall, page-level missed
formula coverage, or a claim that the seven local PDFs now have truth.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys_path_inserted = False
try:
    from semantic.quality import formula_comparison_key
except ImportError:
    import sys

    sys.path.insert(0, str(ROOT))
    from semantic.quality import formula_comparison_key

RECORD_URL = "https://zenodo.org/records/11296815"
DOI = "10.5281/zenodo.11296815"
LICENSE = "CC-BY-4.0"
ARCHIVE_MD5 = "67a54c3708d3e9fa324819a9325731d3"
ARCHIVE_SHA256 = "2ea6d4b1bac80eceda734989d2cd03c9619d9ffdb5d036c6d9b89d8a4c07b7bd"


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def md5(path):
    digest = hashlib.md5()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def archive_rows(archive):
    """Validate the pinned archive and return rows plus member checksums."""
    archive = Path(archive)
    if md5(archive) != ARCHIVE_MD5:
        raise ValueError("realFormula archive MD5 does not match Zenodo")
    if sha256(archive) != ARCHIVE_SHA256:
        raise ValueError("realFormula archive SHA-256 differs from the pinned value")
    with zipfile.ZipFile(archive) as handle:
        bad = handle.testzip()
        if bad:
            raise ValueError(f"corrupt realFormula archive member: {bad}")
        names = set(handle.namelist())
        prefix = "realFormula-public/"
        csv_name = prefix + "test-corrected_normalized.csv"
        if csv_name not in names:
            raise ValueError("realFormula CSV is missing")
        text = handle.read(csv_name).decode("utf-8-sig")
        # The official CSV header is literally "f o r m u l a,image".  Treat
        # that documented spaced header as the formula column without silently
        # accepting arbitrary other schemas.
        lines = text.splitlines()
        if not lines or lines[0].replace(" ", "").strip().lower() != "formula,image":
            raise ValueError("unexpected realFormula CSV header")
        rows = list(csv.DictReader(lines[1:], fieldnames=["formula", "image"]))
        result = []
        for row in rows:
            image_name = str(row.get("image") or "").strip()
            formula = str(row.get("formula") or "").strip()
            member_name = prefix + "img-corrected/" + image_name
            if not formula:
                raise ValueError(f"empty realFormula LaTeX for {image_name!r}")
            if not image_name or member_name not in names:
                raise ValueError(f"missing realFormula crop: {image_name!r}")
            result.append({
                "formula": formula,
                "image": image_name,
                "image_sha256": hashlib.sha256(handle.read(member_name)).hexdigest(),
            })
        png_members = {
            name for name in names
            if name.startswith(prefix + "img-corrected/") and name.endswith(".png")
        }
        if len(result) != len(png_members):
            raise ValueError(
                f"realFormula row/crop count differs: {len(result)} != {len(png_members)}"
            )
        if len({row['image'] for row in result}) != len(result):
            raise ValueError("duplicate realFormula crop name")
    return result


def extract_archive(archive, output):
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise ValueError(f"refusing to overwrite nonempty extraction directory: {output}")
    output.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as handle:
        for member in handle.infolist():
            target = (output / member.filename).resolve()
            if output.resolve() not in target.parents and target != output.resolve():
                raise ValueError(f"unsafe archive member: {member.filename}")
        handle.extractall(output)
    return output / "realFormula-public"


def run_worker(items, work, formula_python, device, batch_size):
    request = Path(work) / "request.json"
    request.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    result_path = Path(work) / "secondary-results.json"
    error_path = Path(work) / "secondary-errors.json"
    timing_path = Path(work) / "secondary-timing.json"
    for path in (result_path, error_path, timing_path):
        path.unlink(missing_ok=True)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["ZHIJIAN_FORMULA_DEVICE"] = device
    env["ZHIJIAN_FORMULA_BATCH_SIZE"] = str(batch_size)
    command = [
        str(formula_python),
        str(ROOT / "scripts" / "formula_worker.py"),
        str(request),
    ]
    started = time.perf_counter()
    process = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
    )
    elapsed = time.perf_counter() - started
    if process.returncode:
        raise RuntimeError(
            f"formula worker failed (exit {process.returncode}):\n"
            f"stdout:\n{process.stdout[-4000:]}\nstderr:\n{process.stderr[-4000:]}"
        )
    if not result_path.is_file():
        raise RuntimeError("formula worker did not write results")
    predictions = json.loads(result_path.read_text(encoding="utf-8"))
    errors = json.loads(error_path.read_text(encoding="utf-8")) if error_path.is_file() else {}
    timing = json.loads(timing_path.read_text(encoding="utf-8")) if timing_path.is_file() else {}
    timing["wall_seconds"] = elapsed
    timing["returncode"] = process.returncode
    timing["stderr_tail"] = process.stderr[-4000:]
    timing["stdout_tail"] = process.stdout[-4000:]
    return predictions, errors, timing


def evaluate(rows, predictions, errors):
    records = []
    strict = 0
    loose = 0
    for index, row in enumerate(rows, 1):
        formula_id = f"REALFORMULA-{index:03d}"
        prediction = predictions.get(formula_id)
        error = errors.get(formula_id)
        exact = bool(prediction and prediction == row["formula"])
        normalized = bool(
            prediction
            and formula_comparison_key(prediction)
            == formula_comparison_key(row["formula"])
        )
        strict += exact
        loose += normalized
        records.append({
            "formula_id": formula_id,
            "image": row["image"],
            "image_sha256": row["image_sha256"],
            "source_latex": row["formula"],
            "predicted_latex": prediction,
            "worker_error": error,
            "exact_string_match": exact,
            "normalized_string_match": normalized,
            "human_recognition_verdict": None,
            "review_status": "unresolved",
        })
    return {
        "schema_version": 1,
        "source": {
            "document_id": "REALFORMULA_2024",
            "record_url": RECORD_URL,
            "doi": DOI,
            "license": LICENSE,
            "archive_md5": ARCHIVE_MD5,
            "archive_sha256": ARCHIVE_SHA256,
            "human_annotation": True,
            "source_type": "external_public_human_annotations",
            "scope": "formula_recognition_only",
            "full_page_binding": False,
            "bbox_available": False,
            "detection_truth": False,
            "missed_formula_coverage": False,
            "model_candidate_used_as_truth": False,
            "used_for_tuning": False,
        },
        "summary": {
            "references": len(records),
            "predictions_returned": sum(r["predicted_latex"] is not None for r in records),
            "worker_errors": sum(r["worker_error"] is not None for r in records),
            "exact_string_matches": strict,
            "presentation_normalized_matches": loose,
            "human_reviewed_recognition_verdicts": 0,
            "recognition_accuracy": None,
            "unresolved": len(records),
            "detection_precision": None,
            "detection_recall": None,
            "detection_f1": None,
            "release_ready": False,
            "note": (
                "String agreement is diagnostic only. Current-output recognition "
                "correctness remains unresolved until independent human adjudication. "
                "Presentation normalization follows semantic.quality."
                "formula_comparison_key and does not simplify algebraic meaning."
            ),
        },
        "records": records,
    }


def build_blind_review_files(report, output):
    """Create separate first- and second-pass files for human adjudication."""
    first = {
        "schema_version": 1,
        "source": report["source"],
        "instructions": (
            "Open each formula image. Record whether the printed formula visibly "
            "matches the source LaTeX and whether it is legible. Do not inspect "
            "the current-model output before locking this file."
        ),
        "records": [
            {
                "review_id": f"REALFORMULA-REVIEW-{index:03d}",
                "formula_id": row["formula_id"],
                "image": row["image"],
                "image_sha256": row["image_sha256"],
                "source_latex": row["source_latex"],
                "source_matches_image": None,
                "image_legible": None,
                "reviewer": None,
                "locked_at": None,
                "review_basis": None,
                "review_status": "unresolved",
                "first_pass_blind": True,
                "model_information_shown": False,
            }
            for index, row in enumerate(report["records"], 1)
        ],
    }
    second = {
        "schema_version": 1,
        "source": report["source"],
        "instructions": (
            "Use only after the first-pass file is locked. Compare the current "
            "model output with the printed image and source LaTeX. Mark the "
            "output correct only when the mathematical content agrees."
        ),
        "records": [
            {
                "review_id": f"REALFORMULA-REVIEW-{index:03d}",
                "formula_id": row["formula_id"],
                "image": row["image"],
                "source_latex": row["source_latex"],
                "predicted_latex": row["predicted_latex"],
                "worker_error": row["worker_error"],
                "recognition_correct": None,
                "equivalent": None,
                "reviewer": None,
                "locked_at": None,
                "review_basis": None,
                "review_status": "unresolved",
            }
            for index, row in enumerate(report["records"], 1)
        ],
    }
    first_path = output.parent / "current-output-blind-pass-121.json"
    second_path = output.parent / "current-output-second-pass-121.json"
    first_path.write_text(
        json.dumps(first, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    second_path.write_text(
        json.dumps(second, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return first_path, second_path


def report_path(path):
    """Return a stable relative path when possible, otherwise an absolute path."""
    path = Path(path).resolve()
    try:
        return str(path.relative_to(ROOT.resolve()))
    except ValueError:
        return str(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--extracted", type=Path)
    parser.add_argument("--formula-python", type=Path, default=Path(".venv-gpu-formula/Scripts/python.exe"))
    parser.add_argument("--device", choices=("cpu", "gpu", "auto"), default="gpu")
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()

    rows = archive_rows(args.archive)
    root = extract_archive(args.archive, args.extracted or (args.output.parent / "extracted"))
    items = [
        {
            "id": f"REALFORMULA-{index:03d}",
            "crop": str((root / "img-corrected" / row["image"]).resolve()),
        }
        for index, row in enumerate(rows, 1)
    ]
    work = args.output.parent / "worker"
    work.mkdir(parents=True, exist_ok=True)
    predictions, errors, timing = run_worker(
        items,
        work,
        args.formula_python.resolve(),
        args.device,
        args.batch_size,
    )
    report = evaluate(rows, predictions, errors)
    report["worker_timing"] = timing
    first_path, second_path = build_blind_review_files(report, args.output)
    report["review_files"] = {
        "blind_first_pass": report_path(first_path),
        "second_pass": report_path(second_path),
        "first_pass_completed": 0,
        "second_pass_completed": 0,
    }
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False, indent=2))
    return 0 if report["summary"]["predictions_returned"] == len(rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
