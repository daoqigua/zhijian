#!/usr/bin/env python3
"""Build a prediction-blind IBEM test extension from the official archive.

The extension is a separate source from the existing 300-formula subset. It
excludes every page in that subset before selection, so page-level source
hashes cannot overlap. Formula identities are ordered by SHA-256 and selected
round-robin across documents and pages without using model output.

Official IBEM annotations provide human source content and boxes. They do not
establish that the current converter recognizes or exports a formula correctly.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import io
import json
import math
from pathlib import Path
import sys
import zipfile

from PIL import Image

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import build_ibem_subset as base_builder

EXTENSION_FORMULAS = 1000
PER_PAGE_CAP = 2
BASE_PAGE_IDS = frozenset(base_builder.PINNED_DOCUMENTS.values())


def formula_identity(row: dict) -> tuple[str, str, str, str]:
    """Return the exact archive identity used to exclude or rank a formula."""
    return (
        str(row["page_id"]),
        str(row["type"]),
        str(row["split"]),
        str(row["latex"]),
    )


def identity_sha256(row: dict) -> str:
    payload = json.dumps(
        formula_identity(row),
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def load_base_exclusions(
    annotation_path: Path,
) -> tuple[set[str], set[tuple[str, str, str, str]]]:
    """Load base page IDs and exact formula identities from the pinned subset."""
    annotation = json.loads(annotation_path.read_text(encoding="utf-8"))
    page_ids = {
        str(page["page_id"])
        for page in annotation.get("pages", [])
    }
    page_ids.update(BASE_PAGE_IDS)
    identities = set()
    for row in annotation.get("formulas", []):
        identities.add(
            (
                str(row["page_id"]),
                "embedded" if row.get("inline") is True else "isolated",
                str(row.get("official_split") or row["split"]),
                str(row["latex"]),
            )
        )
    return page_ids, identities


def select_extension(
    candidates: list[dict],
    excluded_page_ids: set[str] | frozenset[str],
    excluded_formula_identities: set[tuple[str, str, str, str]],
    limit: int = EXTENSION_FORMULAS,
    per_page_cap: int = PER_PAGE_CAP,
) -> list[dict]:
    """Select formulas deterministically with document and page round-robin.

    Within each page, formulas are ordered by SHA-256 of their exact archive
    identity. For a document, first slots from every page are interleaved
    before second slots. Documents then take turns globally. The page cap
    prevents one dense page from consuming the sample.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    if per_page_cap <= 0:
        raise ValueError("per_page_cap must be positive")

    eligible = [
        row
        for row in candidates
        if row["page_id"] not in excluded_page_ids
        and formula_identity(row) not in excluded_formula_identities
    ]
    by_document = defaultdict(lambda: defaultdict(list))
    for row in eligible:
        by_document[str(row["document_id"])][str(row["page_id"])].append(row)

    queues = {}
    for document_id, pages in by_document.items():
        page_rows = {
            page_id: sorted(
                rows,
                key=lambda row: (
                    identity_sha256(row),
                    str(row["latex"]),
                    str(row.get("order", "")),
                ),
            )[:per_page_cap]
            for page_id, rows in pages.items()
        }
        queue = []
        for slot in range(per_page_cap):
            for page_id in sorted(page_rows):
                if slot < len(page_rows[page_id]):
                    queue.append(page_rows[page_id][slot])
        if queue:
            queues[document_id] = queue

    cursors = {document_id: 0 for document_id in queues}
    selected = []
    documents = sorted(queues)
    while len(selected) < limit:
        added = False
        for document_id in documents:
            cursor = cursors[document_id]
            queue = queues[document_id]
            if cursor >= len(queue):
                continue
            selected.append(queue[cursor])
            cursors[document_id] = cursor + 1
            added = True
            if len(selected) == limit:
                break
        if not added:
            break
    return selected


def page_hash_conflicts(pages: list[dict]) -> list[dict]:
    """Return duplicate image or PDF hashes, including collisions between them."""
    conflicts = []
    for field in ("image_sha256", "pdf_sha256"):
        owners = defaultdict(list)
        for page in pages:
            digest = page.get(field)
            if digest:
                owners[str(digest)].append(str(page["page_id"]))
        for digest, page_ids in sorted(owners.items()):
            if len(page_ids) > 1:
                conflicts.append(
                    {
                        "field": field,
                        "sha256": digest,
                        "page_ids": sorted(page_ids),
                    }
                )
    return conflicts


def resolve_page_image_member(names: set[str], page_id: str) -> str:
    member = base_builder.image_member_name(page_id)
    if member in names:
        return member
    compact = f"pages/{page_id.replace('_page0', '_page')}.jpg"
    if compact in names:
        return compact
    raise ValueError(f"official page image is missing: {member}")


def write_extension(
    manifest: dict,
    output_root: Path,
    destination: Path,
):
    page_hashes = {
        page["page_id"]: page["pdf_sha256"]
        for page in manifest["pages"]
    }
    formulas = [
        {
            **formula,
            "source_sha256": page_hashes[formula["page_id"]],
        }
        for formula in manifest["formulas"]
    ]
    registry = {
        key: manifest[key]
        for key in (
            "schema_version",
            "dataset",
            "document_id",
            "source_record",
            "doi",
            "license",
            "archive_md5",
            "archive_sha256",
            "human_annotation",
            "model_candidate_used_as_truth",
            "external_source_truth_only",
            "visual_bbox_audit",
            "selection",
            "official_test_pages",
            "official_test_pages_with_formula_annotations",
            "official_test_grouped_formulas",
            "official_test_incomplete_split_groups",
        )
    }
    registry["pages"] = manifest["pages"]
    registry["formulas"] = formulas
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(registry, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def build(
    archive_path: Path,
    base_annotation_path: Path,
    output_root: Path,
    registry_output: Path,
):
    if base_builder.file_digest(archive_path, "md5") != base_builder.EXPECTED_MD5:
        raise ValueError("IBEM archive MD5 does not match the published value")
    if (
        base_builder.file_digest(archive_path, "sha256")
        != base_builder.EXPECTED_SHA256
    ):
        raise ValueError("IBEM archive SHA-256 does not match the pinned value")

    excluded_pages, excluded_identities = load_base_exclusions(base_annotation_path)
    base_annotation = json.loads(base_annotation_path.read_text(encoding="utf-8"))

    with zipfile.ZipFile(archive_path) as archive:
        names = base_builder.safe_archive_members(archive)
        bad_member = archive.testzip()
        if bad_member:
            raise ValueError(f"corrupt IBEM ZIP member: {bad_member}")
        required = {"IBEM.json", *base_builder.OFFICIAL_TEST_FILES}
        if required - names:
            raise ValueError(f"IBEM archive is missing {sorted(required - names)}")
        annotations = base_builder.load_json_member(archive, "IBEM.json")
        test_pages = sorted(
            {
                line.strip()
                for name in base_builder.OFFICIAL_TEST_FILES
                for line in archive.read(name).decode("utf-8").splitlines()
                if line.strip()
            }
        )
        if len(test_pages) != base_builder.EXPECTED_TEST_PAGES:
            raise ValueError(
                f"official test list has {len(test_pages)} pages; "
                f"expected {base_builder.EXPECTED_TEST_PAGES}"
            )

        candidates = []
        incomplete_split_groups = 0
        for page_id in test_pages:
            if page_id not in annotations:
                continue
            rows, incomplete = base_builder.group_formulas(annotations[page_id])
            incomplete_split_groups += incomplete
            for order, row in enumerate(rows):
                candidates.append(
                    {
                        **row,
                        "page_id": page_id,
                        "document_id": page_id.split("_page", 1)[0],
                        "order": order,
                        "incomplete_split_groups_on_page": incomplete,
                    }
                )
        base_page_candidate_count = sum(
            row["page_id"] in excluded_pages for row in candidates
        )
        selected = select_extension(
            candidates,
            excluded_pages,
            excluded_identities,
            limit=EXTENSION_FORMULAS,
            per_page_cap=PER_PAGE_CAP,
        )
        if len(selected) != EXTENSION_FORMULAS:
            raise ValueError(
                f"official test data yielded only {len(selected)} extension formulas; "
                f"expected {EXTENSION_FORMULAS}"
            )
        selected_identities = {formula_identity(row) for row in selected}
        if len(selected_identities) != len(selected):
            raise ValueError("extension selection contains duplicate formula identities")
        if selected_identities & excluded_identities:
            raise ValueError("extension selection overlaps the base formula identities")

        pages = {}
        for page_id in sorted({row["page_id"] for row in selected}):
            if page_id in excluded_pages:
                raise ValueError(f"extension selection overlaps base page: {page_id}")
            member = resolve_page_image_member(names, page_id)
            image_bytes = archive.read(member)
            image_path = output_root / "pages" / f"{page_id}.jpg"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes(image_bytes)
            image = Image.open(image_path)
            pdf_path = output_root / "pdf" / f"{page_id}.pdf"
            if not pdf_path.is_file():
                base_builder.extract_page_pdf(archive, page_id, pdf_path)
            pages[page_id] = {
                "page_id": page_id,
                "official_page_id": page_id,
                "page": len(pages),
                "image_path": str(
                    image_path.relative_to(output_root.parent.parent)
                ),
                "width": image.width,
                "height": image.height,
                "image_sha256": hashlib.sha256(image_bytes).hexdigest(),
                "pdf_sha256": base_builder.file_digest(pdf_path, "sha256"),
            }

    conflicts = page_hash_conflicts(list(pages.values()))
    if conflicts:
        raise ValueError(f"extension page hashes are duplicated: {conflicts}")
    base_hashes = {
        page.get("pdf_sha256")
        for page in base_annotation.get("pages", [])
        if page.get("pdf_sha256")
    }
    extension_hashes = {
        page.get("pdf_sha256")
        for page in pages.values()
        if page.get("pdf_sha256")
    }
    if base_hashes & extension_hashes:
        raise ValueError("extension page PDF hash overlaps the base source")

    formulas = []
    for index, row in enumerate(selected, 1):
        page = pages[row["page_id"]]
        width, height = page["width"], page["height"]
        formulas.append(
            {
                "formula_id": f"IBEM-EXT-{index:04d}",
                "document_id": row["document_id"],
                "source_group": row["document_id"],
                "page_id": row["page_id"],
                "page": page["page"],
                "bbox": [
                    row["bbox_union"][0] / 100 * width,
                    row["bbox_union"][1] / 100 * height,
                    row["bbox_union"][2] / 100 * width,
                    row["bbox_union"][3] / 100 * height,
                ],
                "fragment_bboxes": [
                    [
                        box[0] / 100 * width,
                        box[1] / 100 * height,
                        box[2] / 100 * width,
                        box[3] / 100 * height,
                    ]
                    for box in row["fragment_boxes"]
                ],
                "inline": row["type"] == "embedded",
                "split": "holdout",
                "official_split": row["split"],
                "latex": row["latex"],
                "latex_norm": row["latex_norm"],
                "latex_expand": row["latex_expand"],
                "reviewed": False,
                "recognition_correct": None,
                "export_editable": None,
                "export_correct": None,
                "source_annotation": "human_annotated_external",
                "license": "CC-BY-4.0",
                "official_partition": "test",
                "annotation_source": "Zenodo 10.5281/zenodo.7963703 IBEM.json",
                "selection_identity_sha256": identity_sha256(row),
                "review_basis": (
                    "official human formula transcript and bbox annotations from "
                    "original LaTeX source; current converter verdicts unresolved"
                ),
            }
        )

    selected_pages = list(pages.values())
    selected_documents = {row["document_id"] for row in selected}
    manifest = {
        "schema_version": 1,
        "dataset": "IBEM",
        "document_id": "IBEM_TEST_EXTENSION_2021",
        "source_record": "https://zenodo.org/records/7963703",
        "doi": "10.5281/zenodo.7963703",
        "license": "CC-BY-4.0",
        "archive_md5": base_builder.EXPECTED_MD5,
        "archive_sha256": base_builder.EXPECTED_SHA256,
        "official_test_partition_files": list(base_builder.OFFICIAL_TEST_FILES),
        "official_test_pages": len(test_pages),
        "official_test_pages_with_formula_annotations": len(
            {row["page_id"] for row in candidates}
        ),
        "official_test_grouped_formulas": len(candidates),
        "official_test_incomplete_split_groups": incomplete_split_groups,
        "base_page_exclusion_count": len(excluded_pages),
        "base_page_candidate_exclusion_count": base_page_candidate_count,
        "base_formula_identity_exclusion_count": len(excluded_identities),
        "remaining_candidate_count": sum(
            row["page_id"] not in excluded_pages
            and formula_identity(row) not in excluded_identities
            for row in candidates
        ),
        "selected_documents": sorted(selected_documents),
        "pages": selected_pages,
        "formulas": formulas,
        "human_annotation": True,
        "model_candidate_used_as_truth": False,
        "external_source_truth_only": True,
        "visual_bbox_audit": False,
        "selection": {
            "method": (
                "exclude all pinned base pages and exact base formula identities; "
                "order each page by SHA-256 of the exact archive formula identity; "
                "select first two per page, interleave page slots, then round-robin "
                "documents until 1000 formulas; no model candidate used"
            ),
            "target_formula_count": EXTENSION_FORMULAS,
            "document_count": len(selected_documents),
            "page_count": len(selected_pages),
            "formula_count": len(formulas),
            "per_page_cap": PER_PAGE_CAP,
            "inline": sum(row["inline"] for row in formulas),
            "display": sum(not row["inline"] for row in formulas),
            "split_formulas": sum(
                row["official_split"] != "single" for row in formulas
            ),
            "excluded_base_page_count": len(excluded_pages),
            "excluded_base_formula_identity_count": len(excluded_identities),
            "remaining_candidate_count": sum(
                row["page_id"] not in excluded_pages
                and formula_identity(row) not in excluded_identities
                for row in candidates
            ),
            "page_hash_conflicts": conflicts,
        },
        "notes": (
            "Official source-derived annotations; base pages are excluded before "
            "selection. Split fragments are grouped into one formula by exact full "
            "transcript and explicit split count. Model verdicts remain unresolved."
        ),
    }
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )
    write_extension(manifest, output_root, registry_output)
    return manifest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive",
        type=Path,
        default=Path(".runtime/ibem-v1/IBEM.zip"),
        help="official IBEM v1 archive (kept outside Git)",
    )
    parser.add_argument(
        "--base-annotation",
        type=Path,
        default=Path("dataset/annotations/ibem_test_subset_20261103.json"),
        help="existing pinned 300-formula source annotation",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(".runtime/ibem-extension"),
        help="ignored directory for extracted images, PDFs and manifest",
    )
    parser.add_argument(
        "--registry-output",
        type=Path,
        default=Path(
            "dataset/annotations/ibem_test_extension_20261103.json"
        ),
        help="compact source-hashed annotation JSON committed to Git",
    )
    args = parser.parse_args()
    manifest = build(
        args.archive.resolve(),
        args.base_annotation.resolve(),
        args.output_dir.resolve(),
        args.registry_output.resolve(),
    )
    print(
        json.dumps(
            {
                "manifest": str(
                    args.output_dir.resolve() / "manifest.json"
                ),
                "selection": manifest["selection"],
                "official_test_grouped_formulas": manifest[
                    "official_test_grouped_formulas"
                ],
                "official_test_incomplete_split_groups": manifest[
                    "official_test_incomplete_split_groups"
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
