#!/usr/bin/env python3
"""Audit an unadjudicated formula-truth draft before any promotion.

The draft can contain legacy agent-reviewed content, metric-excluded fixtures,
and unreviewed model candidates.  This audit keeps those populations separate
and requires the candidate rows, blind material map, text-layer triage, and
residual review sheets to describe the same records.  Passing this audit does
not make model candidates human truth and never makes release metrics ready.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path

import fitz


ROOT = Path(__file__).resolve().parents[2]
SHA256 = re.compile(r"[0-9a-f]{64}")
VERDICT_FIELDS = (
    "recognition_correct",
    "export_editable",
    "export_correct",
)
JUDGE_STATUSES = {"match", "review", "no-text", "empty-latex"}


def load_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _public_path(path):
    path = Path(path)
    return path.parent.name + "/" + path.name if path.parent.name else path.name


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _all_verdicts_set(row):
    return all(isinstance(row.get(field), bool) for field in VERDICT_FIELDS)


def _all_verdicts_empty(row):
    return all(row.get(field) is None for field in VERDICT_FIELDS)


def _legacy_agent_reviewed(row):
    basis = " ".join(
        str(row.get(field) or "")
        for field in ("adjudicated_by", "reviewer", "review_basis")
    ).casefold()
    return (
        row.get("reviewed") is True
        and "agent" in basis
        and _all_verdicts_set(row)
    )


def _independent_human_reviewed(row):
    basis = row.get("review_basis") or row.get("adjudication_basis")
    reviewer = row.get("reviewer")
    agent_basis = " ".join(
        str(row.get(field) or "")
        for field in ("adjudicated_by", "reviewer", "review_basis")
    ).casefold()
    return (
        row.get("reviewed") is True
        and _all_verdicts_set(row)
        and isinstance(reviewer, str)
        and bool(reviewer.strip())
        and _timestamp(row.get("locked_at"))
        and isinstance(basis, str)
        and bool(basis.strip())
        and "agent" not in agent_basis
    )


def _model_candidate(row):
    return (
        row.get("reviewed") is False
        and row.get("detection_reviewed") is False
        and row.get("bbox_provenance") == "model_candidate_prefill"
        and _all_verdicts_empty(row)
        and not row.get("reviewer")
        and not row.get("locked_at")
        and not row.get("review_basis")
        and not row.get("adjudicated_by")
    )


def _classify(row):
    if row.get("metric_excluded") is True:
        return "metric_excluded"
    if _independent_human_reviewed(row):
        return "independent_human_reviewed"
    if _legacy_agent_reviewed(row):
        return "legacy_agent_reviewed"
    if _model_candidate(row):
        return "model_candidate"
    if row.get("reviewed") is True:
        return "unclassified_reviewed"
    return "unclassified_unreviewed"


def _registry_sources(registry):
    return {
        source.get("document_id"): source
        for source in registry.get("sources", [])
        if source.get("document_id")
    }


def _source_pages(root, sources, errors):
    page_sizes = {}
    verified_hashes = {}
    for document_id, source in sources.items():
        if (
            source.get("source_type") == "external_public_human_annotations"
            or not source.get("path", "").lower().endswith(".pdf")
        ):
            continue
        path = root / source["path"]
        if not path.is_file():
            errors.append(f"{document_id}: registered PDF is missing")
            continue
        digest = sha256(path)
        verified_hashes[document_id] = digest
        if digest != source.get("sha256"):
            errors.append(f"{document_id}: PDF SHA-256 differs from registry")
            continue
        try:
            with fitz.open(path) as document:
                page_sizes[document_id] = [
                    (page.rect.width, page.rect.height)
                    for page in document
                ]
        except Exception as exc:
            errors.append(f"{document_id}: cannot read PDF page boxes: {exc}")
    return page_sizes, verified_hashes


def _page_key_index(rows, label, errors):
    indexed = {}
    for row in rows:
        key = (row.get("document_id"), row.get("page"))
        if key in indexed:
            errors.append(f"{label}: duplicate document/page key {key}")
        indexed[key] = row
    return indexed


def _judge_rows(payloads):
    rows = []
    for payload in payloads:
        if isinstance(payload, list):
            rows.extend(payload)
            continue
        for value in payload.values():
            if not isinstance(value, list):
                raise ValueError("text-layer judge values must be lists")
            rows.extend(value)
    return rows


def _sheet_ids(index_payloads, errors):
    ids = []
    sheet_count = 0
    for label, payload in index_payloads:
        for item in payload:
            sheet_count += 1
            if not item.get("sheet"):
                errors.append(f"{label}: review sheet has no filename")
            sheet_ids = item.get("ids")
            if not isinstance(sheet_ids, list) or not sheet_ids:
                errors.append(f"{label}: review sheet requires ids")
                continue
            ids.extend(sheet_ids)
    duplicates = [
        formula_id
        for formula_id, count in Counter(ids).items()
        if count > 1
    ]
    if duplicates:
        errors.append(f"residual sheets contain duplicate IDs: {duplicates}")
    return ids, sheet_count


def _valid_bbox(row, page_size):
    box = row.get("bbox")
    if (
        not isinstance(box, list)
        or len(box) != 4
        or not all(
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            for value in box
        )
        or box[2] <= box[0]
        or box[3] <= box[1]
    ):
        return False
    if page_size is None:
        return True
    width, height = page_size
    tolerance = 1e-6
    return (
        box[0] >= -tolerance
        and box[1] >= -tolerance
        and box[2] <= width + tolerance
        and box[3] <= height + tolerance
    )


def _row_source_errors(row, sources, page_sizes):
    formula_id = row.get("formula_id")
    document_id = row.get("document_id")
    source = sources.get(document_id)
    errors = []
    if source is None:
        return [f"{formula_id}: unknown document_id {document_id!r}"]
    if row.get("source_group") != document_id:
        errors.append(f"{formula_id}: source_group differs from document_id")
    if row.get("split") != source.get("split"):
        errors.append(f"{formula_id}: split differs from source registry")
    if row.get("source_sha256") != source.get("sha256"):
        errors.append(f"{formula_id}: source SHA-256 differs from source registry")
    page = row.get("page")
    pages = page_sizes.get(document_id)
    if type(page) is not int or page < 0:
        errors.append(f"{formula_id}: page must be a nonnegative integer")
        page_size = None
    elif pages is not None and page >= len(pages):
        errors.append(f"{formula_id}: page is outside the registered PDF")
        page_size = None
    else:
        page_size = pages[page] if pages is not None else None
    if not _valid_bbox(row, page_size):
        errors.append(
            f"{formula_id}: bbox is invalid or outside its registered PDF page"
        )
    for field in VERDICT_FIELDS:
        if row.get(field) is not None and not isinstance(row.get(field), bool):
            errors.append(f"{formula_id}: {field} must be null or boolean")
    return errors


def audit(
    registry_path,
    truth_path,
    page_index_path,
    mapping_path,
    judge_paths,
    sheet_index_payloads,
    *,
    root=ROOT,
    public=False,
):
    root = Path(root)
    registry = load_json(registry_path)
    truth = load_json(truth_path)
    sources = _registry_sources(registry)
    errors = []
    page_sizes, _ = _source_pages(root, sources, errors)

    formulas = truth.get("formulas")
    if not isinstance(formulas, list) or not formulas:
        raise ValueError("truth draft requires a nonempty formulas list")
    by_id = {}
    class_counts = Counter()
    source_summaries = defaultdict(lambda: {
        "record_count": 0,
        "legacy_agent_reviewed_count": 0,
        "metric_excluded_count": 0,
        "model_candidate_count": 0,
        "independent_human_reviewed_count": 0,
        "unclassified_count": 0,
        "model_candidate_pages": set(),
        "sha256": None,
        "split": None,
    })
    for row in formulas:
        formula_id = row.get("formula_id")
        if not isinstance(formula_id, str) or not formula_id:
            errors.append(f"formula_id is missing: {formula_id!r}")
            continue
        if formula_id in by_id:
            errors.append(f"duplicate formula_id: {formula_id}")
        by_id[formula_id] = row
        errors.extend(_row_source_errors(row, sources, page_sizes))
        latex = row.get("latex")
        if isinstance(latex, str) and any(
            ord(character) < 32 or ord(character) == 127
            for character in latex
        ):
            errors.append(
                f"{formula_id}: latex contains control characters; restore "
                "the leading backslash before TeX commands"
            )
        classification = _classify(row)
        class_counts[classification] += 1
        source_id = row.get("document_id")
        summary = source_summaries[source_id]
        summary["record_count"] += 1
        summary["sha256"] = row.get("source_sha256")
        summary["split"] = row.get("split")
        if classification == "model_candidate":
            summary["model_candidate_count"] += 1
            summary["model_candidate_pages"].add(row.get("page"))
            if not str(row.get("notes") or "").startswith(
                "candidate from model IR"
            ):
                errors.append(
                    f"{formula_id}: model candidate lacks its review warning"
                )
            source = sources.get(source_id, {})
            if source.get("eligible_for_release_metrics") is not True:
                errors.append(
                    f"{formula_id}: model candidate source is not release eligible"
                )
            if source.get("expects_formulas") is not True:
                errors.append(
                    f"{formula_id}: model candidate source is not formula-bearing"
                )
        elif classification == "metric_excluded":
            summary["metric_excluded_count"] += 1
            source = sources.get(source_id, {})
            if source.get("eligible_for_release_metrics") is not False:
                errors.append(
                    f"{formula_id}: metric-excluded row uses a release source"
                )
        elif classification == "legacy_agent_reviewed":
            summary["legacy_agent_reviewed_count"] += 1
        elif classification == "independent_human_reviewed":
            summary["independent_human_reviewed_count"] += 1
        else:
            summary["unclassified_count"] += 1
            errors.append(
                f"{formula_id}: row is {classification}; adjudication fields "
                "are incomplete or inconsistent"
            )

    top_source_groups = truth.get("source_groups")
    if not isinstance(top_source_groups, dict):
        errors.append("source_groups must be an object")
        top_source_groups = {}
    for source_id, summary in source_summaries.items():
        source = sources.get(source_id)
        if source is None:
            continue
        if summary["sha256"] != source.get("sha256"):
            errors.append(f"{source_id}: rows use inconsistent source SHA-256")
        if summary["split"] != source.get("split"):
            errors.append(f"{source_id}: rows use inconsistent split")
        metadata = top_source_groups.get(source_id)
        if summary["model_candidate_count"]:
            if not isinstance(metadata, dict):
                errors.append(
                    f"{source_id}: candidate source is absent from source_groups"
                )
                continue
            if metadata.get("source_sha256") != source.get("sha256"):
                errors.append(
                    f"{source_id}: source_groups SHA-256 differs from registry"
                )
            if metadata.get("split") != source.get("split"):
                errors.append(
                    f"{source_id}: source_groups split differs from registry"
                )
            prefill = metadata.get("prefill") or {}
            if prefill.get("added") != summary["model_candidate_count"]:
                errors.append(
                    f"{source_id}: source_groups prefill count differs from "
                    "current candidate rows"
                )

    page_index = load_json(page_index_path)
    if not isinstance(page_index, list) or not page_index:
        raise ValueError("page index requires a nonempty list")
    pages = _page_key_index(page_index, "page index", errors)
    missing_pages = sorted({
        (row.get("document_id"), row.get("page"))
        for row in formulas
        if (row.get("document_id"), row.get("page")) not in pages
    })
    if missing_pages:
        errors.append(f"page index is missing formula pages: {missing_pages}")

    mapping = load_json(mapping_path)
    if not isinstance(mapping, list) or not mapping:
        raise ValueError("candidate mapping requires a nonempty list")
    mapping_by_id = {}
    mapping_tokens = set()
    for item in mapping:
        formula_id = item.get("formula_id")
        token = item.get("token")
        if not isinstance(token, str) or not token:
            errors.append(f"candidate mapping lacks token for {formula_id!r}")
        elif token in mapping_tokens:
            errors.append(f"candidate mapping has duplicate token {token}")
        mapping_tokens.add(token)
        if formula_id in mapping_by_id:
            errors.append(
                f"candidate mapping has duplicate formula_id {formula_id}"
            )
        mapping_by_id[formula_id] = item
        if item.get("reviewed") is not False:
            errors.append(
                f"candidate mapping unexpectedly marks {formula_id} reviewed"
            )
        if not _all_verdicts_empty(item):
            errors.append(
                f"candidate mapping leaks a verdict for {formula_id}"
            )
    if set(mapping_by_id) != set(by_id):
        missing = sorted(set(by_id) - set(mapping_by_id))
        extra = sorted(set(mapping_by_id) - set(by_id))
        errors.append(
            f"candidate mapping identity differs from truth draft; "
            f"missing={missing}, extra={extra}"
        )
    for formula_id in set(mapping_by_id) & set(by_id):
        row = by_id[formula_id]
        mapped = mapping_by_id[formula_id]
        for field in ("document_id", "page", "bbox", "inline"):
            if mapped.get(field) != row.get(field):
                errors.append(
                    f"{formula_id}: candidate mapping {field} differs from truth"
                )

    try:
        judge_payloads = [load_json(path) for path in judge_paths]
        judges = _judge_rows(judge_payloads)
    except ValueError as exc:
        errors.append(f"text-layer judge format is invalid: {exc}")
        judges = []
    judge_by_id = {}
    for row in judges:
        formula_id = row.get("formula_id")
        if formula_id in judge_by_id:
            errors.append(f"text-layer judge has duplicate formula_id {formula_id}")
        judge_by_id[formula_id] = row
        if row.get("status") not in JUDGE_STATUSES:
            errors.append(
                f"{formula_id}: unknown text-layer status {row.get('status')!r}"
            )
    candidate_ids = {
        formula_id
        for formula_id, row in by_id.items()
        if _classify(row) == "model_candidate"
    }
    if set(judge_by_id) != candidate_ids:
        missing = sorted(candidate_ids - set(judge_by_id))
        extra = sorted(set(judge_by_id) - candidate_ids)
        errors.append(
            f"text-layer triage identity differs from model candidates; "
            f"missing={missing}, extra={extra}"
        )
    for formula_id in candidate_ids & set(judge_by_id):
        row = by_id[formula_id]
        judged = judge_by_id[formula_id]
        for field in ("page", "inline", "latex"):
            if judged.get(field) != row.get(field):
                errors.append(
                    f"{formula_id}: text-layer judge {field} differs from truth"
                )

    residual_ids, residual_sheet_count = _sheet_ids(
        sheet_index_payloads,
        errors,
    )
    expected_residual_ids = {
        formula_id
        for formula_id, row in judge_by_id.items()
        if row.get("status") != "match"
    }
    if set(residual_ids) != expected_residual_ids:
        missing = sorted(expected_residual_ids - set(residual_ids))
        extra = sorted(set(residual_ids) - expected_residual_ids)
        errors.append(
            f"residual sheet identity differs from non-match triage; "
            f"missing={missing}, extra={extra}"
        )
    if residual_sheet_count and not residual_ids:
        errors.append("residual sheet indexes contain no candidate IDs")

    if truth.get("human_adjudicated") is True:
        errors.append(
            "truth draft declares human_adjudicated=true while it contains "
            "model-candidate or agent-only records"
        )

    source_rows = []
    for source_id in sorted(source_summaries):
        summary = source_summaries[source_id]
        source_rows.append({
            "source_id": source_id,
            "split": summary["split"],
            "sha256": summary["sha256"],
            "record_count": summary["record_count"],
            "legacy_agent_reviewed_count": summary[
                "legacy_agent_reviewed_count"
            ],
            "metric_excluded_count": summary["metric_excluded_count"],
            "model_candidate_count": summary["model_candidate_count"],
            "model_candidate_page_count": len(summary["model_candidate_pages"]),
            "independent_human_reviewed_count": summary[
                "independent_human_reviewed_count"
            ],
            "unclassified_count": summary["unclassified_count"],
        })

    mapping_ids = set(mapping_by_id)
    checks = {
        "source_registry_hashes_match": not any(
            "PDF SHA-256 differs" in error
            or "registered PDF is missing" in error
            for error in errors
        ),
        "formula_identity_unique": len(by_id) == len(formulas),
        "model_candidates_remain_unadjudicated": (
            class_counts["model_candidate"] > 0
            and not any(
                by_id[formula_id].get("reviewed") is not False
                or not _all_verdicts_empty(by_id[formula_id])
                for formula_id in candidate_ids
            )
        ),
        "blind_mapping_one_to_one": mapping_ids == set(by_id),
        "text_layer_triage_one_to_one": set(judge_by_id) == candidate_ids,
        "residual_sheets_one_to_one": (
            set(residual_ids) == expected_residual_ids
        ),
        "agent_review_separate_from_human": (
            class_counts["legacy_agent_reviewed"] >= 0
            and class_counts["independent_human_reviewed"]
            == sum(
                row.get("reviewed") is True
                and _independent_human_reviewed(row)
                for row in formulas
            )
        ),
        "latex_has_no_control_characters": not any(
            "latex contains control characters" in error
            for error in errors
        ),
    }

    if public:
        config = {
            "registry": Path(registry_path).name,
            "truth_draft": Path(truth_path).name,
            "page_index": Path(page_index_path).name,
            "candidate_mapping": Path(mapping_path).name,
            "text_layer_judges": [Path(path).name for path in judge_paths],
            "residual_sheet_indexes": [
                _public_path(path)
                for path, _ in sheet_index_payloads
            ],
        }
    else:
        config = {
            "registry": str(Path(registry_path)),
            "truth_draft": str(Path(truth_path)),
            "page_index": str(Path(page_index_path)),
            "candidate_mapping": str(Path(mapping_path)),
            "text_layer_judges": [str(Path(path)) for path in judge_paths],
            "residual_sheet_indexes": [
                str(Path(path))
                for path, _ in sheet_index_payloads
            ],
        }
    return {
        "schema_version": 1,
        "config": config,
        "record_count": len(formulas),
        "unique_formula_id_count": len(by_id),
        "legacy_agent_reviewed_count": class_counts[
            "legacy_agent_reviewed"
        ],
        "metric_excluded_count": class_counts["metric_excluded"],
        "model_candidate_count": class_counts["model_candidate"],
        "independent_human_reviewed_count": class_counts[
            "independent_human_reviewed"
        ],
        "unclassified_record_count": (
            class_counts["unclassified_reviewed"]
            + class_counts["unclassified_unreviewed"]
        ),
        "candidate_page_count": len({
            (row.get("document_id"), row.get("page"))
            for formula_id, row in by_id.items()
            if formula_id in candidate_ids
        }),
        "text_layer_status_counts": dict(sorted(Counter(
            row.get("status") for row in judges
        ).items())),
        "candidate_mapping_count": len(mapping),
        "residual_sheet_count": residual_sheet_count,
        "residual_candidate_count": len(residual_ids),
        "human_adjudicated": truth.get("human_adjudicated") is True,
        "release_metric_ready": False,
        "release_ready": False,
        "checks": checks,
        "errors": errors,
        "sources": source_rows,
    }


def _sheet_index(paths):
    return [
        (path, load_json(path))
        for path in paths
    ]


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--truth", type=Path, required=True)
    parser.add_argument("--page-index", type=Path, required=True)
    parser.add_argument("--candidate-mapping", type=Path, required=True)
    parser.add_argument(
        "--text-layer-judge",
        action="append",
        type=Path,
        required=True,
    )
    parser.add_argument(
        "--residual-sheet-index",
        action="append",
        type=Path,
        required=True,
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--public",
        action="store_true",
        help="replace configured paths with basenames",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    payload = audit(
        args.registry,
        args.truth,
        args.page_index,
        args.candidate_mapping,
        args.text_layer_judge,
        _sheet_index(args.residual_sheet_index),
        root=args.root.resolve(),
        public=args.public,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        key: value
        for key, value in payload.items()
        if key not in {"sources", "config"}
    }, ensure_ascii=False, indent=2))
    return 1 if payload["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
