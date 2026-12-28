#!/usr/bin/env python3
"""Finalize manually reviewed candidate-blind formula detection boxes.

The command requires an explicit all-pages confirmation and reviewer identity.
It records detection review separately from formula-content review so a page
scan cannot be mistaken for proof that the recognized LaTeX or Word equation is
correct.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys


ALLOWED_PROVENANCE = {
    'independent_text_layer',
    'independent_visual_redraw',
    'independent_visual_and_text',
}


def load_candidate_file(path):
    data = json.loads(Path(path).read_text(encoding='utf-8-sig'))
    if not isinstance(data, dict):
        raise ValueError(f'{path}: top-level JSON must be an object')
    if data.get('candidate_blind') is not True:
        raise ValueError(f'{path}: candidate_blind must be true')
    if data.get('prediction_candidates_used') is not False:
        raise ValueError(f'{path}: prediction_candidates_used must be false')
    rows = data.get('formulas')
    if not isinstance(rows, list):
        raise ValueError(f'{path}: formulas must be a list')
    page_count = data.get('page_count')
    if type(page_count) is not int or page_count < 0:
        raise ValueError(f'{path}: page_count must be a nonnegative integer')
    document_id = str(data.get('document_id') or '').strip()
    digest = str(data.get('source_sha256') or '').strip()
    if not document_id or len(digest) != 64:
        raise ValueError(f'{path}: missing document identity or SHA-256')
    seen = set()
    for row in rows:
        formula_id = str(row.get('formula_id') or '').strip()
        if not formula_id or formula_id in seen:
            raise ValueError(f'{path}: duplicate or empty formula id')
        seen.add(formula_id)
        if row.get('candidate_blind') is not True:
            raise ValueError(f'{formula_id}: candidate_blind must be true')
        if row.get('bbox_provenance') not in ALLOWED_PROVENANCE:
            raise ValueError(f'{formula_id}: bbox provenance is not independent')
        if row.get('document_id') != document_id or row.get('source_sha256') != digest:
            raise ValueError(f'{formula_id}: source identity does not match document')
        page = row.get('page')
        if type(page) is not int or not 0 <= page < page_count:
            raise ValueError(f'{formula_id}: page is outside the PDF')
    return data


def build_reviewed_truth(documents, reviewer, excluded_ids):
    reviewer = reviewer.strip()
    if not reviewer:
        raise ValueError('--reviewer must not be empty')
    excluded_ids = set(excluded_ids)
    all_ids = {
        row['formula_id']
        for data in documents
        for row in data['formulas']
    }
    unknown = excluded_ids - all_ids
    if unknown:
        raise ValueError(f'unknown excluded formula ids: {sorted(unknown)}')

    formulas = []
    for data in documents:
        for row in data['formulas']:
            if row['formula_id'] in excluded_ids:
                continue
            reviewed = dict(row)
            reviewed['detection_reviewed'] = True
            reviewed['detection_reviewed_by'] = reviewer
            reviewed['reviewed'] = False
            formulas.append(reviewed)

    candidate_count = sum(len(data['formulas']) for data in documents)
    return {
        'schema_version': 1,
        'candidate_blind': True,
        'prediction_candidates_used': False,
        'missed_formulas_included': True,
        'all_pages_reviewed': True,
        'reviewed_by': reviewer,
        'documents': [{
            'document_id': data['document_id'],
            'source_sha256': data['source_sha256'],
            'page_count': data['page_count'],
            'candidate_count': len(data['formulas']),
            'method': data.get('method'),
        } for data in documents],
        'page_count': sum(data['page_count'] for data in documents),
        'candidate_count': candidate_count,
        'excluded_count': len(excluded_ids),
        'excluded_ids': sorted(excluded_ids),
        'detection_count': len(formulas),
        'formulas': formulas,
    }


def build_parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--candidates', action='append', required=True, type=Path)
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--reviewer', required=True)
    parser.add_argument('--confirm-all-pages-reviewed', action='store_true')
    parser.add_argument('--exclude-id', action='append', default=[])
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.confirm_all_pages_reviewed:
        parser.error('--confirm-all-pages-reviewed is required after visual page review')
    try:
        documents = [load_candidate_file(path) for path in args.candidates]
        result = build_reviewed_truth(
            documents,
            args.reviewer,
            args.exclude_id,
        )
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(
            json.dumps(result, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        print(args.output)
        return 0
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
