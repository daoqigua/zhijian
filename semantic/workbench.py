"""Persistent human adjudication for formula recognition and page detection.

The workbench deliberately keeps official truth, model candidates and human
validation in separate files.  Model output can seed a review queue, but it
cannot become human truth through this module.
"""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import tempfile
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from semantic.pipeline import atomic_json
from semantic.review import MAX_LATEX_LENGTH, validate_review_input

STATUSES = {
    'human_approved', 'human_rejected', 'human_corrected',
    'unresolved', 'skipped',
}
TERMINAL_STATUSES = {
    'human_approved', 'human_rejected', 'human_corrected', 'unresolved',
}
FORMULA_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$')
REVIEWER = re.compile(r'^.{1,80}$', re.S)
_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


class ConflictError(ValueError):
    """A caller attempted to write against an obsolete workspace revision."""


def _lock_for(path):
    key = str(Path(path).resolve())
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.RLock())


def _now():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec='seconds')


def _file_sha256(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def workbench_dir(ir_path):
    ir_path = Path(ir_path).resolve()
    return ir_path.with_suffix('.assets') / 'review-workbench'


def _paths(ir_path):
    root = workbench_dir(ir_path)
    return {
        'root': root,
        'workspace': root / 'workspace.json',
        'official': root / 'official-truth.json',
        'model': root / 'model-candidates.json',
        'human': root / 'human-validation.json',
    }


def _load_ir(ir_path):
    path = Path(ir_path)
    with path.open(encoding='utf-8') as stream:
        document = json.load(stream)
    if document.get('schema_version') != 1 or not isinstance(document.get('formulas'), list):
        raise ValueError('语义文件格式不支持')
    return document


def _source_path(document, ir_path):
    source = document.get('source') or {}
    value = source.get('path')
    if isinstance(value, str) and Path(value).is_file():
        return Path(value).resolve()
    assets = Path(ir_path).resolve().with_suffix('.assets') / 'source.pdf'
    return assets if assets.is_file() else None


def _source_identity(document, ir_path):
    source = _source_path(document, ir_path)
    expected = document.get('source', {}).get('sha256')
    if source:
        actual = _file_sha256(source)
        if expected and actual != expected:
            raise ValueError('PDF SHA-256 与语义记录不一致，请重新转换')
        return actual
    if isinstance(expected, str) and re.fullmatch(r'[0-9a-fA-F]{64}', expected):
        return expected.lower()
    raise ValueError('语义记录缺少可核验的 PDF SHA-256')


def _document_id(digest):
    return 'DOC-' + digest[:16]


def _secondary(formula):
    candidates = [c for c in formula.get('candidates') or [] if isinstance(c, dict)]
    if len(candidates) < 2:
        return ''
    return str(candidates[1].get('latex') or '')


def _formula_crop_identity(ir_path, formula):
    """Return a safe asset-relative crop reference and its content hash."""
    crop = formula.get('crop')
    if not isinstance(crop, str) or not crop:
        return '', ''
    assets = Path(ir_path).resolve().with_suffix('').with_suffix(
        '.assets').resolve()
    path = Path(crop)
    if not path.is_absolute():
        path = Path(ir_path).resolve().parent / path
    try:
        path = path.resolve()
        path.relative_to(assets)
    except (OSError, ValueError):
        return '', ''
    if not path.is_file() or path.suffix.lower() not in ('.png', '.jpg', '.jpeg', '.webp'):
        return '', ''
    return '.assets/' + path.relative_to(assets).as_posix(), _file_sha256(path)


def _initial_human_record(formula, document_id, digest, ir_path):
    formula_id = str(formula.get('id') or '')
    source_image, source_image_sha256 = _formula_crop_identity(ir_path, formula)
    return {
        'review_id': 'REV-' + hashlib.sha256(
            (document_id + ':' + formula_id).encode()
        ).hexdigest()[:16],
        'formula_id': formula_id,
        'document_id': document_id,
        'source_sha256': digest,
        'page': int(formula.get('page', 0)),
        'bbox': list(formula.get('bbox') or []),
        'inline': bool(formula.get('inline')),
        'confidence': formula.get('confidence'),
        'original_latex': str(formula.get('latex') or ''),
        'secondary_latex': _secondary(formula),
        'final_latex': str(formula.get('latex') or ''),
        'review_status': 'pending',
        'error_type': '',
        'reviewer': '',
        'created_at': None,
        'updated_at': None,
        'revision_history': [],
        'source_image': source_image,
        'source_image_sha256': source_image_sha256,
    }


def _seed(ir_path, document, digest):
    document_id = _document_id(digest)
    model_records = []
    human_records = []
    for formula in document['formulas']:
        if not formula.get('id'):
            raise ValueError('公式缺少稳定 ID')
        model_records.append({
            'formula_id': formula['id'],
            'document_id': document_id,
            'source_sha256': digest,
            'page': int(formula.get('page', 0)),
            'bbox': list(formula.get('bbox') or []),
            'inline': bool(formula.get('inline')),
            'confidence': formula.get('confidence'),
            'primary_latex': str(formula.get('latex') or ''),
            'secondary_latex': _secondary(formula),
            'data_class': 'model_candidate',
        })
        human_records.append(_initial_human_record(
            formula, document_id, digest, ir_path))
    return document_id, model_records, human_records


def _initialize(ir_path, document, digest):
    paths = _paths(ir_path)
    paths['root'].mkdir(parents=True, exist_ok=True)
    document_id, models, humans = _seed(ir_path, document, digest)
    if not paths['workspace'].exists():
        atomic_json(paths['workspace'], {
            'schema_version': 1,
            'document_id': document_id,
            'source_sha256': digest,
            'revision': 0,
            'created_at': _now(),
            'updated_at': _now(),
            'pages': int((document.get('source') or {}).get('pages') or 1),
            'page_reviews': {},
            'exports': {'stale': False, 'last_exported_at': None},
            'data_files': {
                'official_truth': 'official-truth.json',
                'model_candidates': 'model-candidates.json',
                'current_converter_human_validation': 'human-validation.json',
            },
        })
    if not paths['official'].exists():
        atomic_json(paths['official'], {
            'schema_version': 1,
            'data_class': 'official_truth',
            'source_sha256': digest,
            'records': [],
        })
    if not paths['model'].exists():
        atomic_json(paths['model'], {
            'schema_version': 1,
            'data_class': 'model_candidates',
            'source_sha256': digest,
            'records': models,
        })
    if not paths['human'].exists():
        atomic_json(paths['human'], {
            'schema_version': 1,
            'data_class': 'current_converter_human_validation',
            'source_sha256': digest,
            'records': humans,
        })
    else:
        # Backfill crop provenance for workspaces created before the reference
        # was persisted. Keep all review state and history untouched.
        human = json.loads(paths['human'].read_text(encoding='utf-8'))
        changed = False
        formulas = {str(row.get('id')): row for row in document['formulas']}
        for record in human.get('records') or []:
            formula = formulas.get(record.get('formula_id'))
            if formula is None:
                continue
            source_image, source_image_sha256 = _formula_crop_identity(
                ir_path, formula)
            if record.get('source_image') != source_image:
                record['source_image'] = source_image
                changed = True
            if record.get('source_image_sha256') != source_image_sha256:
                record['source_image_sha256'] = source_image_sha256
                changed = True
        if changed:
            atomic_json(paths['human'], human)


def _read_state(ir_path, verify_hash=True):
    ir_path = Path(ir_path).resolve()
    document = _load_ir(ir_path)
    digest = _source_identity(document, ir_path)
    _initialize(ir_path, document, digest)
    paths = _paths(ir_path)
    workspace = json.loads(paths['workspace'].read_text(encoding='utf-8'))
    human = json.loads(paths['human'].read_text(encoding='utf-8'))
    official = json.loads(paths['official'].read_text(encoding='utf-8'))
    models = json.loads(paths['model'].read_text(encoding='utf-8'))
    for name, value, data_class in (
            ('workspace', workspace, None),
            ('official truth', official, 'official_truth'),
            ('model candidates', models, 'model_candidates'),
            ('human validation', human, 'current_converter_human_validation')):
        if value.get('source_sha256') != digest:
            raise ValueError('%s 的 PDF SHA-256 与当前源文件不一致' % name)
        if data_class and value.get('data_class') != data_class:
            raise ValueError('%s 数据类别损坏' % name)
    return document, workspace, human, official, models


def _public_record(record):
    value = json.loads(json.dumps(record, ensure_ascii=False))
    source_image = value.get('source_image')
    if not (
            isinstance(source_image, str) and
            re.fullmatch(r'\.assets/[A-Za-z0-9_./-]+', source_image)):
        value['source_image'] = ''
    return value


def load(ir_path, verify_hash=True):
    _, workspace, human, official, models = _read_state(ir_path, verify_hash)
    return {
        'schema_version': 1,
        'revision': int(workspace.get('revision', 0)),
        'document_id': workspace['document_id'],
        'source_sha256': workspace['source_sha256'],
        'pages': int(workspace.get('pages') or 1),
        'records': [_public_record(row) for row in human['records']],
        'datasets': {
            'official_truth': official,
            'model_candidates': models,
            'current_converter_human_validation': human,
        },
        'page_reviews': workspace.get('page_reviews') or {},
        'exports': workspace.get('exports') or {'stale': False},
    }


def formula_record(state, formula_id):
    matches = [row for row in state.get('records', []) if row.get('formula_id') == formula_id]
    if len(matches) != 1:
        raise ValueError('公式不存在或 ID 重复')
    return matches[0]


def progress(state):
    rows = state.get('records', [])
    current = {status: 0 for status in STATUSES}
    corrected_ever = 0
    for row in rows:
        status = row.get('review_status')
        if status in current:
            current[status] += 1
        if any(
                event.get('new_status') == 'human_corrected'
                for event in row.get('revision_history') or []):
            corrected_ever += 1
    reviewed = sum(current[s] for s in TERMINAL_STATUSES)
    total = len(rows)
    return {
        'total': total,
        'reviewed': reviewed,
        'approved': current['human_approved'],
        'rejected': current['human_rejected'],
        'corrected': current['human_corrected'],
        'unresolved': current['unresolved'],
        'skipped': current['skipped'],
        'pending': total - reviewed,
        'completion_rate': round(reviewed * 100 / total) if total else 0,
        # A formula that was ever corrected must remain outside the model's
        # automatic-recognition denominator, even if it is confirmed later.
        'auto_accept_accuracy_eligible': current['human_approved'] - sum(
            1 for row in rows
            if row.get('review_status') == 'human_approved' and
            any(event.get('new_status') == 'human_corrected'
                for event in row.get('revision_history') or [])
        ),
        'auto_accept_accuracy_excluded': corrected_ever,
    }


def _validate_reviewer(value):
    if not isinstance(value, str) or not REVIEWER.fullmatch(value.strip()):
        raise ValueError('审核者不能为空且最多 80 字符')
    return value.strip()


def _validate_latex(value):
    if not isinstance(value, str) or len(value) > MAX_LATEX_LENGTH:
        raise ValueError('LaTeX 不能为空且最多 20000 字符')
    validate_review_input('validation', value)
    return value.strip()


def _check_revision(workspace, expected):
    if isinstance(expected, bool) or not isinstance(expected, int):
        raise ValueError('expected_revision 必须是整数')
    if expected != int(workspace.get('revision', 0)):
        raise ConflictError('审核数据已被其他窗口修改，请刷新后重试')


def _snapshot_export(ir_path, workspace):
    ir_path = Path(ir_path).resolve()
    versions = workbench_dir(ir_path) / 'versions'
    versions.mkdir(parents=True, exist_ok=True)
    revision = int(workspace.get('revision', 0))
    stem = '%06d' % (revision + 1)
    docx = ir_path.with_suffix('').with_suffix('.docx')
    ir_snapshot = versions / (stem + '-before.semantic.json')
    if not ir_snapshot.exists():
        shutil.copy2(ir_path, ir_snapshot)
    docx_snapshot = versions / (stem + '-before.docx')
    if docx.is_file() and not docx_snapshot.exists():
        shutil.copy2(docx, docx_snapshot)
    return {
        'semantic_json': str(ir_snapshot),
        'docx': str(docx_snapshot) if docx_snapshot.is_file() else None,
    }


def _update_ir_formula(ir_path, formula_id, record, status, final_latex,
                       mark_export_stale=False, set_latex=False):
    ir_path = Path(ir_path)
    document = _load_ir(ir_path)
    formula = next((f for f in document['formulas'] if f.get('id') == formula_id), None)
    if formula is None:
        raise ValueError('公式不存在')
    formula['human_review'] = {
        'review_id': record['review_id'],
        'review_status': status,
        'reviewer': record['reviewer'],
        'source_sha256': record['source_sha256'],
        'updated_at': record['updated_at'],
    }
    formula['reviewed'] = status in {'human_approved', 'human_rejected', 'human_corrected'}
    if set_latex:
        formula['latex'] = final_latex
        formula['status'] = 'review'
    if mark_export_stale:
        document.setdefault('quality', {})['export_stale'] = True
    atomic_json(ir_path, document)


def review_formula(ir_path, payload):
    if not isinstance(payload, dict):
        raise ValueError('审核请求格式不合法')
    formula_id = payload.get('formula_id')
    if not isinstance(formula_id, str) or not FORMULA_ID.fullmatch(formula_id):
        raise ValueError('公式 ID 不合法')
    status = payload.get('status')
    if status not in STATUSES:
        raise ValueError('审核状态不合法')
    reviewer = _validate_reviewer(payload.get('reviewer'))
    error_type = payload.get('error_type', '')
    if not isinstance(error_type, str) or len(error_type) > 200:
        raise ValueError('错误类型最多 200 字符')
    if status == 'human_rejected' and not error_type.strip():
        raise ValueError('标记错误时必须填写或选择错误类型')
    ir_path = Path(ir_path).resolve()
    with _lock_for(ir_path):
        document, workspace, human, official, models = _read_state(ir_path)
        _check_revision(workspace, payload.get('expected_revision'))
        record = next((row for row in human['records']
                       if row.get('formula_id') == formula_id), None)
        if record is None:
            raise ValueError('公式不存在')
        formula = next((row for row in document['formulas']
                        if row.get('id') == formula_id), None)
        if formula is None:
            raise ValueError('公式不存在')
        original_status = record.get('review_status', 'pending')
        original_latex = record.get('final_latex', record.get('original_latex', ''))
        final_latex = original_latex
        if status == 'human_corrected':
            final_latex = _validate_latex(payload.get('latex'))
            if final_latex == str(record.get('original_latex') or '').strip():
                raise ValueError('修改公式的 LaTeX 必须与原识别结果不同')
        snapshot = None
        if status == 'human_corrected' and formula.get('latex') != final_latex:
            snapshot = _snapshot_export(ir_path, workspace)
        now = _now()
        event = {
            'action': 'review',
            'review_status': status,
            'reviewer': reviewer,
            'at': now,
            'previous_status': original_status,
            'previous_latex': original_latex,
            'previous_error_type': record.get('error_type', ''),
            'new_status': status,
            'new_latex': final_latex,
            'error_type': error_type.strip(),
        }
        record.update({
            'review_status': status,
            'error_type': error_type.strip(),
            'reviewer': reviewer,
            'final_latex': final_latex,
            'updated_at': now,
        })
        if record.get('created_at') is None:
            record['created_at'] = now
        record.setdefault('revision_history', []).append(event)
        workspace['revision'] = int(workspace.get('revision', 0)) + 1
        workspace['updated_at'] = now
        workspace['last_opened_formula_id'] = formula_id
        workspace['exports']['stale'] = (
            workspace['exports'].get('stale', False) or snapshot is not None)
        atomic_json(_paths(ir_path)['human'], human)
        atomic_json(_paths(ir_path)['workspace'], workspace)
        _update_ir_formula(
            ir_path, formula_id, record, status, final_latex,
            mark_export_stale=snapshot is not None,
            set_latex=status == 'human_corrected')
    return load(ir_path)


def undo_formula(ir_path, formula_id, reviewer, expected_revision):
    if not isinstance(formula_id, str) or not FORMULA_ID.fullmatch(formula_id):
        raise ValueError('公式 ID 不合法')
    reviewer = _validate_reviewer(reviewer)
    ir_path = Path(ir_path).resolve()
    with _lock_for(ir_path):
        document, workspace, human, official, models = _read_state(ir_path)
        _check_revision(workspace, expected_revision)
        record = next((row for row in human['records']
                       if row.get('formula_id') == formula_id), None)
        if record is None:
            raise ValueError('公式不存在')
        history = record.get('revision_history') or []
        if not history or history[-1].get('action') == 'undo':
            raise ValueError('没有可撤销的审核操作')
        last = history[-1]
        now = _now()
        formula = next((row for row in document['formulas']
                        if row.get('id') == formula_id), None)
        changed_latex = bool(
            formula is not None and
            formula.get('latex') != last['previous_latex'])
        record.update({
            'review_status': last['previous_status'],
            'final_latex': last['previous_latex'],
            'error_type': last.get('previous_error_type', ''),
            'reviewer': reviewer,
            'updated_at': now,
        })
        history.append({
            'action': 'undo',
            'reviewer': reviewer,
            'at': now,
            'previous_status': last['new_status'],
            'previous_latex': last['new_latex'],
            'previous_error_type': last.get('error_type', ''),
            'new_status': last['previous_status'],
            'new_latex': last['previous_latex'],
            'new_error_type': last.get('previous_error_type', ''),
        })
        workspace['revision'] = int(workspace.get('revision', 0)) + 1
        workspace['updated_at'] = now
        workspace.setdefault('exports', {})['stale'] = (
            workspace['exports'].get('stale', False) or changed_latex)
        atomic_json(_paths(ir_path)['human'], human)
        atomic_json(_paths(ir_path)['workspace'], workspace)
        _update_ir_formula(
            ir_path, formula_id, record, last['previous_status'],
            last['previous_latex'], mark_export_stale=changed_latex,
            set_latex=changed_latex)
    return load(ir_path)


def page_review(ir_path, page, state_revision=None):
    if isinstance(page, bool) or not isinstance(page, int) or page < 0:
        raise ValueError('页码不合法')
    state = load(ir_path)
    if page >= state['pages']:
        raise ValueError('页码超出 PDF 范围')
    return page_review_from_state(state, page, state_revision)


def page_review_from_state(state, page, state_revision=None):
    """Project one page from an already loaded workspace state."""
    saved = (state.get('page_reviews') or {}).get(str(page)) or {}
    locked = bool(saved.get('first_pass_locked'))
    comparison = saved.get('comparison') or {}
    result = {
        'revision': state_revision if isinstance(state_revision, int) else state['revision'],
        'page': page,
        'first_pass_locked': locked,
        'model_information_shown': locked,
        'reviewer': saved.get('reviewer', ''),
        'locked_at': saved.get('locked_at'),
        'blind_boxes': saved.get('blind_boxes', []),
        'page_fully_swept': bool(saved.get('page_fully_swept')),
        'comparison_reviewed': bool(comparison),
        'accepted_unmatched_model_ids': list(
            comparison.get('accepted_unmatched_model_ids') or []),
        'false_detection_ids': list(comparison.get('false_detection_ids') or []),
    }
    if not locked:
        return result
    model_rows = [
        {'formula_id': row['formula_id'], 'bbox': row['bbox'],
         'inline': row.get('inline')}
        for row in state['datasets']['model_candidates']['records']
        if int(row.get('page', -1)) == page
    ]
    blind_boxes = saved.get('blind_boxes', [])
    matched_model_ids = set()
    matched_blind_tokens = set()
    for model in model_rows:
        for blind in blind_boxes:
            if _boxes_overlap(blind.get('bbox'), model.get('bbox')):
                matched_model_ids.add(model['formula_id'])
                matched_blind_tokens.add(blind.get('token'))
    unmatched_model_ids = [
        row['formula_id'] for row in model_rows
        if row['formula_id'] not in matched_model_ids
    ]
    missed_tokens = [
        box.get('token') for box in blind_boxes
        if box.get('token') not in matched_blind_tokens
    ]
    false_ids = [
        formula_id for formula_id in result['false_detection_ids']
        if formula_id in unmatched_model_ids
    ]
    accepted_ids = [
        formula_id for formula_id in result['accepted_unmatched_model_ids']
        if formula_id in unmatched_model_ids
    ]
    result.update({
        'model_formulas': model_rows,
        'matched_model_ids': sorted(matched_model_ids | set(accepted_ids)),
        'unmatched_model_ids': unmatched_model_ids,
        'missed_detection_tokens': missed_tokens,
        'missed_detection_count': len(missed_tokens),
        'accepted_unmatched_model_ids': accepted_ids,
        'accepted_unmatched_model_count': len(accepted_ids),
        'false_detection_ids': false_ids,
        'false_detection_count': len(false_ids),
        'unreviewed_model_ids': [
            formula_id for formula_id in unmatched_model_ids
            if formula_id not in false_ids and formula_id not in accepted_ids
        ],
        'recognition_error_count': 0,
        '_comparison': comparison,
    })
    return result


def _bbox_center(bbox):
    if not isinstance(bbox, list) or len(bbox) != 4:
        return None
    try:
        return ((float(bbox[0]) + float(bbox[2])) / 2,
                (float(bbox[1]) + float(bbox[3])) / 2)
    except (TypeError, ValueError):
        return None


def _boxes_overlap(bbox, source_bbox):
    if _bbox_center(bbox) is None or _bbox_center(source_bbox) is None:
        return False
    intersection = max(0.0, min(bbox[2], source_bbox[2]) - max(bbox[0], source_bbox[0])) * \
        max(0.0, min(bbox[3], source_bbox[3]) - max(bbox[1], source_bbox[1]))
    smaller = min(
        max(0.0, bbox[2] - bbox[0]) * max(0.0, bbox[3] - bbox[1]),
        max(0.0, source_bbox[2] - source_bbox[0]) * max(0.0, source_bbox[3] - source_bbox[1]),
    )
    return bool(smaller and intersection / smaller >= .5)


def review_page(ir_path, page, payload):
    if not isinstance(payload, dict):
        raise ValueError('整页审核请求格式不合法')
    phase = payload.get('phase')
    if phase not in {'blind', 'comparison'}:
        raise ValueError('整页审核阶段不合法')
    reviewer = _validate_reviewer(payload.get('reviewer'))
    boxes = payload.get('boxes', [])
    if not isinstance(boxes, list) or len(boxes) > 1000:
        raise ValueError('公式框记录不合法')
    clean_boxes = []
    if phase == 'blind':
        for box in boxes:
            if not isinstance(box, dict):
                raise ValueError('公式框记录不合法')
            bbox = box.get('bbox')
            center = _bbox_center(bbox)
            if center is None:
                raise ValueError('公式框 bbox 不合法')
            clean_boxes.append({
                'token': str(box.get('token') or uuid.uuid4().hex[:10]),
                'bbox': [float(value) for value in bbox],
                'formula_type': str(box.get('formula_type') or 'display')[:40],
            })
    ir_path = Path(ir_path).resolve()
    with _lock_for(ir_path):
        document, workspace, human, official, models = _read_state(ir_path)
        _check_revision(workspace, payload.get('expected_revision'))
        if isinstance(page, bool) or not isinstance(page, int) or page < 0 or page >= int(workspace['pages']):
            raise ValueError('页码超出 PDF 范围')
        saved = (workspace.setdefault('page_reviews', {})).setdefault(str(page), {})
        now = _now()
        if phase == 'blind':
            if saved.get('first_pass_locked'):
                raise ValueError('该页盲审已锁定，不能覆盖首轮记录')
            if payload.get('page_fully_swept') is not True:
                raise ValueError('完成整页盲审前必须确认已查看完整页面')
            saved.update({
                'page': page,
                'first_pass_locked': True,
                'reviewer': reviewer,
                'locked_at': now,
                'blind_boxes': clean_boxes,
                'page_fully_swept': True,
            })
        else:
            if not saved.get('first_pass_locked'):
                raise ValueError('必须先完成并锁定全页盲审')
            false_detection_ids = payload.get('false_detection_ids', [])
            if not isinstance(false_detection_ids, list):
                raise ValueError('误检记录不合法')
            accepted_unmatched_model_ids = payload.get(
                'accepted_unmatched_model_ids', [])
            if not isinstance(accepted_unmatched_model_ids, list):
                raise ValueError('确认真实模型框记录不合法')
            page_models = {
                row['formula_id']
                for row in models['records']
                if int(row.get('page', -1)) == page
            }
            if any(not isinstance(value, str) or value not in page_models
                   for value in false_detection_ids):
                raise ValueError('误检记录必须是当前页的模型公式 ID')
            for value in accepted_unmatched_model_ids:
                if not isinstance(value, str) or value not in page_models:
                    raise ValueError('确认真实模型框记录必须是当前页的模型公式 ID')
            if len(set(false_detection_ids)) != len(false_detection_ids):
                raise ValueError('误检记录包含重复公式 ID')
            if (len(set(accepted_unmatched_model_ids)) !=
                    len(accepted_unmatched_model_ids)):
                raise ValueError('确认真实模型框记录包含重复公式 ID')
            unmatched_model_ids = {
                row['formula_id'] for row in models['records']
                if int(row.get('page', -1)) == page and
                not any(
                    _boxes_overlap(box.get('bbox'), row.get('bbox'))
                    for box in saved.get('blind_boxes', [])
                )
            }
            if any(value not in unmatched_model_ids for value in false_detection_ids):
                raise ValueError('误检只能标记未与首轮公式框重叠的模型框')
            if any(value not in unmatched_model_ids
                   for value in accepted_unmatched_model_ids):
                raise ValueError('确认真实公式只能标记未与首轮公式框重叠的模型框')
            if set(false_detection_ids) & set(accepted_unmatched_model_ids):
                raise ValueError('同一模型框不能同时确认为真实公式和误检')
            matched_blind_tokens = {
                box.get('token') for box in saved.get('blind_boxes', [])
                if any(
                    _boxes_overlap(box.get('bbox'), row.get('bbox'))
                    for row in models['records']
                    if int(row.get('page', -1)) == page
                )
            }
            matched_model_ids = {
                row['formula_id'] for row in models['records']
                if int(row.get('page', -1)) == page and
                any(
                    _boxes_overlap(box.get('bbox'), row.get('bbox'))
                    for box in saved.get('blind_boxes', [])
                )
            }
            missed_detection_tokens = [
                box.get('token') for box in saved.get('blind_boxes', [])
                if box.get('token') not in matched_blind_tokens
            ]
            saved.setdefault('comparison_history', []).append({
                'reviewer': reviewer,
                'at': now,
                'false_detection_ids': list(false_detection_ids),
                'accepted_unmatched_model_ids': list(
                    accepted_unmatched_model_ids),
                'matched_model_ids': sorted(matched_model_ids),
                'unmatched_model_ids': sorted(unmatched_model_ids),
                'missed_detection_tokens': missed_detection_tokens,
                'unreviewed_model_ids': sorted(
                    unmatched_model_ids - set(false_detection_ids) -
                    set(accepted_unmatched_model_ids)
                ),
            })
            saved['comparison'] = {
                'reviewer': reviewer,
                'updated_at': now,
                'false_detection_ids': [str(value) for value in false_detection_ids],
                'accepted_unmatched_model_ids': [
                    str(value) for value in accepted_unmatched_model_ids],
                'matched_model_ids': sorted(
                    matched_model_ids | set(accepted_unmatched_model_ids)),
                'unmatched_model_ids': sorted(unmatched_model_ids),
                'missed_detection_tokens': missed_detection_tokens,
                'unreviewed_model_ids': sorted(
                    unmatched_model_ids - set(false_detection_ids) -
                    set(accepted_unmatched_model_ids)
                ),
            }
        workspace['revision'] = int(workspace.get('revision', 0)) + 1
        workspace['updated_at'] = now
        atomic_json(_paths(ir_path)['workspace'], workspace)
    return load(ir_path)


def _export_base(state):
    return {
        'schema_version': 1,
        'document_id': state['document_id'],
        'source_sha256': state['source_sha256'],
        'revision': state['revision'],
        'data_classes': {
            'official_truth': 'A. 官方真值数据',
            'model_candidates': 'B. 模型候选数据（不能自动成为正式真值）',
            'current_converter_human_validation': 'C. 当前转换器人工验收数据',
        },
    }


def export_json(state):
    value = _export_base(state)
    value['datasets'] = state['datasets']
    value['progress'] = progress(state)
    value['detection'] = detection_summary(state)
    return value


CSV_FIELDS = [
    'review_id', 'formula_id', 'document_id', 'source_sha256', 'page',
    'bbox', 'original_latex', 'secondary_latex', 'final_latex',
    'review_status', 'error_type', 'reviewer', 'source_image',
    'source_image_sha256', 'created_at', 'updated_at',
]


def export_csv(state):
    output = io.StringIO(newline='')
    writer = csv.DictWriter(output, fieldnames=CSV_FIELDS, extrasaction='ignore')
    writer.writeheader()
    for record in state['records']:
        row = dict(record)
        row['bbox'] = json.dumps(row.get('bbox') or [])
        writer.writerow(row)
    return output.getvalue()


def export_progress(state):
    value = _export_base(state)
    value.update(progress(state))
    value['page_reviews'] = state['page_reviews']
    value['detection'] = detection_summary(state)
    return value


def detection_summary(state):
    """Aggregate only page reviews with locked blind and comparison passes."""
    pages = state.get('pages') or state.get('datasets', {}).get('model_candidates', {})
    if isinstance(pages, dict):
        pages = 1
    complete = [
        value for value in state.get('page_reviews', {}).values()
        if value.get('first_pass_locked') and value.get('comparison')
    ]
    matched = missed = false = unreviewed = 0
    for value in complete:
        page = page_review_from_state(state, int(value.get('page', -1)))
        saved = page.get('_comparison') or {}
        matched += len(saved.get('matched_model_ids') or [])
        missed += len(saved.get('missed_detection_tokens') or [])
        false += len(saved.get('false_detection_ids') or [])
        unreviewed += len(saved.get('unreviewed_model_ids') or [])
    precision = matched / (matched + false) if false or matched else None
    recall = matched / (matched + missed) if matched + missed else None
    f1 = 2 * precision * recall / (precision + recall) if precision and recall else None
    return {
        'pages_total': int(pages or 0),
        'pages_blind_locked': sum(
            1 for value in state.get('page_reviews', {}).values()
            if value.get('first_pass_locked')
        ),
        'pages_comparison_complete': len(complete),
        'matched_model_count': matched,
        'missed_formula_count': missed,
        'false_detection_count': false,
        'unreviewed_model_count': unreviewed,
        'precision': precision,
        'recall': recall,
        'f1': f1,
        'metric_ready': (
            len(complete) == int(state.get('pages') or 0) and
            unreviewed == 0
        ),
        'recall_ready': (
            len(complete) == int(state.get('pages') or 0) and unreviewed == 0),
    }


def export_errors(state):
    value = _export_base(state)
    value['records'] = [
        record for record in state['records']
        if record.get('review_status') == 'human_rejected'
    ]
    return value


def export_corrections(state):
    value = _export_base(state)
    value['records'] = []
    for record in state['records']:
        if record.get('review_status') != 'human_corrected':
            continue
        value['records'].append({
            'review_id': record['review_id'],
            'formula_id': record['formula_id'],
            'source_image': record.get('source_image', ''),
            'source_image_sha256': record.get('source_image_sha256', ''),
            'original_latex': record['original_latex'],
            'final_latex': record['final_latex'],
            'reviewer': record['reviewer'],
            'updated_at': record['updated_at'],
            'revision_history': record.get('revision_history') or [],
        })
    return value


def mark_exported(ir_path, expected_revision, omath, out_name):
    """Persist a verified Word export and retain a post-export snapshot."""
    if isinstance(omath, bool) or not isinstance(omath, int) or omath < 0:
        raise ValueError('OMML 数量不合法')
    if not isinstance(out_name, str) or not out_name or len(out_name) > 260:
        raise ValueError('导出文件名不合法')
    ir_path = Path(ir_path).resolve()
    with _lock_for(ir_path):
        document, workspace, human, official, models = _read_state(ir_path)
        _check_revision(workspace, expected_revision)
        versions = workbench_dir(ir_path) / 'versions'
        versions.mkdir(parents=True, exist_ok=True)
        revision = int(workspace.get('revision', 0))
        stem = '%06d' % revision
        shutil.copy2(ir_path, versions / (stem + '-after.semantic.json'))
        docx = ir_path.with_suffix('').with_suffix('.docx')
        if docx.is_file():
            shutil.copy2(docx, versions / (stem + '-after.docx'))
        now = _now()
        workspace['exports'] = {
            'stale': False,
            'last_exported_at': now,
            'last_omath': omath,
            'last_out_name': out_name,
            'snapshot_revision': revision,
        }
        workspace['updated_at'] = now
        atomic_json(_paths(ir_path)['workspace'], workspace)
    return load(ir_path)
