#!/usr/bin/env python3
"""Build a prediction-blind IBEM subset from the official archive.

The archive is downloaded outside Git. This script checks its published MD5,
the embedded archive SHA-256, ZIP path safety, the official ICDAR test-page
list, and annotation shape before writing a one-page-per-document subset.

Official IBEM source annotations are human truth. They do not establish that
the current converter recognizes or exports each formula correctly. Those
model-specific verdicts remain null until separately reviewed.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import hashlib
import io
import json
import math
from pathlib import Path, PurePosixPath
import zipfile

from PIL import Image

EXPECTED_MD5 = "d2c454b8e0cfefa9b100d0b837181409"
EXPECTED_SHA256 = "95db5255880fcb1d5f38705f24a139a087b7fc6f9dd7c137cbb7a06edceb3836"
EXPECTED_TEST_PAGES = 2144
OFFICIAL_TEST_FILES = (
    "partitions/Ts00.lst",
    "partitions/Ts01.lst",
    "partitions/Ts10.lst",
    "partitions/Ts11.lst",
)
MAX_SELECTED_DOCUMENTS = 10
MAX_SELECTED_FORMULAS = 300
PINNED_DOCUMENTS = {
    "0001074": "0001074_page011",
    "0001133": "0001133_page016",
    "0001178": "0001178_page005",
    "0002177": "0002177_page018",
    "0003055": "0003055_page018",
    "0003079": "0003079_page003",
    "0003126": "0003126_page003",
    "0003226": "0003226_page006",
    "0004120": "0004120_page005",
    "0005070": "0005070_page010",
}


def file_digest(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_archive_members(archive: zipfile.ZipFile) -> set[str]:
    names = set(archive.namelist())
    for name in names:
        path = PurePosixPath(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"unsafe ZIP member: {name!r}")
    return names


def load_json_member(archive: zipfile.ZipFile, name: str):
    return json.loads(archive.read(name).decode("utf-8"))


def group_formulas(annotation: dict):
    """Group repeated split fragments into one complete source formula."""
    groups = defaultdict(list)
    for kind in ("embedded", "isolated"):
        for index, item in annotation.get(kind, {}).items():
            key = (kind, item.get("split"), item.get("latex"))
            groups[key].append((index, item))

    rows = []
    incomplete_split_groups = 0
    for (kind, split, latex), fragments in groups.items():
        expected = {"single": 1, "double": 2, "triple": 3}.get(split)
        if split != "single" and expected is not None and len(fragments) != expected:
            # The archive contains split-labelled fragments whose counterpart
            # is absent from this page. They cannot be counted as a complete
            # formula without inventing missing content.
            incomplete_split_groups += 1
            continue
        boxes = [
            [
                float(item["x_min"]),
                float(item["y_min"]),
                float(item["x_max"]),
                float(item["y_max"]),
            ]
            for _, item in fragments
        ]
        if not boxes or not all(
            all(math.isfinite(value) for value in box)
            and box[2] > box[0]
            and box[3] > box[1]
            for box in boxes
        ):
            raise ValueError(f"invalid IBEM bbox for {kind}/{split}/{latex!r}")
        rows.append(
            {
                "type": kind,
                "split": split,
                "latex": latex,
                "latex_norm": fragments[0][1]["latex_norm"],
                "latex_expand": fragments[0][1]["latex_expand"],
                "fragment_boxes": boxes,
                "bbox_union": [
                    min(box[0] for box in boxes),
                    min(box[1] for box in boxes),
                    max(box[2] for box in boxes),
                    max(box[3] for box in boxes),
                ],
            }
        )
    return rows, incomplete_split_groups


def select_subset(candidates):
    """Use the pinned ten-document subset and retain at most 300 formulas."""
    rows = sorted(
        (
            row
            for row in candidates
            if PINNED_DOCUMENTS.get(row["document_id"]) == row["page_id"]
        ),
        key=lambda row: (row["page_id"], row["order"]),
    )
    if len(rows) < MAX_SELECTED_FORMULAS:
        raise ValueError(f"official test data yielded only {len(rows)} formulas")
    selected = rows[:MAX_SELECTED_FORMULAS]
    documents = {row["document_id"] for row in selected}
    if documents != set(PINNED_DOCUMENTS):
        raise ValueError(f"official test data is missing pinned documents: "
                         f"{sorted(set(PINNED_DOCUMENTS) - documents)}")
    return selected


def image_member_name(page_id: str) -> str:
    # IBEM drops the zero before a one-digit page suffix.
    document, suffix = page_id.split("_page", 1)
    number = int(suffix)
    return f"pages/{document}_page{number:02d}.jpg"


def extract_page_pdf(archive: zipfile.ZipFile, page_id: str, destination: Path):
    """Wrap the official source page JPEG losslessly as a one-page PDF."""
    import fitz

    member = image_member_name(page_id)
    image_bytes = archive.read(member)
    image = Image.open(io.BytesIO(image_bytes))
    document = fitz.open()
    page = document.new_page(width=image.width, height=image.height)
    page.insert_image(page.rect, stream=image_bytes)
    destination.parent.mkdir(parents=True, exist_ok=True)
    document.save(destination, deflate=True, garbage=4)
    document.close()


def write_registry_subset(manifest: dict, output_root: Path, destination: Path):
    """Write the compact, source-hashed truth record committed to dataset."""
    pages = []
    for page in manifest["pages"]:
        pdf_path = output_root / "pdf" / f"{page['page_id']}.pdf"
        pages.append(
            {
                "page_id": page["page_id"],
                "page": page["page"],
                "width": page["width"],
                "height": page["height"],
                "image_sha256": page["image_sha256"],
                "pdf_sha256": file_digest(pdf_path, "sha256"),
            }
        )
    page_hashes = {page["page_id"]: page["pdf_sha256"] for page in pages}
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
    registry["pages"] = pages
    registry["formulas"] = formulas
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(
        json.dumps(registry, ensure_ascii=False, indent=1) + "\n",
        encoding="utf-8",
    )


def build(archive_path: Path, output_root: Path, registry_output: Path | None = None):
    if file_digest(archive_path, "md5") != EXPECTED_MD5:
        raise ValueError("IBEM archive MD5 does not match the published value")
    if file_digest(archive_path, "sha256") != EXPECTED_SHA256:
        raise ValueError("IBEM archive SHA-256 does not match the pinned value")

    with zipfile.ZipFile(archive_path) as archive:
        names = safe_archive_members(archive)
        bad_member = archive.testzip()
        if bad_member:
            raise ValueError(f"corrupt IBEM ZIP member: {bad_member}")
        required = {"IBEM.json", *OFFICIAL_TEST_FILES}
        if required - names:
            raise ValueError(f"IBEM archive is missing {sorted(required - names)}")
        annotations = load_json_member(archive, "IBEM.json")
        test_pages = sorted(
            {
                line.strip()
                for name in OFFICIAL_TEST_FILES
                for line in archive.read(name).decode("utf-8").splitlines()
                if line.strip()
            }
        )
        if len(test_pages) != EXPECTED_TEST_PAGES:
            raise ValueError(
                f"official test list has {len(test_pages)} pages; "
                f"expected {EXPECTED_TEST_PAGES}"
            )

        candidates = []
        for page_id in test_pages:
            if page_id not in annotations:
                # The official page list includes pages with no formulas.
                continue
            rows, incomplete = group_formulas(annotations[page_id])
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
        selected = select_subset(candidates)

        pages = {}
        for page_id in sorted({row["page_id"] for row in selected}):
            member = image_member_name(page_id)
            if member not in names:
                compact = f"pages/{page_id.replace('_page0', '_page')}.jpg"
                if compact not in names:
                    raise ValueError(f"official page image is missing: {member}")
                member = compact
            image_bytes = archive.read(member)
            image_path = output_root / "pages" / f"{page_id}.jpg"
            image_path.parent.mkdir(parents=True, exist_ok=True)
            image_path.write_bytes(image_bytes)
            image = Image.open(image_path)
            pages[page_id] = {
                "page_id": page_id,
                "official_page_id": page_id,
                "page": len(pages),
                "image_path": str(image_path.relative_to(output_root.parent.parent)),
                "width": image.width,
                "height": image.height,
                "image_sha256": hashlib.sha256(image_bytes).hexdigest(),
            }
        for page_id in pages:
            pdf_path = output_root / "pdf" / f"{page_id}.pdf"
            if not pdf_path.is_file():
                extract_page_pdf(archive, page_id, pdf_path)

    formulas = []
    for index, row in enumerate(selected, 1):
        page = pages[row["page_id"]]
        width, height = page["width"], page["height"]
        formulas.append(
            {
                "formula_id": f"IBEM-TS-{index:04d}",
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
                "review_basis": (
                    "official human formula transcript and bbox annotations from "
                    "original LaTeX source; current converter verdicts unresolved"
                ),
            }
        )

    manifest = {
        "schema_version": 1,
        "dataset": "IBEM",
        "source_record": "https://zenodo.org/records/7963703",
        "doi": "10.5281/zenodo.7963703",
        "license": "CC-BY-4.0",
        "archive_md5": EXPECTED_MD5,
        "archive_sha256": EXPECTED_SHA256,
        "archive_entries": len(names),
        "official_test_partition_files": list(OFFICIAL_TEST_FILES),
        "official_test_pages": len(test_pages),
        "official_test_pages_with_formula_annotations": len(
            {row["page_id"] for row in candidates}
        ),
        "official_test_grouped_formulas": len(candidates),
        "official_test_incomplete_split_groups": sum(
            {
                row["page_id"]: row["incomplete_split_groups_on_page"]
                for row in candidates
            }.values()
        ),
        "selected_documents": sorted({row["document_id"] for row in selected}),
        "pages": list(pages.values()),
        "formulas": formulas,
        "human_annotation": True,
        "model_candidate_used_as_truth": False,
        "external_source_truth_only": True,
        "visual_bbox_audit": False,
        "selection": {
            "method": (
                "first 300 complete official test formulas in source-page order "
                "from 10 pinned documents; no model candidate used"
            ),
            "document_count": len(pages),
            "page_count": len(pages),
            "formula_count": len(formulas),
            "inline": sum(row["inline"] for row in formulas),
            "display": sum(not row["inline"] for row in formulas),
            "split_formulas": sum(
                row["official_split"] != "single" for row in formulas
            ),
        },
        "notes": (
            "Official source-derived annotations; split fragments are grouped "
            "into one formula by exact full transcript and explicit split count. "
            "Model verdicts remain unresolved."
        ),
    }
    output_root.mkdir(parents=True, exist_ok=True)
    (output_root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )

    for page in manifest["pages"]:
        pdf_path = output_root / "pdf" / f"{page['page_id']}.pdf"
        if not pdf_path.is_file():
            raise FileNotFoundError(f"one-page PDF was not extracted: {pdf_path}")
        rows = [
            {
                **formula,
                # Each PDF contains exactly this source page, so the local
                # benchmark page is always 0. The global manifest retains the
                # original 0..9 page order for aggregate reporting.
                "page": 0,
                # External evaluation keys annotations by (source SHA-256,
                # formula_id), while bbox matching uses formula_id separately.
                "formula_id": f"{formula['formula_id']}-{page['page_id']}",
                "source_sha256": file_digest(pdf_path, "sha256"),
            }
            for formula in formulas
            if formula["page_id"] == page["page_id"]
        ]
        truth = {
            "schema_version": 1,
            "origin": "IBEM official test human annotations; one-page subset",
            "source_pdf": str(pdf_path),
            "source_sha256": file_digest(pdf_path, "sha256"),
            "human_adjudicated": False,
            "independent_holdout": True,
            "candidate_blind": True,
            "prediction_candidates_used": False,
            "missed_formulas_included": True,
            "all_pages_reviewed": True,
            "formulas": rows,
        }
        (output_root / f"truth-{page['page_id']}.json").write_text(
            json.dumps(truth, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
        )
    if registry_output is not None:
        write_registry_subset(manifest, output_root, registry_output)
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
        "--output-dir",
        type=Path,
        default=Path(".runtime/ibem-independent"),
        help="ignored directory for extracted images, PDFs and truth",
    )
    parser.add_argument(
        "--registry-output",
        type=Path,
        default=None,
        help="optional compact source-hashed annotation JSON committed to Git",
    )
    args = parser.parse_args()
    registry_output = (
        args.registry_output.resolve() if args.registry_output is not None else None
    )
    manifest = build(
        args.archive.resolve(),
        args.output_dir.resolve(),
        registry_output,
    )
    print(
        json.dumps(
            {
                "manifest": str(args.output_dir.resolve() / "manifest.json"),
                "selection": manifest["selection"],
                "archive_entries": manifest["archive_entries"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
