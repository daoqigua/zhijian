"""Honest one-to-one formula evaluation against external annotations.

Annotations: {"formulas": [{"source_sha256": ..., "formula_id": ..., "latex": ...,
"recognition_correct": true|false, "export_editable": true|false,
"export_correct": true|false}]}. The three booleans are external adjudications,
never values inferred from LaTeX syntax, model agreement, or equation counts.
The annotated formulas include all visible formulas, including missed detections.
"""
from __future__ import annotations

from copy import deepcopy


def _index(records, kind):
    result = {}
    for key, item in records:
        if not all(isinstance(v, str) and v for v in key):
            raise ValueError(f'{kind} requires nonempty source_sha256 and formula_id')
        if key in result:
            raise ValueError(f'Duplicate {kind} formula identity {key}')
        result[key] = item
    return result


def _ratio(value, total):
    return value / total if total else None


def evaluate_documents(predictions, annotations=None, *, held_out=False, export_report=None):
    """Evaluate a snapshot, keeping assisted output outside model release metrics.

    Release benchmarks should supply the saved, unassisted prediction IR. When
    only a reviewed document is available, its corrected samples have unknown
    original outcomes and cannot contribute to unassisted model qualification.
    The current document's final adjudicated quality is under ``assisted``.
    """
    snapshot = deepcopy(predictions if isinstance(predictions, dict) else list(predictions))
    annotation_snapshot = deepcopy(annotations if annotations is None or isinstance(annotations, dict) else list(annotations))
    report = _score(snapshot, annotation_snapshot, held_out=held_out, export_report=export_report)
    assisted = _score(snapshot, annotation_snapshot, held_out=held_out, export_report=export_report,
                      include_reviewed=True)
    combined = _score(snapshot, annotation_snapshot, held_out=held_out, export_report=export_report,
                      include_reviewed=True, recognition_includes_export=True)
    report['assisted'] = {key: assisted[key] for key in ('counts', 'detection', 'recognition', 'export')}
    report['combined_scored'] = {key: combined[key] for key in ('counts', 'detection', 'recognition', 'export')}
    return report


def _score(predictions, annotations=None, *, held_out=False, export_report=None, include_reviewed=False,
           recognition_includes_export=False):
    """Score detection, adjudicated recognition, and editable export separately.

    `held_out` is a caller attestation of independent holdout provenance. The
    output describes point estimates only, not a statistical confidence claim.
    Without per-formula external adjudication no release gate can pass.

    Recognition accuracy is judged by the external annotation alone by default;
    an image fallback lowers the export metrics instead of retroactively
    falsifying recognition. ``recognition_includes_export`` reproduces the
    legacy combined score for comparability and never feeds the release gate.
    """
    documents = [predictions] if isinstance(predictions, dict) else list(predictions)
    predicted = _index((((doc['source']['sha256'], f['id']), f)
                        for doc in documents for f in doc.get('formulas', [])), 'prediction')
    counts = {'predicted': len(predicted), 'annotated': 0,
              'inline': sum(bool(f.get('inline')) for f in predicted.values()),
              'display': sum(not f.get('inline', False) for f in predicted.values()),
              'image': sum(f.get('status') == 'image' for f in predicted.values()),
              'reviewed': sum(bool(f.get('reviewed', False)) for f in predicted.values()),
              'auto_accepted': sum(f.get('status') == 'accepted' and not f.get('reviewed', False) for f in predicted.values())}
    warnings = []
    report = {'counts': counts, 'detection': {'matched': None, 'missing': None, 'spurious': None, 'recall': None, 'precision': None},
              'recognition': {'correct': None, 'incorrect': None, 'unresolved': None, 'exact_match': None,
                              'correct_coverage': None, 'auto_accepted_precision': None},
              'export': {'correct_editable': None, 'unresolved': None, 'correct_editable_coverage': None},
              'held_out': bool(held_out), 'release_qualified': False, 'warnings': warnings}
    if export_report is not None:
        report['export']['reported_counts'] = export_report
        warnings.append('Exporter counts are diagnostics; correctness requires external per-formula export adjudication.')
    if annotations is None:
        warnings.append('No annotated holdout supplied; detection, recognition accuracy, and editable coverage are unresolved.')
        return report
    truth_records = annotations.get('formulas', []) if isinstance(annotations, dict) else annotations
    truth = _index((((f.get('source_sha256'), f.get('formula_id')), f) for f in truth_records), 'annotation')
    total = len(truth)
    counts['annotated'] = total
    keys = predicted.keys() & truth.keys()
    missing, spurious = truth.keys()-predicted.keys(), predicted.keys()-truth.keys()
    report['detection'] = {'matched': len(keys), 'missing': len(missing), 'spurious': len(spurious),
                           'recall': _ratio(len(keys), total), 'precision': _ratio(len(keys), len(predicted))}
    correct = incorrect = unresolved = exact_match = editable = export_unresolved = 0
    accepted_correct = accepted_incorrect = accepted_unresolved = 0
    for key, annotation in truth.items():
        formula = predicted.get(key)
        if formula is None:
            incorrect += 1
            continue
        if formula.get('reviewed', False) and not include_reviewed:
            # The annotation judges the corrected formula. It supplies no
            # evidence of what the model originally recognized or exported.
            unresolved += 1
            export_unresolved += 1
            continue
        if formula.get('latex') == annotation.get('latex') and annotation.get('latex'):
            exact_match += 1
        verdict = annotation.get('recognition_correct')
        # Image fallback is an export limitation, not evidence that recognition
        # was wrong when an external annotation judges recognition separately.
        if recognition_includes_export and formula.get('status') == 'image':
            incorrect += 1
        elif verdict is True:
            correct += 1
        elif verdict is False:
            incorrect += 1
        else:
            unresolved += 1
        edit, export_correct = annotation.get('export_editable'), annotation.get('export_correct')
        if formula.get('status') != 'image' and verdict is True and edit is True and export_correct is True:
            editable += 1
        elif formula.get('status') != 'image' and (edit is None or export_correct is None):
            export_unresolved += 1
        if formula.get('status') == 'accepted' and not formula.get('reviewed', False):
            if verdict is True:
                accepted_correct += 1
            elif verdict is False:
                accepted_incorrect += 1
            else:
                accepted_unresolved += 1
    # Auto-accepted false detections lower precision. Unmatched accepted output
    # cannot disappear from its precision denominator.
    accepted_incorrect += sum(predicted[k].get('status') == 'accepted' and not predicted[k].get('reviewed', False) for k in spurious)
    accepted_total = counts['auto_accepted']
    precision = _ratio(accepted_correct, accepted_total) if not accepted_unresolved else None
    report['recognition'] = {'correct': correct, 'incorrect': incorrect, 'unresolved': unresolved,
                             'exact_match': exact_match, 'exact_match_coverage': _ratio(exact_match, total),
                             'correct_coverage': _ratio(correct, total), 'auto_accepted_precision': precision,
                             'auto_accepted_incorrect': accepted_incorrect, 'auto_accepted_unresolved': accepted_unresolved}
    report['export'].update({'correct_editable': editable, 'unresolved': export_unresolved,
                             'correct_editable_coverage': _ratio(editable, total)})
    if not held_out:
        warnings.append('This dataset is not attested as an independent held-out benchmark.')
    if not total:
        warnings.append('No annotated formulas; an empty denominator cannot qualify a model.')
    if unresolved or export_unresolved:
        warnings.append('Some matched formulas lack external recognition or editable-export adjudication.')
    if counts['reviewed'] and not include_reviewed:
        warnings.append('Human-reviewed formulas are excluded from model coverage; evaluate saved unassisted predictions for release qualification. Final quality is reported separately under assisted.')
    if exact_match:
        warnings.append('Exact LaTeX match is diagnostic and is not proof of semantic correctness.')
    coverage = report['export']['correct_editable_coverage']
    report['release_qualified'] = bool(held_out and total and not unresolved and not export_unresolved
                                        and coverage is not None and coverage >= .95
                                        and precision is not None and precision >= .99)
    if not report['release_qualified']:
        warnings.append('Release gate not met: requires >=95% correct editable coverage and >=99% adjudicated auto-accepted precision on a held-out benchmark.')
    return report
