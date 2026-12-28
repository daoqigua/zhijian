#!/usr/bin/env python3
"""Count locked human review records across the independent acceptance queues.

This audit never upgrades material presence, model agreement, or agent visual
review into human adjudication.  A record counts only when it is explicitly
reviewed or completed, has a nonempty reviewer, a timezone-aware lock timestamp,
and a nonempty review basis.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from collections import Counter
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
SHA256 = re.compile(r"[0-9a-f]{64}")


def _load(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def _timestamp(value):
    if not isinstance(value, str) or not value:
        return False
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _rows(payload):
    if isinstance(payload, list):
        if not payload:
            raise ValueError("review payload requires a nonempty list")
        return payload
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if rows is None:
        rows = payload.get("records") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not rows:
        raise ValueError("review payload requires a nonempty rows or records list")
    return rows


def _source_sha(row, registry):
    digest = row.get("source_sha256")
    if isinstance(digest, str) and SHA256.fullmatch(digest):
        return digest
    document_id = row.get("document_id")
    source = registry.get(document_id)
    if source and isinstance(source.get("sha256"), str) \
            and SHA256.fullmatch(source["sha256"]):
        return source["sha256"]
    return None


def _source_record_owner(row, registry, external_owners, review_owners):
    digest = _source_sha(row, registry)
    if digest:
        for source_id, source in registry.items():
            if source.get("sha256") == digest:
                return source_id
    document_id = row.get("document_id")
    if isinstance(document_id, str) and document_id:
        if document_id in registry:
            return document_id
        if document_id in external_owners:
            return external_owners[document_id]
        # Local fixtures and helper queues may use an id that is not a release
        # source in the supplied registry. Keep it visible as its own bucket.
        return document_id
    review_id = _review_id(row)
    if isinstance(review_id, str) and review_id in review_owners:
        return review_owners[review_id]
    return None


def _external_document_owners(registry):
    owners = {}
    for source_id, source in registry.items():
        annotation_file = source.get("annotation_file")
        if not annotation_file:
            continue
        path = Path(annotation_file)
        if not path.is_file():
            continue
        payload = _load(path)
        for page in payload.get("pages", []):
            document_id = page.get("document_id")
            if isinstance(document_id, str) and document_id:
                owners.setdefault(document_id, source_id)
        for row in payload.get("formulas", []):
            document_id = row.get("document_id")
            if isinstance(document_id, str) and document_id:
                owners.setdefault(document_id, source_id)
    return owners


def _queue_family(label):
    family = re.sub(r"^(?:formula|candidate)_", "", label)
    family = re.sub(r"_(?:first|second)(?:_pass)?$", "", family)
    return family


def _review_state(row, *, complete_field):
    if not complete_field and 'source_reading' in row and 'boundary_decision' in row:
        if __name__ == '__main__' and not __package__:
            from unlock_blind_second_pass import _first_pass_errors
        else:
            from dataset.scripts.unlock_blind_second_pass import _first_pass_errors
        return not _first_pass_errors(row)
    state = row.get(complete_field) if complete_field else row.get("reviewed")
    if state is not True:
        return False
    reviewer = row.get("reviewer")
    locked = row.get("locked_at")
    basis = row.get("review_basis") or row.get("adjudication_basis")
    return (
        isinstance(reviewer, str)
        and bool(reviewer.strip())
        and _timestamp(locked)
        and isinstance(basis, str)
        and bool(basis.strip())
    )


def _review_id(row):
    return row.get("review_id") or row.get("token")


def _queue_audit(
    label,
    path,
    registry,
    rows,
    source_buckets,
    *,
    external_owners,
    review_owners,
    complete_field=None,
    expected_count=None,
    require_source_hash=False,
):
    errors = []
    completed = [
        row for row in rows if _review_state(row, complete_field=complete_field)
    ]
    invalid_locked = [
        row for row in rows
        if (
            (row.get(complete_field) if complete_field else row.get("reviewed"))
            is True
            and row not in completed
        )
    ]
    if invalid_locked:
        errors.append(
            f"{label}: {len(invalid_locked)} marked records lack reviewer, "
            "timezone-aware lock timestamp, or review basis; "
            "blind first-pass rows also require complete source fields"
        )
    review_ids = [_review_id(row) for row in rows]
    if any(not isinstance(value, str) or not value for value in review_ids):
        errors.append(f"{label}: every record requires review_id")
    duplicates = [
        value for value, count in Counter(review_ids).items() if count > 1
    ]
    if duplicates:
        errors.append(f"{label}: duplicate review_id values: {duplicates}")
    if expected_count is not None and len(rows) != expected_count:
        errors.append(
            f"{label}: expected {expected_count} records, found {len(rows)}"
        )
    missing_source_hash = []
    if require_source_hash:
        for row in rows:
            if _source_sha(row, registry) is None:
                missing_source_hash.append(_review_id(row))
        if missing_source_hash:
            errors.append(
                f"{label}: records lack a source SHA-256: {missing_source_hash}"
            )
    for row in rows:
        source_id = _source_record_owner(
            row,
            registry,
            external_owners,
            review_owners,
        )
        if source_id is None:
            source_id = f"external_helper:{_queue_family(label)}"
        bucket = source_buckets.setdefault(
            source_id,
            {
                "source_id": source_id,
                "record_count": 0,
                "completed_count": 0,
                "remaining_count": 0,
                "queues": set(),
            },
        )
        is_complete = _review_state(row, complete_field=complete_field)
        bucket["record_count"] += 1
        bucket["completed_count"] += int(is_complete)
        bucket["queues"].add(label)
    return {
        "queue": label,
        "path": str(Path(path)),
        "record_count": len(rows),
        "completed_count": len(completed),
        "remaining_count": len(rows) - len(completed),
        "completion_field": complete_field or "reviewed",
        "completion_rate": round(len(completed) / len(rows), 6),
        "errors": errors,
    }


def _registry(payload):
    return {
        source.get("document_id"): source
        for source in payload.get("sources", [])
        if source.get("document_id")
    }


def audit(
    registry_path,
    page_workbook,
    candidate_queues,
    formula_queues,
    *,
    public=False,
):
    registry = _registry(_load(registry_path))
    page_rows = _rows(_load(page_workbook))
    prepared_queues = [
        (
            "local_page_sweep",
            page_workbook,
            page_rows,
            {
                "complete_field": "completed",
                "expected_count": 201,
                "require_source_hash": True,
            },
        )
    ]
    for item in candidate_queues:
        label = f"candidate_{item['name']}"
        prepared_queues.append(
            (label, item["path"], _rows(_load(item["path"])), {})
        )
    for item in formula_queues:
        label = f"formula_{item['name']}"
        rows = _rows(_load(item["path"]))
        prepared_queues.append((label, item["path"], rows, {}))

    external_owners = _external_document_owners(registry)
    review_owners = {}
    for _, _, rows, _ in prepared_queues:
        for row in rows:
            review_id = _review_id(row)
            source_id = _source_record_owner(
                row,
                registry,
                external_owners,
                {},
            )
            if isinstance(review_id, str) and source_id:
                review_owners.setdefault(review_id, source_id)

    queue_results = []
    source_buckets = {}
    for label, path, rows, options in prepared_queues:
        queue_results.append(
            _queue_audit(
                label,
                path,
                registry,
                rows,
                source_buckets,
                external_owners=external_owners,
                review_owners=review_owners,
                **options,
            )
        )
    for source_id, bucket in source_buckets.items():
        bucket["remaining_count"] = (
            bucket["record_count"] - bucket["completed_count"]
        )
        bucket["completion_rate"] = (
            round(bucket["completed_count"] / bucket["record_count"], 6)
            if bucket["record_count"]
            else 0.0
        )
        bucket["queues"] = sorted(bucket["queues"])
    source_results = [
        source_buckets[source_id] for source_id in sorted(source_buckets)
    ]
    total_records = sum(item["record_count"] for item in queue_results)
    total_completed = sum(item["completed_count"] for item in queue_results)
    errors = [
        error
        for item in queue_results
        for error in item["errors"]
    ]
    payload = {
        "schema_version": 1,
        "queues": queue_results,
        "sources": source_results,
        "record_count": total_records,
        "completed_count": total_completed,
        "remaining_count": total_records - total_completed,
        "record_count_includes_repeated_review_stages": True,
        "unique_formula_count_available": False,
        "public_report": public,
        "all_queues_complete": (
            not errors
            and total_records > 0
            and total_completed == total_records
        ),
        "release_metric_ready": False,
        "errors": errors,
    }
    if public:
        for queue in queue_results:
            queue["path"] = re.split(r"[\\/]", queue["path"])[-1]
    return payload


def _parse_queue(value):
    if "=" not in value:
        raise argparse.ArgumentTypeError("queue must use NAME=PATH")
    name, path = value.split("=", 1)
    if not name or not path:
        raise argparse.ArgumentTypeError("queue must use nonempty NAME=PATH")
    return {"name": name, "path": Path(path)}


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", type=Path, required=True)
    parser.add_argument("--page-workbook", type=Path, required=True)
    parser.add_argument(
        "--candidate-queue",
        action="append",
        type=_parse_queue,
        default=[],
    )
    parser.add_argument(
        "--formula-queue",
        action="append",
        type=_parse_queue,
        default=[],
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument(
        "--public",
        action="store_true",
        help="replace queue paths with basenames in the report",
    )
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    payload = audit(
        args.registry,
        args.page_workbook,
        args.candidate_queue,
        args.formula_queue,
        public=args.public,
    )
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload["all_queues_complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
