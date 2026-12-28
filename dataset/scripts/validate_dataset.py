#!/usr/bin/env python3
"""Validate the real-PDF benchmark dataset layout and annotations."""
from __future__ import annotations

import hashlib
import json
import math
import sys
import unicodedata
from pathlib import Path

import fitz

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / 'dataset'
SPLITS = ('development', 'validation', 'holdout')


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_json(path, default):
    if not path.is_file():
        return default
    return json.loads(path.read_text(encoding='utf-8-sig'))


def page_count(path):
    with fitz.open(path) as document:
        return document.page_count


def register_external_page_hashes(
    document_id,
    external_hashes,
    registry_by_digest,
    errors,
):
    for digest_value in external_hashes:
        existing = registry_by_digest.get(digest_value)
        if existing is not None:
            errors.append(
                f'source_registry {document_id}: external page SHA-256 '
                f'{digest_value} is duplicated by {existing[0]}'
            )
            continue
        registry_by_digest[digest_value] = (document_id, set())


def main():
    errors, warnings, sources = [], [], {}
    for split in SPLITS:
        for pdf in sorted((DATASET / split).glob('*.pdf')):
            digest = sha256(pdf)
            if digest in sources:
                errors.append(
                    f'duplicate PDF content: {pdf.name} and {sources[digest]["path"]} '
                    f'share SHA-256 {digest}'
                )
                continue
            try:
                pages = page_count(pdf)
            except Exception as exc:
                pages = None
                errors.append(f'{pdf.name}: cannot read PDF page count: {exc}')
            sources[digest] = {'document_id': pdf.stem,
                               'path': pdf.relative_to(ROOT).as_posix(),
                               'split': split, 'sha256': digest, 'pages': pages}

    registry_path = DATASET / 'annotations' / 'source_registry.json'
    registry = load_json(registry_path, {'schema_version': 1, 'sources': []})
    if not registry_path.is_file():
        errors.append('dataset/annotations/source_registry.json is required')
    registry_by_id, registry_by_digest = {}, {}
    for entry in registry.get('sources', []):
        document_id = entry.get('document_id')
        digest = entry.get('sha256')
        if not document_id:
            errors.append('source_registry entry is missing document_id')
            continue
        if document_id in registry_by_id:
            errors.append(f'source_registry document_id is duplicated: {document_id}')
        registry_by_id[document_id] = entry
        if entry.get('source_type') == 'external_public_human_annotations':
            annotation_path = ROOT / str(entry.get('annotation_file') or '')
            if not annotation_path.is_file():
                errors.append(f'source_registry {document_id}: annotation_file is missing')
                continue
            external = load_json(annotation_path, {})
            if not str(external.get('source_record') or '').strip():
                errors.append(
                    f'source_registry {document_id}: external source_record is required'
                )
            archive_sha256 = str(external.get('archive_sha256') or '')
            if (
                len(archive_sha256) != 64
                or any(character not in '0123456789abcdef' for character in archive_sha256)
            ):
                errors.append(
                    f'source_registry {document_id}: external archive SHA-256 is required'
                )
            if entry.get('archive_sha256') != archive_sha256:
                errors.append(
                    f'source_registry {document_id}: external archive SHA-256 differs'
                )
            if external.get('license') != entry.get('license'):
                errors.append(f'source_registry {document_id}: external annotation license differs')
            if external.get('human_annotation') is not True:
                errors.append(f'source_registry {document_id}: external annotations must be human')
            if external.get('model_candidate_used_as_truth') is not False:
                errors.append(
                    f'source_registry {document_id}: external truth cannot use model candidates'
                )
            if entry.get('used_for_tuning') is not False:
                errors.append(
                    f'source_registry {document_id}: external source must be unused '
                    'for tuning'
                )
            for field in (
                'eligible_for_release_metrics',
                'expects_formulas',
                'used_for_tuning',
            ):
                if not isinstance(entry.get(field), bool):
                    errors.append(
                        f'source_registry {document_id}: {field} must be boolean'
                    )
            if not str(entry.get('origin') or '').strip():
                errors.append(f'source_registry {document_id}: origin is required')
            if entry.get('pages') != len(external.get('pages', [])):
                errors.append(f'source_registry {document_id}: external page count differs')
            if entry.get('annotation_count') != len(external.get('formulas', [])):
                errors.append(
                    f'source_registry {document_id}: external annotation count differs'
                )
            declared_md5 = str(external.get('archive_md5') or '')
            if (
                len(declared_md5) != 32
                or any(character not in '0123456789abcdef' for character in declared_md5)
                or entry.get('archive_md5') != declared_md5
            ):
                errors.append(
                    f'source_registry {document_id}: external archive MD5 differs'
                )
            if external.get('external_source_truth_only') is not True:
                errors.append(
                    f'source_registry {document_id}: external source must contain '
                    'content truth only'
                )
            external_hashes = {
                page.get('pdf_sha256')
                for page in external.get('pages', [])
                if page.get('pdf_sha256')
            }
            page_sha256 = {
                page.get('page_id'): page.get('pdf_sha256')
                for page in external.get('pages', [])
            }
            external_document_ids = {
                row.get('document_id') for row in external.get('formulas', [])
            }
            for row in external.get('formulas', []):
                page_id = row.get('page_id')
                if page_id not in page_sha256:
                    errors.append(
                        f'source_registry {document_id}: external formula page_id '
                        f'{page_id!r} is missing'
                    )
                elif row.get('source_sha256') != page_sha256[page_id]:
                    errors.append(
                        f'source_registry {document_id}: external formula source hash '
                        'does not match its page'
                    )
            sources[document_id] = {
                'document_id': document_id,
                'path': entry.get('annotation_file'),
                'split': entry.get('split'),
                'sha256': None,
                'pages': len(external.get('pages', [])),
                'external_annotation_file': entry.get('annotation_file'),
                'external_page_sha256': sorted(external_hashes),
                'external_document_ids': sorted(external_document_ids),
            }
            register_external_page_hashes(
                document_id,
                external_hashes,
                registry_by_digest,
                errors,
            )
            for digest_value in external_hashes:
                owner = registry_by_digest[digest_value]
                if owner[0] == document_id:
                    registry_by_digest[digest_value] = (
                        document_id,
                        {
                            row.get('document_id')
                            for row in external.get('formulas', [])
                            if row.get('source_sha256') == digest_value
                        },
                    )
            continue
        if digest not in sources:
            errors.append(f'source_registry {document_id}: sha256 does not match any dataset PDF')
            continue
        if digest in registry_by_digest:
            errors.append(
                f'source_registry digest is duplicated by {registry_by_digest[digest]} '
                f'and {document_id}'
            )
        else:
            registry_by_digest[digest] = (document_id, {document_id})
        source = sources[digest]
        if entry.get('path') != source['path']:
            errors.append(
                f'source_registry {document_id}: path {entry.get("path")!r} does not match '
                f'{source["path"]!r}'
            )
        if entry.get('split') != source['split']:
            errors.append(
                f'source_registry {document_id}: split {entry.get("split")!r} does not match '
                f'{source["split"]!r}'
            )
        for field in ('used_for_tuning', 'eligible_for_release_metrics', 'expects_formulas'):
            if not isinstance(entry.get(field), bool):
                errors.append(f'source_registry {document_id}: {field} must be boolean')
        if not str(entry.get('origin') or '').strip():
            errors.append(f'source_registry {document_id}: origin is required')
    for digest, source in sources.items():
        if source.get('sha256') is None:
            if source.get('document_id') not in registry_by_id:
                errors.append(
                    f'{source["document_id"]}: external annotation is missing from '
                    'source_registry.json'
                )
            continue
        if digest not in registry_by_digest:
            errors.append(f'{source["document_id"]}: PDF is missing from source_registry.json')

    truth_path = DATASET / 'annotations' / 'ground_truth.json'
    truth = load_json(truth_path, {'formulas': []})
    external_sources = [
        entry
        for entry in registry.get('sources', [])
        if entry.get('source_type') == 'external_public_human_annotations'
    ]
    external_formulas = []
    for entry in external_sources:
        external = load_json(ROOT / entry['annotation_file'], {'formulas': []})
        external_formulas.extend(external.get('formulas', []))
    # External annotations are already official human source truth. Their
    # recognition/export verdicts remain unset because they describe formulas,
    # not the current converter output. Treat only the content truth as
    # reviewed and keep model adjudication separate in the benchmark report.
    truth['formulas'] = list(truth.get('formulas', [])) + [
        {**row, 'reviewed': True}
        for row in external_formulas
    ]
    detection_truth = truth.get('detection_truth') or {}
    if detection_truth.get('candidate_blind') is not True:
        errors.append('candidate-blind detection review is required')
    if detection_truth.get('prediction_candidates_used') is not False:
        errors.append('detection review must declare prediction_candidates_used=false')
    if detection_truth.get('missed_formulas_included') is not True:
        errors.append('detection review must declare missed_formulas_included=true')
    if detection_truth.get('all_pages_reviewed') is not True:
        errors.append('detection review must declare all_pages_reviewed=true')
    allowed_bbox_provenance = {
        'independent_text_layer',
        'independent_visual_redraw',
        'independent_visual_and_text',
    }
    legacy_detection_rows = [
        row for row in truth.get('formulas', [])
        if row.get('detection_reviewed') is True
        and row.get('bbox_provenance') in allowed_bbox_provenance
        and row.get('reviewed') is not True
    ]
    detection_rows = detection_truth.get('formulas')
    if detection_rows is None:
        detection_rows = legacy_detection_rows
    elif not isinstance(detection_rows, list):
        errors.append('detection_truth.formulas must be a list when present')
        detection_rows = []
    seen = set()
    per_source, per_document = {}, {}
    eligible_per_source, eligible_per_document = {}, {}
    reviewed_per_source = {}
    reviewed = unreviewed = excluded_annotations = 0
    human_flag = truth.get('human_adjudicated') is True
    for row in truth.get('formulas', []):
        # Detection boxes and formula-content annotations are separate
        # populations. A box can be confirmed as a mathematical region while
        # its recognized LaTeX and native export remain unreviewed.
        if (
            row.get('detection_reviewed') is True
            and row.get('bbox_provenance') in allowed_bbox_provenance
            and row.get('reviewed') is not True
        ):
            continue
        fid = row.get('formula_id')
        if not fid or fid in seen:
            errors.append(f'formula_id missing or duplicated: {fid!r}')
        seen.add(fid)
        digest = row.get('source_sha256')
        if digest not in sources:
            external = registry_by_digest.get(digest)
            external_owner = external[0] if external else None
            external_document_ids = external[1] if external else set()
            if external_owner and registry_by_id.get(external_owner, {}).get('source_type') == \
                    'external_public_human_annotations':
                source = sources[external_owner]
                # Every official page belongs to the same external source.
                # Counting by the one-page PDF hash would fragment one
                # 300-formula source into ten page-level pseudo-sources and
                # make source-level coverage checks report zero.
                source_identity = external_owner
                expected_document_id = row.get('document_id')
                if expected_document_id not in external_document_ids:
                    errors.append(f'{fid}: external document_id is not in its page source')
                source_group = row.get('source_group')
            else:
                errors.append(f'{fid}: source_sha256 {digest} does not match any dataset PDF')
                continue
        else:
            source = sources[digest]
            source_identity = digest
            expected_document_id = source['document_id']
            source_group = expected_document_id
        per_source.setdefault(source_identity, 0)
        per_source[source_identity] += 1
        per_document[source['document_id']] = \
            per_document.get(source['document_id'], 0) + 1
        if source.get('sha256') is not None \
                and row.get('split') != source['split']:
            errors.append(f'{fid}: split {row.get("split")!r} does not match its source partition {source["split"]!r}')
        if row.get('document_id') != expected_document_id:
            errors.append(
                f'{fid}: document_id {row.get("document_id")!r} does not match '
                f'{expected_document_id!r}'
            )
        if row.get('source_group') != source_group \
                and row.get('document_id') != row.get('source_group'):
            errors.append(
                f'{fid}: source_group {row.get("source_group")!r} does not match '
                f'{source_group!r}'
            )
        if source.get('sha256') is None and row.get('split') != source['split']:
            errors.append(
                f'{fid}: split {row.get("split")!r} does not match its source '
                f'partition {source["split"]!r}'
            )
        page = row.get('page')
        box = row.get('bbox')
        if not isinstance(page, int) or page < 0:
            errors.append(f'{fid}: page must be a nonnegative int')
        elif source['pages'] is not None and page >= source['pages']:
            errors.append(
                f'{fid}: page {page} is outside PDF page range 0..'
                f'{source["pages"] - 1}'
            )
        if not box or len(box) != 4 or not all(isinstance(v, (int, float)) and math.isfinite(v) for v in box) \
                or box[2] <= box[0] or box[3] <= box[1]:
            errors.append(f'{fid}: bbox must be [x0, y0, x1, y1] with x1 > x0 and y1 > y0')
        for field in ('recognition_correct', 'export_editable', 'export_correct'):
            value = row.get(field)
            if value is not None and not isinstance(value, bool):
                errors.append(f'{fid}: {field} must be null or boolean')
        latex = row.get('latex')
        if isinstance(latex, str) and any(
            unicodedata.category(character) == 'Cc'
            for character in latex
        ):
            errors.append(
                f'{fid}: latex contains control characters; restore the '
                'leading backslash before TeX commands'
            )
        if 'metric_excluded' in row and not isinstance(row.get('metric_excluded'), bool):
            errors.append(f'{fid}: metric_excluded must be boolean')
        if row.get('metric_excluded') is True:
            excluded_annotations += 1
            continue
        eligible_per_source[source_identity] = \
            eligible_per_source.get(source_identity, 0) + 1
        eligible_per_document[source['document_id']] = \
            eligible_per_document.get(source['document_id'], 0) + 1
        is_reviewed = row.get('reviewed') is True
        if is_reviewed:
            reviewed += 1
            reviewed_per_source[source_identity] = \
                reviewed_per_source.get(source_identity, 0) + 1
            for field in ('recognition_correct', 'export_editable', 'export_correct'):
                if source.get('sha256') is None \
                        and row.get('source_annotation') \
                        == 'human_annotated_external':
                    # IBEM source truth records the formula itself. Current
                    # model verdicts are produced and independently scored by
                    # evaluate_ibem_subset.py, not copied into source truth.
                    continue
                if not isinstance(row.get(field), bool):
                    errors.append(f'{fid}: {field} must be boolean after review')
        else:
            unreviewed += 1
            if human_flag:
                errors.append(
                    f'{fid}: human_adjudicated=true but the formula is not reviewed '
                    'and is not marked metric_excluded'
                )

    for entry in registry.get('sources', []):
        document_id = entry.get('document_id')
        if entry.get('eligible_for_release_metrics') is not True:
            continue
        if entry.get('expects_formulas') is True \
                and (
                    eligible_per_source.get(
                        entry.get('sha256') if entry.get('sha256') else document_id,
                        0,
                    ) == 0
                ):
            errors.append(
                f'{document_id}: release-metric source has no formula annotations'
            )

    lock_path = DATASET / 'annotations' / 'holdout_lock.json'
    holdout_lock = load_json(lock_path, {'schema_version': 1, 'documents': []})
    if not lock_path.is_file():
        errors.append('dataset/annotations/holdout_lock.json is required')
    locked = holdout_lock.get('documents', [])
    rules = holdout_lock.get('rules', {})
    if rules.get('algorithm_tuning_after_lock') is not False:
        errors.append('holdout_lock: algorithm_tuning_after_lock must be false')
    if rules.get('one_time_final_evaluation') is not True:
        errors.append('holdout_lock: one_time_final_evaluation must be true')
    if rules.get('replacement_holdout_required_after_remediation') is not True:
        errors.append(
            'holdout_lock: replacement_holdout_required_after_remediation must be true'
        )
    seen_locked_ids, seen_locked_digests = set(), set()
    for entry in locked:
        document_id = entry.get('document_id')
        digest = entry.get('sha256')
        if not document_id or document_id in seen_locked_ids:
            errors.append(f'holdout_lock: missing or duplicate document_id {document_id!r}')
        seen_locked_ids.add(document_id)
        if digest in seen_locked_digests:
            errors.append(f'holdout_lock {document_id}: duplicate SHA-256')
        seen_locked_digests.add(digest)
        registry_entry = registry_by_id.get(document_id)
        if digest not in sources:
            errors.append(f'holdout_lock {document_id}: sha256 does not match any dataset PDF')
            continue
        if registry_entry is None:
            errors.append(f'holdout_lock {document_id}: missing from source_registry.json')
        else:
            if registry_entry.get('sha256') != digest:
                errors.append(f'holdout_lock {document_id}: registry SHA-256 differs')
            if registry_entry.get('split') != 'holdout':
                errors.append(f'holdout_lock {document_id}: registry split is not holdout')
            if registry_entry.get('used_for_tuning') is not False:
                errors.append(f'holdout_lock {document_id}: source was used for tuning')
            if registry_entry.get('eligible_for_release_metrics') is not True:
                errors.append(f'holdout_lock {document_id}: source is not release eligible')
        if entry.get('path') != sources[digest]['path']:
            errors.append(f'holdout_lock {document_id}: path does not match source registry')
        if entry.get('pages') != sources[digest]['pages']:
            errors.append(f'holdout_lock {document_id}: page count differs from PDF')
    if not locked:
        errors.append('holdout_lock.json does not contain a sealed document')
    reviewed_untouched_holdout = sum(
        reviewed_per_source.get(entry.get('sha256'), 0)
        for entry in locked
        if registry_by_id.get(entry.get('document_id'), {}).get('used_for_tuning') is False
    )
    reviewed_untouched_holdout += sum(
        eligible_per_source.get(
            registry_by_id[entry['document_id']]['sha256']
            if registry_by_id.get(entry.get('document_id'), {}).get('sha256')
            else entry['document_id'],
            0,
        )
        for entry in registry.get('sources', [])
        if entry.get('source_type') == 'external_public_human_annotations'
        and entry.get('used_for_tuning') is False
    )
    if reviewed_untouched_holdout < 300:
        errors.append(
            f'sealed untouched holdout has {reviewed_untouched_holdout} reviewed '
            'eligible formula annotations; at least 300 are required'
        )
    untouched_digests = {
        entry.get('sha256')
        for entry in locked
        if registry_by_id.get(entry.get('document_id'), {}).get('used_for_tuning') is False
    }
    untouched_digests.update(
        page_hash
        for entry in external_sources
        if entry.get('used_for_tuning') is False
        for page_hash in sources[entry['document_id']]['external_page_sha256']
    )
    independent_detection_boxes = 0
    detection_ids = set()
    detection_pages = {}
    for row in detection_rows:
        fid = row.get('formula_id')
        if not fid or fid in detection_ids:
            errors.append(f'detection formula_id missing or duplicated: {fid!r}')
        detection_ids.add(fid)
        digest = row.get('source_sha256')
        if digest not in untouched_digests:
            errors.append(f'{fid}: detection box is not from a sealed untouched holdout')
            continue
        if row.get('document_id') != sources[digest]['document_id']:
            errors.append(f'{fid}: detection document_id does not match its PDF')
        if row.get('split') != 'holdout':
            errors.append(f'{fid}: detection split must be holdout')
        page = row.get('page')
        box = row.get('bbox')
        if type(page) is not int or page < 0:
            errors.append(f'{fid}: detection page must be a nonnegative int')
        elif sources[digest]['pages'] is not None and page >= sources[digest]['pages']:
            errors.append(f'{fid}: detection page is outside its PDF')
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
            errors.append(f'{fid}: detection bbox must be [x0, y0, x1, y1]')
        if row.get('metric_excluded') is True:
            continue
        if row.get('detection_reviewed') is not True:
            errors.append(f'{fid}: detection box is not marked reviewed')
            continue
        if row.get('bbox_provenance') not in allowed_bbox_provenance:
            errors.append(
                f'{fid}: bbox_provenance is not an independent detection source'
            )
            continue
        if row.get('candidate_blind') is not True:
            errors.append(f'{fid}: detection box must declare candidate_blind=true')
            continue
        detection_pages[digest] = detection_pages.get(digest, 0) + 1
        independent_detection_boxes += 1
    if independent_detection_boxes < 300:
        errors.append(
            f'sealed untouched holdout has {independent_detection_boxes} independently '
            'reviewed detection boxes; at least 300 are required. Official IBEM '
            'source annotations provide 300 of these content boxes.'
        )

    eligible_sources = [
        entry for entry in registry.get('sources', [])
        if entry.get('eligible_for_release_metrics') is True
        and (
            entry.get('sha256') in sources
            or entry.get('document_id') in sources
        )
    ]
    eligible_pages = sum(
        sources[
            entry['sha256'] if entry.get('sha256') in sources else entry['document_id']
        ]['pages'] or 0
        for entry in eligible_sources
    )
    eligible_annotations = sum(
        eligible_per_source.get(
            entry.get('sha256') if entry.get('sha256') in eligible_per_source
            else entry.get('document_id'),
            0,
        )
        for entry in eligible_sources
    )
    if len(eligible_sources) < 10:
        errors.append(
            f'only {len(eligible_sources)} release-eligible sources; at least 10 are required'
        )
    if eligible_pages < 30:
        errors.append(
            f'only {eligible_pages} release-eligible pages; at least 30 are required'
        )
    if eligible_annotations < 300:
        errors.append(
            f'only {eligible_annotations} release-eligible formula annotations; '
            'at least 300 are required'
        )

    summary = {
        'schema_version': 1,
        'sources': list(sources.values()),
        'unique_sources': len(sources),
        'eligible_release_sources': len(eligible_sources),
        'pages_total': sum(
            source['pages'] or 0
            for source in sources.values()
            if source.get('sha256') is not None
        ),
        'external_annotation_sources': [
            entry.get('document_id') for entry in external_sources
        ],
        'external_annotation_formulas': len(external_formulas),
        'eligible_pages_total': eligible_pages,
        'formula_annotations': len(truth.get('formulas', [])),
        'eligible_formula_annotations': eligible_annotations,
        'reviewed_formulas': reviewed,
        'reviewed_untouched_holdout_formulas': reviewed_untouched_holdout,
        'detection_boxes': len(detection_rows),
        'independent_detection_boxes': independent_detection_boxes,
        'detection_boxes_per_source': detection_pages,
        'unreviewed_formulas': unreviewed,
        'metric_excluded_annotations': excluded_annotations,
        'annotations_per_source': per_source,
        'annotations_per_document': per_document,
        'human_adjudicated': bool(truth.get('human_adjudicated')),
        'independent_holdout': bool(truth.get('independent_holdout')),
        'sealed_holdout_sources': [entry.get('document_id') for entry in locked],
        'release_ready': False,
        'errors': errors,
        'warnings': warnings,
    }
    summary['release_ready'] = (
        not errors
        and summary['human_adjudicated']
        and summary['independent_holdout']
        and summary['eligible_release_sources'] >= 10
        and summary['eligible_pages_total'] >= 30
        and summary['eligible_formula_annotations'] >= 300
        and bool(summary['sealed_holdout_sources'])
    )
    out = DATASET / 'annotations' / 'dataset_manifest.json'
    out.write_text(json.dumps(summary, ensure_ascii=False, indent=1), encoding='utf-8')
    print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 1 if errors else 0


if __name__ == '__main__':
    sys.exit(main())
